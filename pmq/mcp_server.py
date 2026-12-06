from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from .config import load_config
from .runner import Runner
from .store import QueueError, QueueStore


@dataclass(frozen=True)
class TextContent:
    type: str
    text: str


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    inputSchema: dict[str, Any]


def schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or []}


def text(value: Any) -> list[TextContent]:
    return [
        TextContent(
            type="text", text=json.dumps(value, ensure_ascii=False, default=str)
        )
    ]


STRING, INTEGER, BOOLEAN = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
TOOLS = [
    Tool(
        name="pm_brief",
        description="Read the PM briefing: task states, latest execution errors and pending approvals.",
        inputSchema=schema({"project": STRING}),
    ),
    Tool(
        name="pm_add",
        description="Add an inbox task. The default dispatch policy is manual.",
        inputSchema=schema(
            {
                "project": STRING,
                "title": STRING,
                "kind": STRING,
                "type_code": STRING,
                "codename": STRING,
                "goal": STRING,
                "acceptance": STRING,
                "notes": STRING,
                "dispatch_policy": {
                    "type": "string",
                    "enum": ["auto", "scheduled", "ask", "manual"],
                },
                "priority": INTEGER,
                "not_before": STRING,
                "dedupe_key": STRING,
            },
            ["project", "title"],
        ),
    ),
    Tool(
        name="pm_list",
        description="List tasks with optional filters.",
        inputSchema=schema({"status": STRING, "project": STRING, "limit": INTEGER}),
    ),
    Tool(
        name="pm_show",
        description="Show a single task by ID, for example Q1.",
        inputSchema=schema({"id": STRING}, ["id"]),
    ),
    Tool(
        name="pm_status",
        description="Summarize queue state, active runs, and pending approvals.",
        inputSchema=schema({}),
    ),
    Tool(
        name="pm_triage",
        description="Update task details. Setting ready requires a goal and acceptance criteria.",
        inputSchema=schema(
            {
                "id": STRING,
                "project": STRING,
                "kind": STRING,
                "title": STRING,
                "goal": STRING,
                "acceptance": STRING,
                "notes": STRING,
                "dispatch_policy": {
                    "type": "string",
                    "enum": ["auto", "scheduled", "ask", "manual"],
                },
                "priority": INTEGER,
                "not_before": STRING,
                "workspace": STRING,
                "repos": {"type": "array", "items": STRING},
                "ready": BOOLEAN,
            },
            ["id"],
        ),
    ),
    Tool(
        name="pm_answer",
        description="Submit owner input and return the task to the inbox.",
        inputSchema=schema({"id": STRING, "text": STRING}, ["id", "text"]),
    ),
    Tool(
        name="pm_cancel",
        description="Cancel a task that has not started.",
        inputSchema=schema({"id": STRING}, ["id"]),
    ),
    Tool(
        name="pm_approvals",
        description="List pending or resolved approvals.",
        inputSchema=schema({"status": STRING}),
    ),
    Tool(
        name="pm_approve",
        description="Approve an action by numeric ID.",
        inputSchema=schema({"id": INTEGER}, ["id"]),
    ),
    Tool(
        name="pm_reject",
        description="Reject an action by numeric ID.",
        inputSchema=schema({"id": INTEGER}, ["id"]),
    ),
    Tool(
        name="pm_review",
        description="Decide a task in review: done, retry, blocked, or waiting_user.",
        inputSchema=schema(
            {"id": STRING, "decision": STRING, "reason": STRING, "action": STRING},
            ["id", "decision"],
        ),
    ),
    Tool(
        name="pm_reopen_review",
        description="Reopen a blocked review.",
        inputSchema=schema({"id": STRING}, ["id"]),
    ),
    Tool(
        name="pm_pause",
        description="Pause new dispatches. Active workers continue.",
        inputSchema=schema({}),
    ),
    Tool(
        name="pm_resume",
        description="Resume new dispatches.",
        inputSchema=schema({}),
    ),
    Tool(
        name="pm_recover",
        description="Recover expired leases. Use force only after checking that workers are gone.",
        inputSchema=schema({"force": BOOLEAN}),
    ),
    Tool(
        name="pm_tick",
        description="Run one queue tick for review, work, or triage.",
        inputSchema=schema(
            {
                "project": STRING,
                "manual": BOOLEAN,
                "run_pm": BOOLEAN,
                "run_worker": BOOLEAN,
            }
        ),
    ),
    Tool(
        name="pm_decide",
        description="Record a decision in the queue.",
        inputSchema=schema({"text": STRING, "task_id": STRING}, ["text"]),
    ),
    Tool(
        name="pm_decisions",
        description="List recent decisions.",
        inputSchema=schema({"limit": INTEGER}),
    ),
    Tool(
        name="pm_notifications",
        description="List queue notifications.",
        inputSchema=schema({"after": INTEGER, "pending": BOOLEAN}),
    ),
    Tool(
        name="pm_delivered",
        description="Mark a notification as delivered.",
        inputSchema=schema({"id": INTEGER}, ["id"]),
    ),
]


async def list_tools() -> list[Tool]:
    return TOOLS


async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    try:
        with QueueStore() as store:
            if name == "pm_add":
                allowed = {
                    "project",
                    "title",
                    "kind",
                    "type_code",
                    "codename",
                    "goal",
                    "acceptance",
                    "notes",
                    "dispatch_policy",
                    "priority",
                    "not_before",
                    "dedupe_key",
                }
                fields = {
                    key: value for key, value in arguments.items() if key in allowed
                }
                fields.setdefault("kind", "research")
                fields.setdefault("dispatch_policy", "manual")
                return text(store.create_task(**fields, source="mcp", actor="owner"))
            if name == "pm_list":
                return text(
                    store.list_tasks(
                        status=arguments.get("status"),
                        project=arguments.get("project"),
                        limit=arguments.get("limit", 20),
                    )
                )
            if name == "pm_show":
                task = store.task_details(arguments["id"])
                if task is None:
                    raise QueueError(f"unknown task {arguments['id']}")
                return text(task)
            if name == "pm_brief":
                return text(store.brief(arguments.get("project")))
            if name == "pm_status":
                return text(store.status())
            if name == "pm_triage":
                task_id = arguments["id"]
                ready = bool(arguments.pop("ready", False))
                arguments.pop("id")
                current = store.get_task(task_id)
                if not current:
                    raise ValueError(f"no task {task_id}")
                if ready and current["status"] not in (
                    "inbox",
                    "blocked",
                    "failed",
                    "ready",
                ):
                    raise ValueError(f"cannot queue a task from {current['status']}")
                task = store.update_task(task_id, **arguments) if arguments else current
                if ready and current["status"] != "ready":
                    task = store.transition(task_id, "ready", actor="owner")
                return text(task)
            if name == "pm_answer":
                return text(
                    store.provide_input(
                        arguments["id"], arguments["text"], actor="owner"
                    )
                )
            if name == "pm_cancel":
                task = store.get_task(arguments["id"])
                if not task:
                    raise ValueError(f"no task {arguments['id']}")
                if task["status"] == "running":
                    raise ValueError("stop the worker before cancelling")
                return text(
                    store.transition(arguments["id"], "cancelled", actor="owner")
                )
            if name == "pm_approvals":
                return text(store.list_approvals(arguments.get("status", "pending")))
            if name in ("pm_approve", "pm_reject"):
                return text(
                    store.decide_approval(
                        arguments["id"], name == "pm_approve", actor="owner"
                    )
                )
            if name == "pm_review":
                task = store.get_task(arguments["id"])
                if not task or task["status"] != "review":
                    raise ValueError("review decision requires a task in review")
                decision = arguments["decision"]
                if decision == "waiting_user":
                    return text(
                        store.request_approval(
                            task["id"],
                            arguments.get("action", "test"),
                            arguments.get("reason") or "owner review required",
                            actor="owner",
                        )
                    )
                target = {"done": "done", "retry": "ready", "blocked": "blocked"}.get(
                    decision
                )
                if not target:
                    raise ValueError("invalid review decision")
                return text(
                    store.transition(
                        task["id"],
                        target,
                        actor="owner",
                        reason=arguments.get("reason", ""),
                    )
                )
            if name == "pm_reopen_review":
                return text(store.reopen_review(arguments["id"], actor="owner"))
            if name in ("pm_pause", "pm_resume"):
                store.set_meta("paused", "1" if name == "pm_pause" else "0")
                if name == "pm_resume":
                    store.set_meta("failures_in_row", "0")
                return text(store.status())
            if name == "pm_recover":
                return text(
                    {
                        "recovered": store.recover_expired(
                            force=arguments.get("force", False)
                        )
                    }
                )
            if name == "pm_tick":
                result = Runner(store, load_config()).tick(
                    project=arguments.get("project"),
                    manual=arguments.get("manual", False),
                    run_pm=arguments.get("run_pm", True),
                    run_worker=arguments.get("run_worker", True),
                )
                return text(result)
            if name == "pm_decide":
                return text(
                    {
                        "id": store.decide(
                            arguments["text"],
                            task_id=arguments.get("task_id"),
                            actor="owner",
                        )
                    }
                )
            if name == "pm_decisions":
                return text(store.decisions(arguments.get("limit", 20)))
            if name == "pm_notifications":
                return text(
                    store.notifications(
                        arguments.get("after", 0), arguments.get("pending", False)
                    )
                )
            if name == "pm_delivered":
                store.mark_delivered(arguments["id"])
                return text({"ok": True})
        raise ValueError(f"unknown tool {name}")
    except (QueueError, ValueError, KeyError, TypeError) as error:
        return text({"error": str(error)})


PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


def rpc_error(request_id, code, message):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


async def handle(request):
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
    ):
        return rpc_error(None, -32600, "Invalid request")
    if "id" not in request:
        return None
    request_id = request["id"]
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "Invalid parameters")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version
            if version in PROTOCOL_VERSIONS
            else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "git-worktree-agent-queue", "version": "0.2.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [asdict(tool) for tool in await list_tools()]}
    elif method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return rpc_error(request_id, -32602, "Invalid tool call")
        content = await call_tool(name, arguments)
        payload = json.loads(content[0].text)
        result = {
            "content": [asdict(item) for item in content],
            "isError": isinstance(payload, dict) and "error" in payload,
        }
    else:
        return rpc_error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


async def main():
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            response = rpc_error(None, -32700, "Parse error")
        else:
            try:
                response = await handle(request)
            except (OSError, sqlite3.Error):
                response = rpc_error(
                    request.get("id"), -32603, "Queue operation failed"
                )
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


def run_stdio(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["-h"], ["--help"]):
        print(
            "usage: git-worktree-agent-queue [--stdio | --version | --help]\n\n"
            "Start the Git Worktree Agent Queue MCP server over newline-delimited JSON-RPC stdio.\n"
            "For CLI subcommands, run: uvx --from git-worktree-agent-queue wtq --help"
        )
        return 0
    if args in (["-V"], ["--version"]):
        print("git-worktree-agent-queue 0.2.0")
        return 0
    if args and args != ["--stdio"]:
        print(
            f"git-worktree-agent-queue: unrecognized arguments: {' '.join(args)} "
            "(use `wtq` for CLI subcommands)",
            file=sys.stderr,
        )
        return 2
    asyncio.run(main())
    return 0


if __name__ == "__main__":
    raise SystemExit(run_stdio())
