from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pmq.store import QueueError, QueueStore, stamp


class QueueStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = QueueStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def ready(self, title: str = "task", policy: str = "auto", **kwargs):
        return self.store.create_task(
            "sample",
            title,
            goal="goal",
            acceptance="acceptance",
            status="ready",
            dispatch_policy=policy,
            **kwargs,
        )

    def test_ready_requires_definition_of_done(self) -> None:
        with self.assertRaises(QueueError):
            self.store.create_task("sample", "task", status="ready")
        task = self.store.create_task("sample", "task")
        with self.assertRaises(QueueError):
            self.store.transition(task["id"], "ready", actor="pm")

    def test_invalid_legacy_repos_block_triage_and_ready_transition(self):
        task = self.store.create_task(
            "pm", "task", goal="goal", acceptance="acceptance"
        )
        task_id = task["id"]
        self.store.db.execute("UPDATE tasks SET repos=? WHERE id=?", ('["."]', task_id))
        self.store.db.commit()

        with self.assertRaisesRegex(QueueError, "repository names"):
            self.store.update_task(task_id, triaged=True, title="edited")
        with self.assertRaisesRegex(QueueError, "repository names"):
            self.store.transition(task_id, "ready", actor="pm")
        self.assertEqual(self.store.get_task(task_id)["status"], "inbox")

    def test_brief_reports_failure_without_dispatching_or_exposing_lease(self):
        task = self.ready()
        claimed = self.store.claim("worker")
        self.store.complete_run(
            claimed["run"]["id"],
            claimed["run"]["lease_token"],
            "failed",
            error="worker timeout",
        )
        self.store.create_task("other", "excluded")
        self.store.set_meta("paused", "1")
        before = self.store.get_task(task["id"])
        brief = self.store.brief("sample")
        self.assertTrue(brief["paused"])
        tasks = [item for group in brief["tasks"].values() for item in group]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["latest_run"]["error"], "worker timeout")
        self.assertNotIn("lease_token", tasks[0]["latest_run"])
        self.assertEqual(before, self.store.get_task(task["id"]))

    def test_claim_is_atomic_and_respects_wip(self) -> None:
        low = self.ready("low", priority=5)
        high = self.ready("high", priority=1)
        claimed = self.store.claim("worker-a")
        self.assertEqual(claimed["task"]["id"], high["id"])
        self.assertEqual(claimed["task"]["attempts"], 1)
        self.assertIsNone(self.store.claim("worker-b"))
        self.store.complete_run(
            claimed["run"]["id"], claimed["run"]["lease_token"], "done"
        )
        second = self.store.claim("worker-b")
        self.assertEqual(second["task"]["id"], low["id"])

    def test_running_task_cannot_be_requeued(self) -> None:
        task = self.ready()
        self.store.claim("worker-a")
        with self.assertRaises(QueueError):
            self.store.transition(task["id"], "ready", actor="api")
        self.assertIsNone(self.store.claim("worker-b"))

    def test_ready_task_cannot_lose_definition_of_done(self) -> None:
        task = self.ready()
        with self.assertRaises(QueueError):
            self.store.update_task(task["id"], goal="")

    def test_future_and_manual_tasks_are_not_dispatched(self) -> None:
        future = stamp(datetime.now(UTC) + timedelta(hours=1))
        self.ready("scheduled", "scheduled", not_before=future)
        manual = self.ready("manual", "manual")
        self.assertIsNone(self.store.claim("worker"))
        claimed = self.store.claim("worker", manual=True)
        self.assertEqual(claimed["task"]["id"], manual["id"])

    def test_ask_policy_needs_start_approval(self) -> None:
        task = self.ready("ask", "ask")
        self.assertIsNone(self.store.claim("worker"))
        approval = self.store.request_approval(task["id"], "start", "confirm")
        self.store.decide_approval(approval["id"], True)
        claimed = self.store.claim("worker")
        self.assertEqual(claimed["task"]["id"], task["id"])

    def test_success_goes_through_review(self) -> None:
        task = self.ready()
        claimed = self.store.claim("worker")
        reviewed = self.store.complete_run(
            claimed["run"]["id"], claimed["run"]["lease_token"], "done"
        )
        self.assertEqual(reviewed["status"], "review")
        done = self.store.transition(task["id"], "done", actor="pm", reason="checked")
        self.assertEqual(done["status"], "done")
        self.assertEqual(self.store.notifications()[-1]["kind"], "done")

    def test_failure_retries_then_stops(self) -> None:
        self.ready(max_attempts=1)
        claimed = self.store.claim("worker")
        failed = self.store.complete_run(
            claimed["run"]["id"],
            claimed["run"]["lease_token"],
            "failed",
            error="boom",
        )
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(self.store.claim("worker"))

    def test_expired_lease_is_recovered_once(self) -> None:
        task = self.ready()
        claimed = self.store.claim("worker", lease_seconds=1)
        self.store.db.execute("UPDATE runs SET lease_expires_at = ?", (stamp(),))
        self.store.db.commit()
        self.assertEqual(self.store.recover_expired(), [task["id"]])
        self.assertEqual(self.store.get_task(task["id"])["status"], "ready")
        with self.assertRaises(QueueError):
            self.store.complete_run(
                claimed["run"]["id"], claimed["run"]["lease_token"], "done"
            )

    def test_expired_lease_cannot_heartbeat_or_complete(self) -> None:
        self.ready()
        claimed = self.store.claim("worker", lease_seconds=1)
        self.store.db.execute("UPDATE runs SET lease_expires_at = ?", (stamp(),))
        self.store.db.commit()
        with self.assertRaises(QueueError):
            self.store.heartbeat(claimed["run"]["id"], claimed["run"]["lease_token"])
        with self.assertRaises(QueueError):
            self.store.complete_run(
                claimed["run"]["id"], claimed["run"]["lease_token"], "done"
            )

    def test_test_approval_finishes_task(self) -> None:
        task = self.ready()
        claimed = self.store.claim("worker")
        self.store.complete_run(
            claimed["run"]["id"], claimed["run"]["lease_token"], "done"
        )
        approval = self.store.request_approval(task["id"], "test", "check UI")
        with self.assertRaises(QueueError):
            self.store.transition(task["id"], "done", actor="pm")
        self.store.decide_approval(approval["id"], True)
        self.assertEqual(self.store.get_task(task["id"])["status"], "done")

    def test_owner_input_returns_task_to_pm(self) -> None:
        task = self.store.create_task("sample", "unclear")
        self.store.request_input(task["id"], "which repository?")
        updated = self.store.provide_input(task["id"], "example-docs")
        self.assertEqual(updated["status"], "inbox")
        self.assertIn("example-docs", updated["notes"])
        self.assertEqual(len(self.store.notifications()), 1)

    def test_blocked_task_can_request_owner_input(self) -> None:
        task = self.ready()
        self.store.transition(task["id"], "blocked", actor="pm", reason="failed")
        self.store.request_input(task["id"], "retry saved evidence?")
        updated = self.store.provide_input(task["id"], "yes")
        self.assertEqual(updated["status"], "inbox")
        self.assertIn("owner input: yes", updated["notes"])

    def test_test_approval_requires_finished_work(self) -> None:
        task = self.store.create_task("sample", "not started")
        with self.assertRaises(QueueError):
            self.store.request_approval(task["id"], "test", "pretend it is done")

    def test_repeated_clarification_does_not_transition_twice(self) -> None:
        task = self.store.create_task("sample", "unclear")
        self.store.request_input(task["id"], "first question")
        updated = self.store.request_input(task["id"], "second question")
        self.assertEqual(updated["status"], "waiting_user")
        self.assertEqual(len(self.store.notifications()), 2)

    def test_approval_cannot_be_bypassed_with_input(self) -> None:
        task = self.ready()
        self.store.request_approval(task["id"], "start", "confirm")
        with self.assertRaises(QueueError):
            self.store.provide_input(task["id"], "pretend this is approval")

    def test_external_approval_never_executes_implicitly(self) -> None:
        task = self.ready()
        claimed = self.store.claim("worker")
        self.store.complete_run(
            claimed["run"]["id"], claimed["run"]["lease_token"], "done"
        )
        approval = self.store.request_approval(task["id"], "push", "push branch")
        decided = self.store.decide_approval(approval["id"], True)
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(self.store.get_task(task["id"])["status"], "waiting_user")

    def test_dedupe_and_decisions(self) -> None:
        first = self.store.create_task("sample", "one", dedupe_key="voice-1")
        second = self.store.create_task("sample", "two", dedupe_key="voice-1")
        self.assertEqual(first["id"], second["id"])
        event_id = self.store.decide("use SQLite", task_id=first["id"])
        self.assertEqual(self.store.decisions()[0]["id"], event_id)


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_heartbeat_migration(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "old.db"
        with QueueStore(path) as store:
            store.db.execute("ALTER TABLE runs DROP COLUMN heartbeat_at")
        barrier = threading.Barrier(2, timeout=5)

        class ConcurrentOpen(QueueStore):
            def _begin(self):
                barrier.wait()
                super()._begin()

        def open_store(_):
            with ConcurrentOpen(path) as store:
                return [
                    row["name"] for row in store.db.execute("PRAGMA table_info(runs)")
                ]

        with ThreadPoolExecutor(max_workers=2) as pool:
            for columns in pool.map(open_store, range(2)):
                self.assertEqual(columns.count("heartbeat_at"), 1)

    def test_concurrent_dedupe_returns_the_same_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.db"
            barrier = threading.Barrier(2, timeout=5)

            def create():
                barrier.wait()
                with QueueStore(path) as store:
                    return store.create_task("sample", "voice", dedupe_key="same")

            with ThreadPoolExecutor(max_workers=2) as pool:
                tasks = list(pool.map(lambda _: create(), range(2)))
            self.assertEqual(tasks[0]["id"], tasks[1]["id"])
            with QueueStore(path) as store:
                self.assertEqual(len(store.list_tasks()), 1)
