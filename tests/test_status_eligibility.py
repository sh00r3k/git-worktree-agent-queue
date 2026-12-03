import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmq.cli import main, parser, run
from pmq.store import QueueStore

ROOT = Path(__file__).resolve().parents[1]


class StatusEligibilityTest(unittest.TestCase):
    def test_status_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.db"
            config = Path(directory) / "queue.toml"
            config.write_text("[projects.full-project-name]\nenabled = false\n")
            with QueueStore(db) as store:
                task = store.create_task(
                    "full-project-name",
                    "Pending work",
                    status="ready",
                    goal="complete work",
                    acceptance="work complete",
                )
            cmd = [ROOT / "bin/pmq", "--db", db, "--config", config, "status"]
            result = json.loads(subprocess.check_output(cmd))
            self.assertEqual(result["tasks"]["ready"], 1)
            (blocked,) = result["eligibility"]["unclaimable"]
            self.assertEqual(blocked["id"], task["id"])
            self.assertIn("project disabled", blocked["reasons"])
            output = subprocess.check_output([*cmd, "--text"], text=True)
            self.assertIn(
                f"{task['id']} [full-project-name] Pending work: project disabled",
                output,
            )

            missing = db.with_name("missing.db")
            failure = subprocess.run(
                [ROOT / "bin/pmq", "--db", missing, "status"],
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(failure.returncode, 0)
            self.assertFalse(missing.exists())

    def test_missing_config_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.db"
            config = db.with_name("missing.toml")
            with QueueStore(db):
                pass
            result = subprocess.run(
                [ROOT / "bin/pmq", "--db", db, "--config", config, "status"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"missing configuration file: {config}", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_claim_between_reads_preserves_status_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.db"
            config = db.with_name("queue.toml")
            config.write_text('[projects.demo]\nenabled=true\nauto_kinds=["code"]\n')
            args = parser().parse_args(
                ["--db", str(db), "--config", str(config), "status"]
            )
            read_status = QueueStore.status
            with QueueStore(db) as writer:
                task = writer.create_task(
                    "demo", "Work", status="ready", goal="g", acceptance="a"
                )

                def claim_after_summary(reader):
                    summary = read_status(reader)
                    self.assertIsNotNone(
                        writer.claim("test-worker", task_id=task["id"])
                    )
                    return summary

                with patch.object(QueueStore, "status", claim_after_summary):
                    before = run(args)
                after = run(args)

            for report, ready, running in [(before, 1, 0), (after, 0, 1)]:
                self.assertEqual(report["tasks"]["ready"], ready)
                self.assertEqual(report["tasks"]["running"], running)
                self.assertEqual(report["eligibility"]["ready"], ready)
                self.assertEqual(report["eligibility"]["eligible"], ready)

    def test_config_permission_error_is_a_one_line_diagnostic(self):
        with (
            patch("pmq.cli.run", side_effect=PermissionError("config denied")),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            result = main(["status"])
        self.assertEqual(result, 1)
        self.assertEqual(stderr.getvalue(), "pmq: config denied\n")
