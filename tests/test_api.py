from __future__ import annotations

import base64
import http.client
import json
import unittest

from pmq.store import QueueStore
from tests.api_fixture import ApiServerFixture


class ApiTest(ApiServerFixture, unittest.TestCase):
    def request(self, method: str, path: str, body=None, token: str = "test-token"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        connection.request(method, path, json.dumps(body or {}), headers)
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        return response.status, payload

    def test_dashboard_auth_and_read_only_credentials(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        header = {
            "Authorization": "Basic " + base64.b64encode(b"pm:test-token").decode()
        }
        try:
            for path in (
                "/dashboard",
                "/dashboard?view=pipelines",
                "/dashboard?task=Q1",
            ):
                conn.request("GET", path)
                response = conn.getresponse()
                self.assertEqual(response.status, 401)
                self.assertIn("Basic", response.getheader("WWW-Authenticate"))
                response.read()
                conn.request("GET", path, headers=header)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertNotIn(b"test-token", response.read())
            conn.request("POST", "/v1/scheduler/pause", headers=header)
            self.assertEqual(conn.getresponse().status, 401)
        finally:
            conn.close()

    def test_auth_and_task_lifecycle(self) -> None:
        self.assertEqual(self.request("GET", "/v1/tasks", token="wrong")[0], 401)
        status, task = self.request(
            "POST",
            "/v1/tasks",
            {
                "project": "sample",
                "title": "from voice",
                "kind": "research",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(task["status"], "inbox")
        status, _ = self.request(
            "POST",
            f"/v1/tasks/{task['id']}/triage",
            {
                "goal": "goal",
                "acceptance": "acceptance",
                "ready": True,
            },
        )
        self.assertEqual(status, 200)
        tasks = self.request("GET", "/v1/tasks?status=ready")[1]
        self.assertEqual([item["id"] for item in tasks], [task["id"]])

    def test_input_approvals_and_notifications(self) -> None:
        unclear = self.request(
            "POST", "/v1/tasks", {"project": "sample", "title": "unclear"}
        )[1]
        self.request(
            "POST", f"/v1/tasks/{unclear['id']}/question", {"question": "which repo?"}
        )
        unclear = self.request(
            "POST", f"/v1/tasks/{unclear['id']}/input", {"text": "details"}
        )[1]
        self.assertEqual(unclear["status"], "inbox")
        task = self.request(
            "POST",
            "/v1/tasks",
            {
                "project": "sample",
                "title": "ready",
                "goal": "goal",
                "acceptance": "acceptance",
                "status": "ready",
            },
        )[1]
        self.request(
            "POST",
            f"/v1/tasks/{task['id']}/approval",
            {"action": "start", "reason": "confirm"},
        )
        approval = self.request("GET", "/v1/approvals")[1][0]
        decided = self.request("POST", f"/v1/approvals/{approval['id']}/approve")[1]
        self.assertEqual(decided["status"], "approved")
        notifications = self.request("GET", "/v1/notifications?pending=1")[1]
        self.assertTrue(notifications)
        self.request("POST", f"/v1/notifications/{notifications[0]['id']}/delivered")

    def test_running_task_cannot_be_requeued_or_reviewed(self) -> None:
        with QueueStore(self.db) as store:
            task = store.create_task(
                "sample",
                "running",
                goal="goal",
                acceptance="acceptance",
                status="ready",
            )
            store.claim("worker")
        self.assertEqual(
            self.request("POST", f"/v1/tasks/{task['id']}/triage", {"ready": True})[0],
            400,
        )
        self.assertEqual(
            self.request(
                "POST", f"/v1/tasks/{task['id']}/review", {"decision": "retry"}
            )[0],
            400,
        )
        with QueueStore(self.db) as store:
            self.assertEqual(store.get_task(task["id"])["status"], "running")
            self.assertIsNone(store.claim("second"))

    def test_pending_test_approval_cannot_be_bypassed(self) -> None:
        with QueueStore(self.db) as store:
            task = store.create_task(
                "sample",
                "review",
                goal="goal",
                acceptance="acceptance",
                status="ready",
            )
            claimed = store.claim("worker")
            store.complete_run(
                claimed["run"]["id"], claimed["run"]["lease_token"], "done"
            )
            approval = store.request_approval(task["id"], "test", "check it")
        self.assertEqual(
            self.request(
                "POST", f"/v1/tasks/{task['id']}/review", {"decision": "done"}
            )[0],
            400,
        )
        with QueueStore(self.db) as store:
            self.assertEqual(store.get_task(task["id"])["status"], "waiting_user")
            self.assertEqual(store.get_approval(approval["id"])["status"], "pending")

    def test_pause_resume_and_decisions(self) -> None:
        paused = self.request("POST", "/v1/scheduler/pause")[1]
        self.assertTrue(paused["paused"])
        resumed = self.request("POST", "/v1/scheduler/resume")[1]
        self.assertFalse(resumed["paused"])
        self.request("POST", "/v1/decisions", {"text": "use one queue"})
        decisions = self.request("GET", "/v1/decisions")[1]
        self.assertEqual(decisions[0]["payload"]["text"], "use one queue")


if __name__ == "__main__":
    unittest.main()
