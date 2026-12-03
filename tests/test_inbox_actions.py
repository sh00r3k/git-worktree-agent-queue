import unittest
from urllib.parse import urlencode

from pmq.dashboard import form_token
from pmq.store import QueueStore
from tests.api_fixture import ApiServerFixture


class InboxActions(ApiServerFixture, unittest.TestCase):
    def post(self, **fields):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "POST",
                "/dashboard",
                urlencode(fields),
                {
                    "Authorization": "Bearer test-token",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            return conn.getresponse().status
        finally:
            conn.close()

    def test_reply_approval_and_stale_question(self):
        with QueueStore(self.db) as store:
            task = store.create_task("pm", "Question", goal="goal", acceptance="check")[
                "id"
            ]
            store.request_input(task, "When?")

            def fields():
                record = str(
                    store.db.execute(
                        "SELECT MAX(id) FROM events WHERE type='input-requested'"
                    ).fetchone()[0]
                )
                return {
                    "kind": "reply",
                    "task": task,
                    "record": record,
                    "token": form_token("reply", task, record),
                    "answer": "Friday",
                }

            old = fields()
            self.assertEqual(self.post(**{**old, "token": "invalid"}), 403)
            store.request_input(task, "Which Friday?")
            self.assertEqual(self.post(**old), 409)
            fresh = fields()
            self.assertEqual(self.post(**fresh), 303)
            self.assertEqual(self.post(**fresh), 409)
            self.assertIn("Friday", store.get_task(task)["notes"])
            for choice, status in (("approve", "approved"), ("reject", "rejected")):
                tid = store.create_task(
                    "pm", "Decision", goal="goal", acceptance="check", status="ready"
                )["id"]
                aid = store.request_approval(tid, "start", "Run review")["id"]
                form = {
                    "kind": "approval",
                    "task": tid,
                    "record": str(aid),
                    "token": form_token("approval", tid, aid),
                    "choice": choice,
                }
                self.assertEqual(self.post(**form), 303)
                self.assertEqual(self.post(**form), 409)
                self.assertEqual(store.get_approval(aid)["status"], status)
