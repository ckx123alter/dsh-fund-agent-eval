import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import run_service
import eval_app
import eval_store


class QueueAndSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = patch.object(eval_store, "DATA", Path(temp.name))
        data.start()
        self.addCleanup(data.stop)
        eval_store.initialize()
        self.batch = uuid4().hex
        with eval_store.db() as con:
            con.execute("INSERT INTO batches(id) VALUES(?)", (self.batch,))

    def catalog_writer(self, sql, args=()):
        # Independent writer representing another request while the account service is pending.
        def account_call(path):
            self.assertEqual(path, "/models")
            with eval_store.db() as other:
                other.execute("PRAGMA busy_timeout=100")
                other.execute(sql, args)
            return {"models": ["deepseek-flash"]}
        return account_call

    def insert_run(self, run, state):
        with eval_store.db() as con:
            con.execute("""INSERT INTO runs(id,batch,state,created,model,version,source_id)
                           VALUES(?,?,?,'2026-01-01','deepseek-account/deepseek-flash',?,'deepseek-account')""",
                        (run, self.batch, state, eval_app.SCORER_VERSION))

    def test_concurrent_start_uses_existing_run_without_waiting_on_a_write_lock(self):
        other = self.catalog_writer("INSERT INTO runs(id,batch,state) VALUES('other',?,'queued')", (self.batch,))
        with patch.object(run_service, "account_call", side_effect=other) as account:
            self.assertEqual(eval_app.start(self.batch, "request"), {"id": "other"})
            self.assertEqual(eval_app.start(self.batch, "request"), {"id": "other"})
            account.assert_called_once()

    def test_change_of_route_during_catalog_lookup_requires_confirmation(self):
        other = self.catalog_writer("UPDATE model_route SET mode='custom'")
        with patch.object(run_service, "account_call", side_effect=other), self.assertRaises(eval_app.HTTPException) as exc:
            eval_app.start(self.batch, "request")
        self.assertEqual(exc.exception.status_code, 409)
        with eval_store.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    def test_both_retry_paths_leave_database_writable_during_lookup(self):
        other = self.catalog_writer("UPDATE batches SET name='updated' WHERE id=?", (self.batch,))
        self.insert_run("scoring", "partial")
        with patch.object(run_service, "account_call", side_effect=other) as account:
            self.assertEqual(eval_app.retry("scoring"), {"id": "scoring"})
            with eval_store.db() as con:
                con.execute("UPDATE runs SET state='complete' WHERE id='scoring'")
            self.insert_run("diagnosis", "diagnosis_failed")
            with eval_store.db() as con:
                con.execute("INSERT INTO diagnoses(run,q,state) VALUES('diagnosis',1,'error')")
            self.assertEqual(eval_app.retry_diagnoses("diagnosis"), {"id": "diagnosis"})
            self.assertEqual(account.call_count, 2)
        with eval_store.db() as con:
            self.assertEqual(con.execute("SELECT state FROM diagnoses").fetchone()[0], "queued")

    def test_reused_score_and_diagnosis_keep_minimal_source_after_deletion(self):
        self.insert_run("source", "complete")
        self.insert_run("copy", "complete")
        with eval_store.db() as con:
            con.execute("INSERT INTO cases(batch,id,question) VALUES(?,1,'sample')", (self.batch,))
            con.execute("INSERT INTO scores(run,q,metric,source_run) VALUES('copy',1,'task','source')")
            con.execute("INSERT INTO diagnoses(run,q,issues,source_run) VALUES('copy',1,'[]','source')")
        self.assertTrue(eval_app.source_run_info(self.batch, "source")["available"])
        eval_app.remove_run(self.batch, "source")
        row = eval_app.scored_cases("copy", 0, 50)[0]
        for entry in (row["scores"]["task"], row["diagnosis"]):
            self.assertEqual(eval_app.source_run_info(self.batch, entry["source_run"]),
                             {"id": "source", "available": False, "created": "2026-01-01",
                              "model": "deepseek-account/deepseek-flash"})
        self.assertIsNone(eval_app.source_run_info(self.batch, "missing-legacy")["created"])
        eval_store.delete_batch(self.batch)
        with eval_store.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM deleted_run_sources").fetchone()[0], 0)
