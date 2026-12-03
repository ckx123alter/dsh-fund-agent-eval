import io
import json
import os
import sys
import unittest
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request, build_opener
from urllib.response import addinfourl

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import end_to_end_joint
import eval_app
import eval_store
import failure_diagnosis
import llm_client
import trace_joint
from web_session import PanelSessions


class WorkbenchBoundaries(unittest.TestCase):
    def test_credential_is_bound_to_its_exact_service(self):
        key = eval_store.CustomCredential("https://example.invalid/a/chat/completions", "example")
        self.assertEqual(llm_client.judge_request(key.endpoint, b"{}", key).get_header("Authorization"), "Bearer example")
        for other in ("https://example.invalid/b/chat/completions", eval_store.ACCOUNT_ENDPOINT):
            with self.assertRaisesRegex(ValueError, "模型服务"):
                llm_client.judge_request(other, b"{}", key)

    def test_only_host_can_issue_tickets_and_only_live_sessions_authorize(self):
        with patch.dict(os.environ, FUND_EVAL_HOST_KEY="test-host"):
            sessions = PanelSessions()
        with patch("web_session.time.monotonic", return_value=100) as clock:
            self.assertIsNone(sessions.issue("unknown"))
            ticket = sessions.issue("test-host")
            self.assertIsNotNone(ticket)
            self.assertFalse(sessions.accepts(ticket))
            token = sessions.exchange(ticket)
            self.assertIsNotNone(token)
            self.assertIsNone(sessions.exchange(ticket))
            self.assertIsNone(sessions.issue(token))
            expired = sessions.issue("test-host")
            clock.return_value += 91
            self.assertIsNone(sessions.exchange(expired))
            self.assertTrue(sessions.accepts(token))
            clock.return_value += 8 * 3600
            self.assertFalse(sessions.accepts(token))

    def test_custom_requests_stop_on_redirect(self):
        class FakeService(HTTPSHandler):
            def https_open(self, req):
                seen.append(req.full_url)
                headers = Message()
                headers["Location"] = "https://other.invalid/v1"
                response = addinfourl(io.BytesIO(), headers, req.full_url, code)
                response.msg = "redirect"
                return response

        request = Request("https://example.invalid/v1", data=b"{}", headers={"Authorization": "Bearer example"})
        with (patch.object(llm_client, "shared_request_slot", nullcontext),
              patch.object(llm_client, "build_opener", side_effect=lambda *h: build_opener(FakeService(), *h))):
            for code in (301, 302, 303, 307, 308):
                with self.subTest(code=code):
                    seen = []
                    with self.assertRaises(HTTPError) as error:
                        llm_client.request_json(request, timeout=1)
                    self.assertEqual(error.exception.code, code)
                    self.assertEqual(seen, [request.full_url])
                    self.assertFalse(llm_client.retry_judgment(error.exception))

    def test_all_model_evidence_paths_project_screening_records(self):
        request = {"indexTypeCode": "fund", "displayFields": ["nav"],
                   "filter": [{"field": "category"}], "orderBy": {"field": "rank"}}
        data = {"total": 1, "records": [{"secucode": "F001", "category": "type-A", "rank": 2,
                "nav": {"value": 4.2, "unit": "CNY", "private": "omit-marker"},
                "nav.reportDate": "2025-06-30", "unrequested": "omit-marker"}],
                "head": [{"children": [{"key": "nav", "date": "2025-06-30"},
                                       {"key": "unrequested", "value": "omit-marker"}]}]}
        call = {"seq": 1, "stage": "data.http", "raw_call": {"request": {"body": request},
                "response": {"body": json.dumps({"data": data})}}}
        answer = {"seq": 2, "stage": "analysis.result", "detail": {"output": {"text": "Sample answer"}}}
        record = {"id": 1, "query": "Sample query", "response": {"result": {"structuredContent":
                  {"steps": [call, answer], "trace_id": "example"}}}}
        scores = {key: {"state": "done", "score": 0, "reason": "test", "steps": [1]}
                  for key in eval_store.METRICS}
        _, correctness = end_to_end_joint.make_correctness_case(record, completion_result={"score": 1})
        execution = trace_joint.make_execution_payload(record)
        diagnosis = failure_diagnosis.inputs_for(record, scores)
        for payload, bank in ((correctness, correctness["bank_calls"][0]),
                              (execution, execution["steps"][0]["data"]["bank"]),
                              (diagnosis, diagnosis["trace_evidence"]["bank_calls"][0])):
            self.assertNotIn("omit-marker", json.dumps(payload))
            self.assertEqual(bank["response"]["records"], [{"secucode": "F001", "category": "type-A", "rank": 2,
                               "nav": {"value": 4.2, "unit": "CNY"}, "nav.reportDate": "2025-06-30"}])
            self.assertEqual(bank["response"]["head"], [{"key": "nav", "date": "2025-06-30"}])

    def test_legacy_runs_migrate_without_guessing_custom_source(self):
        with TemporaryDirectory() as temp, patch.object(eval_store, "DATA", Path(temp)):
            with eval_store.db() as db:
                db.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,batch,request,state,created,started,finished,heartbeat,model,version)")
                db.executemany("INSERT INTO runs(id,state,model) VALUES(?,'complete',?)",
                               [("a", "deepseek-account/deepseek-flash"), ("b", eval_store.MODEL)])
            eval_store.initialize()
            eval_store.initialize()
            with eval_store.db() as db:
                self.assertEqual(dict(db.execute("SELECT id,source_id FROM runs")), {"a": "deepseek-account", "b": None})

    def test_old_round_cannot_retry_diagnose_or_replay_at_a_new_service(self):
        with TemporaryDirectory() as temp, patch.object(eval_store, "DATA", Path(temp)):
            eval_store.initialize()
            with eval_store.db() as db:
                db.execute("UPDATE model_route SET mode='custom'")
                db.execute("INSERT INTO model_settings VALUES(1,'https://EXAMPLE.invalid:443/one/',?)", (b"unused",))
            source = eval_store.source_id()
            with eval_store.db() as db:
                db.execute("UPDATE model_settings SET base_url='https://example.invalid/one'")
            self.assertEqual(eval_store.source_id(), source)
            with eval_store.db() as db:
                db.execute("INSERT INTO runs(id,batch,state,source_id,model,version) VALUES('old','b','partial',?,?,?)",
                           (source, eval_store.MODEL, eval_app.SCORER_VERSION))
                db.execute("UPDATE model_settings SET base_url='https://example.invalid/two'")
                db.executemany("INSERT INTO scores(run,q,metric,state,score,reason,steps) VALUES('old',1,?,'done',0,'test','[1]')",
                               [(metric,) for metric in eval_store.METRICS])
                db.execute("INSERT INTO diagnoses(run,q,state) VALUES('old',1,'error')")
            current = eval_store.source_id()
            self.assertNotEqual(source, current)
            with patch.object(eval_app, "require_worker"):
                for action in (eval_app.retry, eval_app.retry_diagnoses):
                    with self.assertRaises(eval_app.HTTPException) as error:
                        action("old")
                    self.assertEqual((error.exception.status_code, error.exception.detail), (409, eval_store.SOURCE_CHANGED))
            self.assertEqual(failure_diagnosis.diagnose_stored("old", 1, {}, None)["error"], eval_store.SOURCE_CHANGED)
            with eval_store.db() as db:
                self.assertEqual(db.execute("SELECT state FROM diagnoses").fetchone()[0], "error")
                db.execute("INSERT INTO runs(id,batch,state,source_id,model) VALUES('new','b','queued',?,?)", (current, eval_store.MODEL))
            cache = llm_client.JudgmentSession("new", 1, "score", True, b"v")
            request = Request("https://example.invalid/two", data=b"{}")
            self.assertIsNone(cache.lookup(request))
            with eval_store.db() as db:
                db.execute("INSERT INTO judge_responses VALUES('old',1,?,?)", (cache.signature, '{"synthetic":true}'))
            self.assertIsNone(cache.lookup(request))
            with eval_store.db() as db:
                db.execute("UPDATE runs SET source_id=? WHERE id='old'", (current,))
            self.assertEqual(cache.lookup(request), {"synthetic": True})
