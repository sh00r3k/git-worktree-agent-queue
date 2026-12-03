from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from typing import Any

from .config import load_config
from .eligibility import analyze_snapshot
from .naming import TYPE_CODES
from .store import APPROVAL_ACTIONS, POLICIES, TASK_STATUSES, QueueError, QueueStore


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="pmq")
    result.add_argument("--db")
    result.add_argument("--config")
    commands = result.add_subparsers(dest="command", required=True)

    add = commands.add_parser("add")
    add.add_argument("project")
    add.add_argument("title")
    add.add_argument("--kind", default="code")
    add.add_argument("--type-code", choices=TYPE_CODES, default="")
    add.add_argument("--codename", default="")
    add.add_argument("--goal", default="")
    add.add_argument("--acceptance", default="")
    add.add_argument("--notes", default="")
    add.add_argument("--policy", choices=POLICIES, default="auto")
    add.add_argument("--priority", type=int, default=3)
    add.add_argument("--not-before")
    add.add_argument("--workspace", default="")
    add.add_argument("--repos", nargs="*", default=[])
    add.add_argument("--ready", action="store_true")
    add.add_argument("--source", default="cli")
    add.add_argument("--dedupe-key")

    naming = commands.add_parser(
        "name", help="Set a display type and a one-word codename"
    )
    naming.add_argument("task_id")
    naming.add_argument("type_code", choices=TYPE_CODES)
    naming.add_argument("codename")

    listing = commands.add_parser("list")
    listing.add_argument("--status", choices=TASK_STATUSES)
    listing.add_argument("--project")
    listing.add_argument("--limit", type=int, default=100)

    show = commands.add_parser("show")
    show.add_argument("task_id")

    triage = commands.add_parser("triage")
    triage.add_argument("task_id")
    triage.add_argument("--project")
    triage.add_argument("--kind")
    triage.add_argument("--title")
    triage.add_argument("--goal")
    triage.add_argument("--acceptance")
    triage.add_argument("--notes")
    triage.add_argument("--policy", choices=POLICIES)
    triage.add_argument("--priority", type=int)
    triage.add_argument("--not-before")
    triage.add_argument("--workspace")
    triage.add_argument("--repos", nargs="*")
    triage.add_argument("--max-attempts", type=int)
    triage.add_argument("--ready", action="store_true")

    question = commands.add_parser("question")
    question.add_argument("task_id")
    question.add_argument("text")
    answer = commands.add_parser("answer")
    answer.add_argument("task_id")
    answer.add_argument("text")
    dependency = commands.add_parser(
        "depends", help="Wait for a reviewed prerequisite branch"
    )
    dependency.add_argument("task_id")
    dependency.add_argument("parent_id")

    defer = commands.add_parser(
        "defer", help="Postpone a task and dismiss its pending decision"
    )
    defer.add_argument("task_id")

    cancel = commands.add_parser("cancel")
    cancel.add_argument("task_id")

    claim = commands.add_parser("claim")
    claim.add_argument("--project")
    claim.add_argument("--worker-id", default="manual")
    claim.add_argument("--lease-seconds", type=int, default=7200)
    claim.add_argument("--manual", action="store_true")

    heartbeat = commands.add_parser("heartbeat")
    heartbeat.add_argument("run_id", type=int)
    heartbeat.add_argument("token")
    heartbeat.add_argument("--lease-seconds", type=int, default=7200)

    finish = commands.add_parser("finish")
    finish.add_argument("run_id", type=int)
    finish.add_argument("token")
    finish.add_argument(
        "outcome", choices=["done", "blocked", "failed", "waiting_user"]
    )
    finish.add_argument("--report", default="")
    finish.add_argument("--log", default="")
    finish.add_argument("--session", default="")
    finish.add_argument("--error", default="")

    review = commands.add_parser("review")
    review.add_argument("task_id")
    review.add_argument(
        "decision", choices=["done", "retry", "blocked", "waiting_user"]
    )
    review.add_argument("--reason", default="")
    review.add_argument("--action", choices=APPROVAL_ACTIONS, default="test")
    reopen = commands.add_parser("re-review")
    reopen.add_argument("task_id")

    approval = commands.add_parser("request-approval")
    approval.add_argument("task_id")
    approval.add_argument("action", choices=APPROVAL_ACTIONS)
    approval.add_argument("reason")
    approval.add_argument("--run-id", type=int)
    approval.add_argument("--head-sha", default="")

    approvals = commands.add_parser("approvals")
    approvals.add_argument("--status", default="pending")

    decide_approval = commands.add_parser("approve")
    decide_approval.add_argument("approval_id", type=int)
    reject_approval = commands.add_parser("reject")
    reject_approval.add_argument("approval_id", type=int)
    reject_approval.add_argument("--actor", default="user")

    notifications = commands.add_parser("notifications")
    notifications.add_argument("--after", type=int, default=0)
    notifications.add_argument("--pending", action="store_true")
    delivered = commands.add_parser("delivered")
    delivered.add_argument("notification_id", type=int)

    recover = commands.add_parser("recover")
    recover.add_argument("--force", action="store_true")
    status = commands.add_parser("status")
    status.add_argument(
        "--text", action="store_true", help="Show a human-readable queue summary"
    )
    retro = commands.add_parser(
        "retro", help="Summarize worker outcomes and log errors"
    )
    retro.add_argument("--task")
    retro.add_argument("--limit", type=int, default=20)
    brief = commands.add_parser("brief")
    brief.add_argument("--project")
    commands.add_parser("pause")
    commands.add_parser("resume")

    decision = commands.add_parser("decide")
    decision.add_argument("text")
    decision.add_argument("--task-id")
    decisions = commands.add_parser("decisions")
    decisions.add_argument("--limit", type=int, default=20)

    commands.add_parser("sessions-tick")
    tick = commands.add_parser("tick")
    tick.add_argument("--project")
    tick.add_argument("--manual", action="store_true")
    tick.add_argument("--no-pm", action="store_true")
    tick.add_argument("--no-worker", action="store_true")

    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8766)

    return result


def run(args: argparse.Namespace) -> Any:
    if args.command == "status":
        config = load_config(args.config, required=args.config is not None)
        with QueueStore(args.db, read_only=True) as store:
            store.db.execute("BEGIN")
            return {**store.status(), "eligibility": analyze_snapshot(config, store.db)}
    with QueueStore(args.db) as store:
        if args.command == "add":
            task = store.create_task(
                args.project,
                args.title,
                kind=args.kind,
                type_code=args.type_code,
                codename=args.codename,
                goal=args.goal,
                acceptance=args.acceptance,
                notes=args.notes,
                status="ready" if args.ready else "inbox",
                dispatch_policy=args.policy,
                priority=args.priority,
                not_before=args.not_before,
                workspace=args.workspace,
                repos=args.repos,
                source=args.source,
                dedupe_key=args.dedupe_key,
            )
            return task
        if args.command == "name":
            return store.name_task(args.task_id, args.type_code, args.codename)
        if args.command == "list":
            return store.list_tasks(
                status=args.status, project=args.project, limit=args.limit
            )
        if args.command == "show":
            task = store.task_details(args.task_id)
            if not task:
                raise QueueError(f"no task {args.task_id}")
            return task
        if args.command == "triage":
            fields = {
                key: getattr(args, key)
                for key in (
                    "project",
                    "kind",
                    "title",
                    "goal",
                    "acceptance",
                    "notes",
                    "priority",
                    "workspace",
                    "repos",
                    "max_attempts",
                )
                if getattr(args, key) is not None
            }
            if args.policy:
                fields["dispatch_policy"] = args.policy
            if args.not_before is not None:
                fields["not_before"] = args.not_before
            current = store.get_task(args.task_id)
            if not current:
                raise QueueError(f"no task {args.task_id}")
            if args.ready and current["status"] not in (
                "inbox",
                "deferred",
                "blocked",
                "failed",
                "ready",
            ):
                raise QueueError(f"cannot queue a task from {current['status']}")
            task = store.update_task(args.task_id, **fields) if fields else current
            if args.ready and current["status"] != "ready":
                task = store.transition(args.task_id, "ready", actor="pm")
            return task
        if args.command == "question":
            return store.request_input(args.task_id, args.text)
        if args.command == "answer":
            return store.provide_input(args.task_id, args.text)
        if args.command == "depends":
            store.wait_for_task(args.task_id, args.parent_id)
            return store.task_details(args.task_id)
        if args.command == "defer":
            return store.transition(
                args.task_id, "deferred", actor="user", reason="Postponed by owner"
            )
        if args.command == "cancel":
            task = store.get_task(args.task_id)
            if not task:
                raise QueueError(f"no task {args.task_id}")
            if task["status"] == "running":
                raise QueueError("stop the worker before cancelling a running task")
            return store.transition(args.task_id, "cancelled", actor="user")
        if args.command == "claim":
            config = load_config(args.config)["queue"]
            claimed = store.claim(
                args.worker_id,
                project=args.project,
                lease_seconds=args.lease_seconds,
                max_running=config["max_running"],
                per_project=config["per_project"],
                manual=args.manual,
            )
            if not claimed:
                return {"claimed": False}
            return claimed
        if args.command == "heartbeat":
            return store.heartbeat(args.run_id, args.token, args.lease_seconds)
        if args.command == "finish":
            return store.complete_run(
                args.run_id,
                args.token,
                args.outcome,
                report_path=args.report,
                log_path=args.log,
                session_id=args.session,
                error=args.error,
            )
        if args.command == "re-review":
            return store.reopen_review(args.task_id)
        if args.command == "review":
            task = store.get_task(args.task_id)
            if not task or task["status"] != "review":
                raise QueueError("review decision requires a task in review")
            if args.decision == "waiting_user":
                return store.request_approval(
                    args.task_id, args.action, args.reason or "owner review required"
                )
            target = {"done": "done", "retry": "ready", "blocked": "blocked"}[
                args.decision
            ]
            return store.transition(
                args.task_id, target, actor="pm", reason=args.reason
            )
        if args.command == "request-approval":
            return store.request_approval(
                args.task_id,
                args.action,
                args.reason,
                run_id=args.run_id,
                head_sha=args.head_sha,
            )
        if args.command == "approvals":
            return store.list_approvals(args.status)
        if args.command in ("approve", "reject"):
            return store.decide_approval(
                args.approval_id,
                args.command == "approve",
                getattr(args, "actor", "user"),
            )
        if args.command == "notifications":
            return store.notifications(args.after, args.pending)
        if args.command == "delivered":
            store.mark_delivered(args.notification_id)
            return {"ok": True}
        if args.command == "recover":
            return {"recovered": store.recover_expired(force=args.force)}
        if args.command == "retro":
            from .retro import retro

            return retro(store, load_config(args.config), args.task, args.limit)
        if args.command == "brief":
            return store.brief(args.project)
        if args.command in ("pause", "resume"):
            store.set_meta("paused", "1" if args.command == "pause" else "0")
            if args.command == "resume":
                store.set_meta("failures_in_row", "0")
            return store.status()
        if args.command == "decide":
            return {"id": store.decide(args.text, task_id=args.task_id)}
        if args.command == "decisions":
            return store.decisions(args.limit)
        if args.command == "sessions-tick":
            from .sessions import tick

            return tick(store, load_config(args.config))
        if args.command == "tick":
            from .runner import Runner

            return Runner(store, load_config(args.config)).tick(
                project=args.project,
                manual=args.manual,
                run_pm=not args.no_pm,
                run_worker=not args.no_worker,
            )
        if args.command == "serve":
            from .api import serve

            serve(
                args.db, host=args.host, port=args.port, config=load_config(args.config)
            )
            return None
    raise QueueError(f"unknown command {args.command}")


def print_status(result: dict[str, Any]) -> None:
    print(
        "Tasks:",
        ", ".join(f"{state} {count}" for state, count in result["tasks"].items()),
    )
    print("Pending approvals:", result["pending_approvals"])
    report = result["eligibility"]
    print(
        f"Eligibility: {report['status']} ({report['eligible']} eligible, "
        f"{report['ready']} ready)"
    )
    for task in report["unclaimable"]:
        print(
            f"{task['id']} [{task['project']}] {task['title']}: "
            + "; ".join(task["reasons"])
        )


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
        result = run(args)
        if args.command == "status" and args.text:
            print_status(result)
        elif result is not None:
            emit(result)
        return 0
    except (
        QueueError,
        ValueError,
        TypeError,
        sqlite3.Error,
        OSError,
        json.JSONDecodeError,
    ) as error:
        print(f"pmq: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
