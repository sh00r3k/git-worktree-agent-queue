"""Compact, secret-free retrospective over existing worker logs."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def log_metrics(path):
    result = {
        "log_present": False,
        "provider_errors": 0,
        "permission_errors": 0,
        "other_tool_errors": 0,
    }
    if not path:
        return result
    source = Path(path)
    try:
        if source.is_symlink() or source.stat().st_size > 100_000_000:
            return result
        with source.open("rb") as handle:
            handle.seek(max(0, source.stat().st_size - 2_000_000))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return result
    result["log_present"] = True
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "error":
            result["provider_errors"] += 1
        if event.get("type") != "tool_use":
            continue
        state = (event.get("part") or {}).get("state") or {}
        if state.get("status") != "error":
            continue
        error = str(state.get("error", ""))
        if any(
            marker in error
            for marker in ("non-interactive", "rejected permission", "prevents you")
        ):
            result["permission_errors"] += 1
        else:
            result["other_tool_errors"] += 1
    return result


def retro(store, config, task_id=None, limit=20):
    parameters = []
    where = ""
    if task_id:
        where = "WHERE r.task_id=?"
        parameters.append(task_id)
    rows = store.db.execute(
        "SELECT r.*,t.project,t.title,t.attempts FROM runs r "
        "JOIN tasks t ON t.id=r.task_id "
        f"{where} ORDER BY r.id DESC LIMIT ?",
        (*parameters, max(1, min(int(limit), 200))),
    ).fetchall()
    output = []
    for run in rows:
        route = store.db.execute(
            "SELECT payload FROM events WHERE run_id=? AND type='worker-route' ORDER BY id DESC LIMIT 1",
            (run["id"],),
        ).fetchone()
        route_data = json.loads(route["payload"]) if route else {}
        started = datetime.fromisoformat(run["started_at"])
        finished = (
            datetime.fromisoformat(run["finished_at"]) if run["finished_at"] else None
        )
        review_path = (
            Path(config["paths"]["runs"]).expanduser()
            / f"{run['task_id']}-r{run['id']}-review.json"
        )
        review = None
        try:
            if review_path.is_file() and not review_path.is_symlink():
                verdict = json.loads(review_path.read_text())
                review = verdict.get("action")
        except (OSError, ValueError):
            review = "unreadable"
        output.append(
            {
                "run_id": run["id"],
                "task_id": run["task_id"],
                "project": run["project"],
                "title": run["title"],
                "attempt": run["attempts"],
                "status": run["status"],
                "duration_seconds": max(
                    0, int(((finished or started) - started).total_seconds())
                )
                if finished
                else None,
                "role": route_data.get("role"),
                "model": route_data.get("model_id"),
                "review": review,
                "error": run["error"],
                **log_metrics(run["log_path"]),
            }
        )
    return output
