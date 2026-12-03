from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pmq.mcp_server import call_tool, list_tools
from pmq.store import QueueStore


class McpServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ, {"PM_QUEUE_DB": str(Path(self.temp.name) / "queue.db")}
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()

    def call(self, name: str, **arguments):
        result = asyncio.run(call_tool(name, arguments))
        return json.loads(result[0].text)

    def test_stdio_initialize_and_tool_call(self):
        messages = [
            {
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "pm_add",
                    "arguments": {"project": "sample", "title": "Wire test"},
                },
            },
        ]
        run = subprocess.run(
            [sys.executable, "-m", "pmq.mcp_server"],
            input="".join(
                json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages
            ),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertIn(
            "pm_add", {tool["name"] for tool in replies[1]["result"]["tools"]}
        )
        result = replies[2]["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"])["status"], "inbox")

    def test_tools_cover_owner_workflow(self) -> None:
        names = {tool.name for tool in asyncio.run(list_tools())}
        self.assertTrue(
            {"pm_add", "pm_list", "pm_triage", "pm_tick", "pm_approve", "pm_pause"}
            <= names
        )

    def test_add_triage_and_status_use_one_database(self) -> None:
        task = self.call("pm_add", project="sample", title="from chat", kind="research")
        self.assertEqual(task["status"], "inbox")
        self.assertEqual(task["dispatch_policy"], "manual")
        ready = self.call(
            "pm_triage",
            id=task["id"],
            goal="goal",
            acceptance="acceptance",
            ready=True,
        )
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(self.call("pm_status")["tasks"]["ready"], 1)
        self.assertEqual(
            self.call("pm_brief", project="sample")["tasks"]["ready"][0]["id"],
            task["id"],
        )
        self.assertEqual(self.call("pm_list", project="sample")[0]["id"], task["id"])
        self.assertEqual(self.call("pm_cancel", id=task["id"])["status"], "cancelled")

    def test_answer_and_approval_errors_are_structured(self) -> None:
        with QueueStore() as store:
            task = store.create_task("sample", "unclear")
            store.request_input(task["id"], "which repo?")
        answered = self.call("pm_answer", id=task["id"], text="docs")
        self.assertEqual(answered["status"], "inbox")
        error = self.call("pm_approve", id=999)
        self.assertIn("error", error)


if __name__ == "__main__":
    unittest.main()
