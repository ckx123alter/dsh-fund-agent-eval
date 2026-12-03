import hashlib
import io
import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import chat_runs
import eval_store
import run_service


class ChatRunsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.enterContext(patch.object(eval_store, "DATA", self.data))
        self.enterContext(patch.object(run_service, "account_call", return_value={"models": ["deepseek-flash"]}))
        eval_store.initialize()
        self.raw = json.dumps({"id": 12, "query": "synthetic", "response": {"result": {
            "structuredContent": {"trace_id": "test", "steps": []}}}}).encode()
        self.digest = hashlib.sha256(self.raw).hexdigest()

    def upload(self):
        return eval_store.import_batch(io.BytesIO(self.raw), "sample.jsonl", self.digest)["id"]

    def test_simultaneous_copies_and_invalid_uploads_leave_one_batch(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: self.upload(), range(2)))
        self.assertEqual(ids[0], ids[1])
        with self.assertRaisesRegex(ValueError, "指纹"):
            eval_store.import_batch(io.BytesIO(self.raw), "sample.jsonl", "0" * 64)
        self.assertEqual(len(list(self.data.glob("*.jsonl"))), 1)

    def test_panel_run_reuse_rerun_idempotency_and_session_cleanup(self):
        batch = self.upload()
        panel = run_service.start_run(batch, "panel")["id"]
        def finish(run):
            with eval_store.db() as con:
                con.execute("UPDATE runs SET state='complete' WHERE id=?", (run,))
        finish(panel)
        duplicate = eval_store.import_batch(io.BytesIO(self.raw), "another-panel-copy.jsonl")["id"]
        self.assertEqual(chat_runs.start("A", self.digest, "chat", False)["run"], panel)
        self.assertIsNone(chat_runs.find_run("B"))
        rerun = chat_runs.start("A", self.digest, "new-request", True)["run"]
        finish(rerun)
        self.assertNotEqual(rerun, panel)
        self.assertEqual(chat_runs.start("A", self.digest, "new-request", True)["run"], rerun)
        self.assertEqual(chat_runs.find_run("A")["run"], rerun)
        eval_store.delete_batch(batch)
        self.assertIsNone(chat_runs.find_run("A"))
        eval_store.delete_batch(duplicate)
        self.assertTrue(chat_runs.start("A", self.digest, "after-delete", False)["needs_upload"])
