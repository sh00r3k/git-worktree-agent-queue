import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pmq import workflow
from pmq.config import load_config
from pmq.runner import Runner
from pmq.store import QueueError, QueueStore


def routing_fixture():
    return {
        "models": {
            "astra": "codex/fixture-astra",
            "terra": "codex/fixture-terra",
            "kimi": "kimi-code-plan-global/fixture",
        },
        "planner": {"model": "astra", "agent": "plan"},
        "reviewer": {"model": "astra", "agent": "review"},
        "workers": {
            role: {"model": "astra", "agent": "build"}
            for role in ("implementer", "researcher", "tester")
        },
        "reasoning_effort": "high",
    }


class WorkflowPilot(unittest.TestCase):
    def test_evidence_requires_unique_committed_blob_in_assigned_repository(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        records = []
        for name in ("docs", "site"):
            repo = root / name
            repo.mkdir()
            workflow.git(repo, "init", "-q")
            (repo / "report").write_text("reviewed")
            (repo / "alias").symlink_to("report")
            if name == "docs":
                (repo / "shortlist").touch()
            workflow.git(repo, "add", ".")
            workflow.git(
                repo,
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "fixture",
            )
            (repo / "draft").touch()
            records.append({"worktree_path": str(repo)})
        (root / ".opencode-worktree.json").write_text(
            json.dumps({"repositories": records})
        )
        report = {
            "status": "done",
            "checks": {"check": {"passed": True, "output": "ok"}},
            "revisions": workflow.revisions(root),
        }

        def check(path, allowed=()):
            return workflow.evidence(
                {"check": "check", "artifact": path}, report, root, allowed
            )

        self.assertEqual(check("report", ["docs"]), "")
        self.assertEqual(check("docs/report"), "")
        self.assertEqual(check("shortlist"), "")
        self.assertIn("Ambiguous", check("report"))
        self.assertIn("Missing", check("draft"))
        self.assertIn("Missing", check("report", ["pm"]))
        self.assertIn("Missing", check("docs/report", ["site"]))
        self.assertIn("Missing", check("alias", ["docs"]))
        report["repositories"] = workflow.repository_results(
            workflow.capture_repositories(root)
        )
        (root / ".opencode-worktree.json").write_text(
            json.dumps({"repositories": records[:1]})
        )
        self.assertIn("Ambiguous", check("report"))
        self.assertIn("Missing", check("docs/report", ["site"]))
        (root / ".opencode-worktree.json").unlink()
        self.assertIn("Ambiguous", check("report"))
        single = root / "docs"
        pins = workflow.capture_repositories(single, root / "pm")
        single_report = {
            **report,
            "repositories": workflow.repository_results(pins),
            "revisions": workflow.revisions(single),
        }
        step = {"artifact": "report", "check": "check"}
        self.assertEqual(workflow.evidence(step, single_report, single, ["pm"]), "")
        self.assertIn(
            "Missing", workflow.evidence(step, single_report, single, ["example-docs"])
        )
        self.assertIn("Missing", workflow.evidence(step, single_report, single, ["."]))
        branch = workflow.git(single, "branch", "--show-current")
        with self.assertRaisesRegex(QueueError, "none of the requested repositories"):
            workflow.pin_checkouts(single, branch, ["."], pins)
        self.assertIn(".", workflow.pin_checkouts(single, branch, ["pm"], pins))
        del single_report["repositories"]
        self.assertIn("Missing", workflow.evidence(step, single_report, single, ["pm"]))
        self.assertEqual(workflow.evidence(step, single_report, single, ["docs"]), "")
        report["revisions"]["docs"] = "stale"
        self.assertIn("differ", check("docs/report"))

    def test_model_override_requires_reason(self):
        routing = routing_fixture()
        step = {
            "role": "implementer",
            "goal": "fix",
            "artifact": "source",
            "check": "unit",
            "model": "kimi",
        }
        with self.assertRaises(QueueError):
            workflow.validated_plan([step], routing)
        step["reason"] = "Use Kimi for this pass"
        route = workflow.validated_plan([step], routing)[0]
        self.assertEqual(route["model_id"], routing["models"]["kimi"])

    def test_review_graph_validates_model_verdict(self):
        verdict = workflow.review_graph(lambda: "", lambda: {"action": "done"})
        self.assertEqual(verdict["action"], "done")
        with self.assertRaises(QueueError):
            workflow.review_graph(lambda: "", lambda: {"action": "unknown"})

    def test_restart_repair_and_artifact_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()
            for args in (
                ["init", "-q"],
                ["config", "user.name", "test"],
                ["config", "user.email", "test@example.com"],
                ["commit", "-q", "--allow-empty", "-m", "base"],
            ):
                subprocess.run(["git", *args], cwd=repo, check=True)
            self.enterContext(mock.patch.dict("os.environ", HOME=str(root)))
            agent = root / ".local/bin/agent"
            agent.parent.mkdir(parents=True)
            agent.write_text("""#!/usr/bin/env python3
import json, os, sys, subprocess
from pathlib import Path
assert sys.argv[1] == "exec" and 'forced_login_method="chatgpt"' in sys.argv
assert ('-c', 'model_reasoning_effort="high"') in zip(sys.argv, sys.argv[1:])
model = sys.argv[sys.argv.index("--model")+1]
assert "OPENAI_API_KEY" not in os.environ
if "PM_RUN_REPORT" in os.environ:
    rid = int(os.environ["PM_RUN_ID"])
    assert model.endswith("astra" if rid < 3 else "terra")
    if rid > 1:
        assert Path("deliverable").exists()
    name = "deliverable" if rid < 3 else "result"
    Path(name).write_text(str(rid))
    assert "dispatcher commits" in sys.argv[-1]
    Path(os.environ["PM_RUN_REPORT"]).write_text(json.dumps({"status":"done","summary":"ok",
        "checks":{"unit":{"passed":rid != 1, "output":"test output"}}}))
else:
    assert model.endswith("astra")
    result = {"action":"done","summary":"ok"}
    if "inbox" in sys.argv[-1]:
        result = {"action":"ready","goal":"deliver","acceptance":"reviewed","kind":"code",
                  "dispatch_policy":"auto","steps":[{"role":r,"goal":"complete step","artifact":a,"check":"unit"}
                      for r,a in (("implementer","deliverable"),("tester","result"))]}
    print(json.dumps({"type":"text","part":{"type":"text","text":json.dumps(result)}}))
""")
            agent.chmod(0o755)
            config = load_config()
            config["routing"] = routing_fixture()
            config["queue"].update(auto_triage=True, auto_review=True, min_free_gb=0)
            config["routing"]["workers"]["tester"]["model"] = "terra"
            config["projects"] = {
                "pilot": {
                    "workspace": str(repo),
                    "enabled": True,
                    "auto_kinds": ["code"],
                }
            }
            config["runtime"].update(
                {
                    "codex": str(agent),
                    "opencode": str(agent),
                }
            )
            config["paths"] = {
                key: str(root / key) for key in ("runs", "logs", "pm_home")
            }
            db = root / "queue.db"
            with QueueStore(db) as store:
                task = store.create_task("pilot", "pilot")
                self.assertEqual(Runner(store, config).tick()["action"], "triage")
                details = store.task_details(task["id"])
                self.assertIn(
                    "workflow",
                    details,
                    [
                        dict(row)
                        for row in store.db.execute("SELECT type,payload FROM events")
                    ],
                )
                self.assertEqual(details["workflow"]["steps"][1]["after_step"], 1)
            for status, index in [
                ("review", 0),
                ("ready", 0),
                ("review", 0),
                ("ready", 1),
                ("review", 1),
                ("done", 2),
            ]:
                with QueueStore(db) as store:
                    result = Runner(store, config).tick()
                    self.assertEqual(
                        store.get_task(task["id"])["status"], status, result
                    )
                    self.assertEqual(store.workflow(task["id"])["position"], index)
                    if status == "ready" and index == 0:
                        self.assertIn("unit", store.workflow(task["id"])["feedback"])
            with QueueStore(db) as store:
                self.assertEqual(
                    store.db.execute("SELECT count(*) FROM runs").fetchone()[0], 3
                )
                self.assertEqual(Runner(store, config).tick()["action"], "idle")
