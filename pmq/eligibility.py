"""Read-only snapshot of ready tasks evaluated for normal automatic claim."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .config import load_config
from .store import default_db, now, parse_stamp


def analyze(config, db_path):
    """Report all applicable claim filters without instantiating a QueueStore."""
    uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        return analyze_snapshot(config, connection)


def analyze_snapshot(config, connection):
    """Evaluate claim filters in the caller's read transaction."""
    projects = config.get("projects", {})
    if not isinstance(projects, dict):
        raise TypeError("projects must be a table")
    for name, rule in projects.items():
        if not isinstance(rule, dict) or not isinstance(
            rule.get("enabled", False), bool
        ):
            raise TypeError(f"invalid project configuration for {name}")
        kinds = rule.get("auto_kinds", [])
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            raise ValueError(f"{name}.auto_kinds must be an array of strings")

    limits = config["queue"]
    for key in ("max_running", "per_project"):
        if not isinstance(limits, dict) or type(limits.get(key)) is not int:
            raise ValueError(f"queue.{key} must be an integer")
    interactive_approvals = limits.get("interactive_approvals", False)
    if not isinstance(interactive_approvals, bool):
        raise TypeError("queue.interactive_approvals must be a boolean")

    paused_row = connection.execute(
        "SELECT value FROM meta WHERE key='paused'"
    ).fetchone()
    paused = bool(paused_row and paused_row["value"] == "1")
    running = dict(
        connection.execute(
            "SELECT project, COUNT(*) FROM tasks WHERE status='running' GROUP BY project"
        )
    )
    conversion_ready = connection.execute(
        "SELECT * FROM tasks WHERE 1=1 AND status = ? "
        "ORDER BY priority, created_at LIMIT 100",
        ("ready",),
    ).fetchall()
    ready = connection.execute("""
        SELECT t.id, t.project, t.title, t.kind, t.source, t.dedupe_key,
               t.dispatch_policy, t.not_before,
               EXISTS(SELECT 1 FROM approvals a WHERE a.task_id=t.id
                      AND a.action='start' AND a.status='approved') AS approved,
               EXISTS(SELECT 1 FROM approvals a WHERE a.task_id=t.id
                      AND a.action='start' AND a.status='pending') AS pending
        FROM tasks t WHERE t.status='ready' ORDER BY t.priority, t.created_at
    """).fetchall()

    current = now()
    auto_converted = (
        set() if interactive_approvals else {task["id"] for task in conversion_ready}
    )
    blocked = []
    total_running = sum(running.values())
    for task in ready:
        reasons = []
        project = task["project"]
        rule = projects.get(project)
        if rule is None:
            reasons.append("project missing from configuration")
        elif not rule.get("enabled", False):
            reasons.append("project disabled")
        elif task["kind"] not in rule.get("auto_kinds", []):
            reasons.append(
                f"kind {task['kind']!r} excluded by auto_kinds={rule.get('auto_kinds', [])}"
            )
        if task["not_before"] and parse_stamp(task["not_before"]) > current:
            reasons.append(f"not_before is in the future ({task['not_before']})")
        policy = task["dispatch_policy"]
        if policy == "manual":
            reasons.append("manual dispatch requires a manual claim")
        if policy == "scheduled" and not task["not_before"]:
            reasons.append("scheduled dispatch requires not_before")
        if (
            policy == "ask"
            and task["id"] not in auto_converted
            and not task["approved"]
        ):
            reasons.append(
                "start approval pending"
                if task["pending"]
                else "no approved start action"
            )
        if paused:
            reasons.append("queue paused")
        if total_running >= limits["max_running"]:
            reasons.append("queue max_running limit reached")
        if running.get(project, 0) >= limits["per_project"]:
            reasons.append("queue per_project limit reached")
        if reasons:
            blocked.append(
                {
                    "id": task["id"],
                    "project": project,
                    "title": task["title"],
                    "reasons": reasons,
                }
            )
    return {
        "status": "paused" if paused else "unclaimable" if blocked else "healthy",
        "paused": paused,
        "ready": len(ready),
        "eligible": len(ready) - len(blocked),
        "unclaimable": blocked,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Exit 0 for a completed diagnostic (including unclaimable tasks), "
            "1 for configuration or execution errors, 2 for invalid arguments."
        ),
    )
    parser.add_argument(
        "--config", help="queue TOML path (default: standard queue configuration)"
    )
    parser.add_argument("--db", help="SQLite path (default: standard queue database)")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config, required=True)
        result = analyze(config, args.db or default_db())
    except (OSError, TypeError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
