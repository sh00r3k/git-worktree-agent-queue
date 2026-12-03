import unittest

from pmq.dashboard import render
from pmq.store import QueueStore


class OperatorViewTest(unittest.TestCase):
    def test_task_name_is_visible_while_actions_keep_the_permanent_id(self):
        with QueueStore(":memory:") as store:
            task = store.create_task("sample", "Add a proxy", codename="IPv4")
            task_id = task["id"]
            self.assertEqual(task["label"], f"SAM.F.IPv4.{task_id}")
            store.request_input(task_id, "Which provider?")
            store.name_task(task_id, "I", "Hosting")
            expected = f"SAM.I.Hosting.{task_id}"
            self.assertEqual(store.task_details(task_id)["kind"], "code")
            self.assertEqual(
                store.brief()["tasks"]["waiting_user"][0]["label"], expected
            )
            for query in ({}, {"task": [task_id]}, {"view": ["queue"]}):
                self.assertIn(expected, render(store, query).decode())
            self.assertIn(f'name="task" value="{task_id}"', render(store, {}).decode())

    def test_decision_and_filtered_drilldown(self):
        with QueueStore(":memory:") as store:
            task = store.create_task("pm", "Choose release window")
            store.request_input(task["id"], "Friday or Monday?")
            store.create_task("pm", "Unrelated inbox item")
            home = render(store, {}).decode()
            self.assertIn("Friday or Monday?", home)
            self.assertIn("Worker starts per hour", home)
            self.assertIn(f"?task={task['id']}", home)
            decisions = render(
                store, {"view": ["queue"], "state": ["waiting_user"]}
            ).decode()
            self.assertIn("Choose release window", decisions)
            self.assertNotIn("Unrelated inbox item", decisions)
            issues = render(store, {"view": ["queue"], "state": ["issues"]}).decode()
            self.assertIn("No tasks in this state", issues)
            self.assertNotIn("Choose release window", issues)
