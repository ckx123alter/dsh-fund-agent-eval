import hashlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import end_to_end_joint
import eval_store
import llm_client
import trace_joint


class ModelRouteTests(unittest.TestCase):
    @patch("llm_client.time.sleep")
    def test_retry_only_transient_account_failures(self, sleep):
        for status in (429, 503, 504):
            self.assertTrue(llm_client.retry_judgment(llm_client.AccountError("test", status)))
        for status in (400, 401, 402, 413):
            self.assertFalse(llm_client.retry_judgment(llm_client.AccountError("test", status)))
        self.assertEqual(sleep.call_count, 3)

    def test_baselines_distinguish_providers_with_the_same_model_name(self):
        with TemporaryDirectory() as directory:
            data = Path(directory)
            with (patch.object(eval_store, "DATA", data), patch.object(end_to_end_joint, "DATA", data),
                  patch.object(trace_joint, "DATA", data)):
                eval_store.initialize()
                raw = b"sample"
                digest = hashlib.sha256(raw).hexdigest()
                with eval_store.db() as db:
                    db.execute("UPDATE model_route SET account_model=?", (eval_store.MODEL,))
                    db.execute("INSERT INTO batches(id,sha) VALUES('batch',?)", (digest,))
                    db.execute("INSERT INTO model_settings VALUES(1,'https://example.invalid',?)",(b'unused',))
                    for name, model, source in (("account", "deepseek-account/" + eval_store.MODEL, "deepseek-account"),
                                                ("custom", eval_store.MODEL, hashlib.sha256(b"https://example.invalid").hexdigest())):
                        db.execute("INSERT INTO runs(id,batch,state,model,source_id) VALUES(?,'batch','complete',?,?)", (name, model, source))
                        db.executemany("INSERT INTO scores(run,q,metric,state,score,version) VALUES(?,1,?,'done',1,'v')",
                                       [(name, metric) for metric in eval_store.METRICS])
                for mode, match, other in (("dsh", "account", "custom"), ("custom", "custom", "account")):
                    with eval_store.db() as db:
                        db.execute("UPDATE model_route SET mode=?", (mode,))
                    self.assertEqual(len(end_to_end_joint.baseline_for(digest, match, [1])), 3)
                    self.assertEqual(len(trace_joint.load_baseline(raw, [1], match)), 3)
                    with self.assertRaises(ValueError):
                        end_to_end_joint.baseline_for(digest, other, [1])
                    with self.assertRaises(ValueError):
                        trace_joint.load_baseline(raw, [1], other)
