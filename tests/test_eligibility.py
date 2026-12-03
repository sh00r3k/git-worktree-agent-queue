import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pmq.eligibility import analyze
from pmq.store import SCHEMA

ROOT = Path(__file__).resolve().parents[1]


class EligibilityTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "queue ?#.db"
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.executescript(SCHEMA)
        self.config = {
            "queue": {"max_running": 2, "per_project": 1},
            "projects": {
                "enabled": {"enabled": True, "auto_kinds": ["code"]},
                "disabled": {"enabled": False, "auto_kinds": ["code"]},
                "web-app": {"enabled": True, "auto_kinds": []},
            },
        }

    def task(self, task_id, **fields):
        values = {
            "id": task_id,
            "title": task_id,
            "project": "enabled",
            "kind": "code",
            "status": "ready",
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        }
        values.update(fields)
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        self.conn.execute(
            f"INSERT INTO tasks ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )

    def report(self):
        self.conn.commit()
        return analyze(self.config, self.db)

    def test_policies_and_approvals(self):
        self.task("manual", dispatch_policy="manual")
        self.task("scheduled", dispatch_policy="scheduled")
        self.task("due", dispatch_policy="scheduled", not_before="2000-01-01")
        self.task("future", not_before="2999-01-01")
        for key in ("missing", "pending", "approved"):
            self.task(key, dispatch_policy="ask")
        for task, action, status in (
            ("missing", "test", "approved"),
            ("pending", "start", "pending"),
            ("approved", "start", "approved"),
        ):
            self.conn.execute(
                "INSERT INTO approvals(task_id,action,status,reason,created_at)"
                " VALUES (?,?,?,'test','2026-01-01')",
                (task, action, status),
            )
        report = self.report()
        self.assertEqual(report["eligible"], 4)
        self.assertEqual(
            {r["id"]: r["reasons"] for r in report["unclaimable"]},
            {
                "manual": ["manual dispatch requires a manual claim"],
                "scheduled": ["scheduled dispatch requires not_before"],
                "future": ["not_before is in the future (2999-01-01)"],
            },
        )
        self.config["queue"]["interactive_approvals"] = True
        report = self.report()
        self.assertEqual(report["eligible"], 2)
        self.assertEqual(
            {r["id"]: r["reasons"] for r in report["unclaimable"]},
            {
                "manual": ["manual dispatch requires a manual claim"],
                "scheduled": ["scheduled dispatch requires not_before"],
                "future": ["not_before is in the future (2999-01-01)"],
                "missing": ["no approved start action"],
                "pending": ["start approval pending"],
            },
        )

    def test_only_first_hundred_ask_tasks_auto_convert(self):
        for index in range(100):
            self.task(f"manual-{index:03d}", project="disabled", dispatch_policy="ask")
        self.task("aaa-ask-101", dispatch_policy="ask")
        report = self.report()
        self.assertEqual(report["ready"], 101)
        self.assertEqual(report["eligible"], 0)
        blocked = {row["id"]: row["reasons"] for row in report["unclaimable"]}
        self.assertEqual(blocked["aaa-ask-101"], ["no approved start action"])

    def test_paused_queue_blocks_otherwise_eligible_work(self):
        self.task("candidate")
        self.conn.execute("INSERT INTO meta(key,value) VALUES ('paused','1')")
        report = self.report()
        self.assertEqual(report["status"], "paused")
        self.assertTrue(report["paused"])
        self.assertEqual(report["eligible"], 0)
        self.assertEqual(report["unclaimable"][0]["reasons"], ["queue paused"])

    def test_project_configuration_and_dispatch_filters(self):
        title = "Verify reader analytics"
        self.task(
            "Q76",
            project="web-app",
            title=title,
            source="user-request",
            dispatch_policy="manual",
        )
        self.task("ok")
        self.task("off", project="disabled")
        self.task("absent", project="unknown")
        report = self.report()
        self.assertEqual(report["status"], "unclaimable")
        self.assertEqual((report["ready"], report["eligible"]), (4, 1))
        blocked = {r["id"]: r for r in report["unclaimable"]}
        self.assertEqual(
            blocked["Q76"],
            {
                "id": "Q76",
                "project": "web-app",
                "title": title,
                "reasons": [
                    "kind 'code' excluded by auto_kinds=[]",
                    "manual dispatch requires a manual claim",
                ],
            },
        )
        self.assertEqual(blocked["off"]["reasons"], ["project disabled"])
        self.assertEqual(
            blocked["absent"]["reasons"], ["project missing from configuration"]
        )

    def test_capacity(self):
        self.task("running", status="running")
        self.task("candidate")
        self.config["queue"]["max_running"] = 1
        self.assertEqual(
            self.report()["unclaimable"][0]["reasons"],
            [
                "queue max_running limit reached",
                "queue per_project limit reached",
            ],
        )

    def test_read_only_analysis_sees_uncheckpointed_wal_rows(self):
        config = self.db.parent / "queue.toml"
        config.write_text('[projects.enabled]\nenabled=true\nauto_kinds=["code"]\n')
        command = [
            sys.executable,
            "-m",
            "pmq.eligibility",
            "--config",
            config,
            "--db",
            self.db,
        ]
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA wal_autocheckpoint=0")
        self.task("wal-ready")
        self.conn.commit()
        self.assertTrue(self.db.with_name(self.db.name + "-wal").exists())
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["ready"], 1)
        self.assertEqual(report["eligible"], 1)

    def test_cli_smoke(self):
        config = self.db.parent / "queue.toml"
        config.write_text('[projects.enabled]\nenabled=true\nauto_kinds=["code"]\n')
        command = [
            sys.executable,
            "-m",
            "pmq.eligibility",
            "--config",
            config,
            "--db",
            self.db,
        ]
        self.task("ok")
        self.conn.commit()
        before = self.db.read_bytes()
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "status": "healthy",
                "paused": False,
                "ready": 1,
                "eligible": 1,
                "unclaimable": [],
            },
        )
        self.assertEqual(before, self.db.read_bytes())
        self.task("manual", dispatch_policy="manual")
        self.conn.commit()
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)["status"], "unclaimable")
        missing = self.db.with_name("missing.db")
        result = subprocess.run(
            [*command[:-1], missing], capture_output=True, check=False
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stderr)["status"], "error")
        self.assertFalse(missing.exists())
