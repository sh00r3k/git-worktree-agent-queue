import json
import tempfile
import unittest
from pathlib import Path

from pmq.retro import retro
from pmq.store import QueueStore


class RetroTest(unittest.TestCase):
    def test_worker_log_metrics_and_review(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            log = root / "worker.json"
            log.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {"type": "error", "error": {"type": "provider.quota"}}
                        ),
                        json.dumps(
                            {
                                "type": "tool_use",
                                "part": {
                                    "state": {
                                        "status": "error",
                                        "error": "This non-interactive run cannot ask",
                                    }
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "tool_use",
                                "part": {
                                    "state": {"status": "error", "error": "test failed"}
                                },
                            }
                        ),
                    ]
                )
            )
            with QueueStore(root / "queue.db") as store:
                task = store.create_task(
                    "pm", "retro", goal="g", acceptance="a", status="ready"
                )
                claimed = store.claim("test")
                run = claimed["run"]
                store.attach_run(
                    run["id"],
                    worktree="unused",
                    branch="agent/q1",
                    log_path=str(log),
                    route={"role": "tester", "model_id": "model/test"},
                )
                store.complete_run(
                    run["id"], run["lease_token"], "failed", error="agent exited with 1"
                )
                (root / "runs").mkdir()
                (root / "runs" / f"{task['id']}-r{run['id']}-review.json").write_text(
                    '{"action":"retry"}'
                )
                rows = retro(store, {"paths": {"runs": str(root / "runs")}}, limit=1)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["role"], "tester")
            self.assertEqual(row["model"], "model/test")
            self.assertEqual(row["provider_errors"], 1)
            self.assertEqual(row["permission_errors"], 1)
            self.assertEqual(row["other_tool_errors"], 1)
            self.assertEqual(row["review"], "retry")


if __name__ == "__main__":
    unittest.main()
