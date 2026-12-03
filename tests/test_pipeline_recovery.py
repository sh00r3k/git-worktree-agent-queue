import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmq import workflow
from pmq.runner import Runner
from pmq.store import QueueError, QueueStore, runner_gone, runner_identity


class PipelineRecovery(unittest.TestCase):
    def test_crashed_dispatcher_releases_slot_without_waiting_for_lease_expiry(self):
        real = runner_identity()
        if not real.startswith("pm-runner:"):
            self.skipTest("requires Linux process identity")
        self.assertFalse(runner_gone(real))
        boot = real.split(":")
        boot[2] = "previous-boot"
        with QueueStore(":memory:") as store:
            task = store.create_task(
                "p", "recover", goal="work", acceptance="check", status="ready"
            )
            run = store.claim(":".join(boot))["run"]
            self.assertEqual(store.recover_expired(), [])
            store.db.execute(
                "UPDATE runs SET heartbeat_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                (run["id"],),
            )
            store.db.commit()
            self.assertEqual(store.recover_expired(), [task["id"]])
            self.assertEqual(
                store.get_run(run["id"])["error"], "dispatcher process ended"
            )
            self.assertEqual(store.get_task(task["id"])["status"], "ready")

    def test_verification_preserves_blocked_run_and_rejects_duplicate_receipts(self):
        with QueueStore(":memory:") as store:
            task = store.create_task(
                "p", "recover", goal="work", acceptance="check", status="ready"
            )
            run = store.claim("worker")["run"]
            store.complete_run(
                run["id"], run["lease_token"], "blocked", report_path="original"
            )
            record = {
                "worktree": "verified",
                "branch": "agent/q1-r1",
                "report_path": "after-checks",
            }
            new = store.submit_verification(task["id"], run["id"], **record)
            self.assertEqual(store.get_run(run["id"])["report_path"], "original")
            self.assertEqual(new["status"], "succeeded")
            self.assertEqual(store.get_task(task["id"])["status"], "review")
            with self.assertRaises(QueueError):
                store.submit_verification(task["id"], run["id"], **record)

    def test_defer_dismisses_start_without_granting_it(self):
        with QueueStore(":memory:") as s:
            t = s.create_task(
                "p",
                "exercise",
                goal="write",
                acceptance="review",
                status="ready",
                dispatch_policy="ask",
            )["id"]
            approval = s.request_approval(t, "start", "start?")
            s.transition(t, "deferred", actor="user")
            self.assertEqual(s.list_approvals("pending"), [])
            with self.assertRaises(QueueError):
                s.decide_approval(approval["id"], True)
            s.transition(t, "ready", actor="user")
            self.assertIsNone(s.claim("worker"))

    def test_blocked_dependency_only_released_once_after_review(self):
        with tempfile.TemporaryDirectory() as temp, QueueStore(":memory:") as s:
            parent, child = [
                s.create_task("p", name, goal=name, acceptance="check", status="ready")[
                    "id"
                ]
                for name in ("base", "dependent")
            ]
            s.transition(child, "blocked", actor="pm")
            s.wait_for_task(child, parent)
            with self.assertRaises(QueueError):
                s.transition(child, "ready", actor="pm")
            run = s.claim("worker", task_id=parent)["run"]
            receipt = Path(temp) / "report.json"
            s.attach_run(run["id"], branch="agent/base", worktree=temp, log_path="")
            s.complete_run(
                run["id"], run["lease_token"], "done", report_path=str(receipt)
            )
            s.release_prerequisites()
            self.assertEqual(s.get_task(child)["status"], "blocked")
            s.transition(parent, "done", actor="pm")
            s.release_prerequisites()
            self.assertEqual(s.get_task(child)["status"], "blocked")
            receipt.write_text(json.dumps({"revisions": {".": "reviewed-head"}}))
            s.release_prerequisites()
            self.assertEqual(s.get_task(child)["status"], "ready")
            s.transition(child, "blocked", actor="pm", reason="different cause")
            s.release_prerequisites()
            self.assertEqual(s.get_task(child)["status"], "blocked")

    def test_final_json_recovery_never_reads_a_tool_result_as_success(self):
        with tempfile.TemporaryDirectory() as temp:
            log, report = Path(temp) / "log", Path(temp) / "report"
            payload = json.dumps({"status": "done", "summary": "checked"})
            msg = {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": payload},
            }
            log.write_text(
                json.dumps(msg)
                + "\n"
                + json.dumps(
                    {"type": "text", "part": {"type": "text", "text": "incomplete"}}
                )
            )
            Runner.recover_final_report(log, report)
            self.assertFalse(report.exists())
            log.write_text(json.dumps({"type": "tool", "text": payload}))
            Runner.recover_final_report(log, report)
            self.assertFalse(report.exists())
            log.write_text(json.dumps(msg))
            Runner.recover_final_report(log, report)
            self.assertEqual(json.loads(report.read_text())["summary"], "checked")

    def test_declared_multifile_commit_isolated_from_main_and_cannot_stage_extras(self):
        with tempfile.TemporaryDirectory() as folder:
            repo, work = Path(folder) / "source", Path(folder) / "worker"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            for args in (
                ("config", "user.name", "tester"),
                ("config", "user.email", "test@example.com"),
                ("commit", "-q", "--allow-empty", "-m", "base"),
                ("worktree", "add", "-qb", "agent/q1-r1", str(work)),
            ):
                workflow.git(repo, *args)
            # A Git --literal-pathspecs setting inherited by a hook used to break
            # validate-fast's own "git ls-files '*.yml'" in the sample infra repo.
            (work / ".githooks").mkdir()
            hook = work / ".githooks/pre-commit"
            hook.write_text("#!/bin/sh\ngit ls-files '*.yml' | grep -qx fixture.yml\n")
            hook.chmod(0o755)
            (work / "fixture.yml").write_text("ok: true\n")
            workflow.git(work, "add", ".githooks/pre-commit", "fixture.yml")
            workflow.git(work, "commit", "-m", "chore(test): install fixture hook")
            head = workflow.git(repo, "rev-parse", "HEAD")
            pins = workflow.pin_checkouts(work, "agent/q1-r1", [])
            (work / "one").write_text("one")
            (work / "two").write_text("two")
            with self.assertRaises(QueueError):
                workflow.commit_files(pins, ["one"], "Q1")
            self.assertEqual(workflow.git(work, "diff", "--cached", "--name-only"), "")
            with self.assertRaises(QueueError):
                workflow.commit_files(pins, ["../unrelated"], "Q1")
            with patch.dict("os.environ", HOME=folder):
                with self.assertRaisesRegex(QueueError, "verification exited"):
                    workflow.commit_files(pins, ["one", "two"], "Q1", [["false"]])
                self.assertEqual(
                    workflow.git(work, "diff", "--cached", "--name-only"), ""
                )
                self.assertEqual(workflow.git(work, "rev-parse", "HEAD"), pins["."][3])
                logs = workflow.commit_files(
                    pins, ["one", "two"], "Q1", [["test", "-f", "two"]]
                )
                self.assertEqual(len(logs), 1)
                self.assertTrue(Path(logs[0]).is_file())
            self.assertEqual(workflow.git(repo, "rev-parse", "HEAD"), head)
            self.assertEqual(
                workflow.git(work, "diff", "--name-only", "HEAD^", "HEAD"), "one\ntwo"
            )
