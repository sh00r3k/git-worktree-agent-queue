import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmq.dashboard import history, render
from pmq.store import QueueStore


class DashboardAliasesTest(unittest.TestCase):
    def test_project_alias_changes_display_only(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {
                "dashboard": {"aliases": {"sample": "VPN"}},
                "paths": {
                    "runs": str(Path(directory) / "runs"),
                    "logs": str(Path(directory) / "logs"),
                },
            }
            with QueueStore(Path(directory) / "queue.db") as store:
                task = store.create_task("sample", "Check display name")
                self.assertEqual(store.get_task(task["id"])["project"], "sample")
                with patch("pmq.dashboard.load_config", return_value=config):
                    board = render(store, {}).decode()
                    details = history(store, store.get_task(task["id"]), config)
                self.assertIn("<th>VPN</th>", board)
                self.assertIn("VPN · inbox", details)
                self.assertNotIn("<th>sample</th>", board)


if __name__ == "__main__":
    unittest.main()
