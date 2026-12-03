"""Hourly reported usage of PM-managed planner, worker, review and routine calls."""

import json
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from .config import expanded

LOG_NAME = re.compile(r"(Q\d+)-(?:triage|r(\d+)(-review)?)-(\d+)\.json")
ROUTINE_NAME = re.compile(r"(Q\d+)-r(\d+)\.agent")


def count_tokens(event):
    kind = event.get("type")
    if kind == "turn.completed":
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return None
        # Codex input/output counters already include cached input and reasoning.
        fields = [usage.get("input_tokens"), usage.get("output_tokens")]
    elif kind == "step_finish":
        part = event.get("part")
        usage = part.get("tokens") if isinstance(part, dict) else None
        if not isinstance(usage, dict):
            return None
        total = usage.get("total")
        if type(total) is int and total > 0:
            return total
        cache = usage.get("cache", {})
        if not isinstance(cache, dict):
            return None
        fields = [
            usage.get("input"),
            usage.get("output"),
            usage.get("reasoning", 0),
            cache.get("read", 0),
            cache.get("write", 0),
        ]
    else:
        return None
    if all(type(value) is int and value >= 0 for value in fields):
        return sum(fields)
    return None


@lru_cache(maxsize=512)
def _hourly_log(path, mtime_ns, size):
    # Cache aggregates only. Growing files get a fresh key on the next snapshot.
    totals = Counter()
    with path.open("rb") as lines:
        for line in lines:
            if b'"step_finish"' not in line and b'"turn.completed"' not in line:
                continue
            try:
                event = json.loads(line)
                count = count_tokens(event) if isinstance(event, dict) else None
                if count is None:
                    continue
                stamp = event.get("timestamp")
                seconds = (
                    stamp / 1000 if type(stamp) in (int, float) else mtime_ns / 1e9
                )
                hour = utc_hour(datetime.fromtimestamp(seconds, UTC))
                totals[hour] += count
            except (ValueError, OSError, OverflowError):
                continue
    return totals


def utc_hour(stamp):
    return stamp.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def hourly_usage(store, config, *, hours=24, now=None):
    end = utc_hour(now or datetime.now(UTC))
    buckets = [end - timedelta(hours=i) for i in reversed(range(hours))]
    hidden = config.get("dashboard", {}).get("hidden_projects", ())
    projects = {
        row["id"]: row["project"]
        for row in store.db.execute("SELECT id,project FROM tasks")
        if row["project"] not in hidden
    }
    totals = defaultdict(Counter)
    missing = defaultdict(set)
    runs = {
        (row["task_id"], str(row["id"])): (
            row["project"],
            utc_hour(datetime.fromisoformat(row["started_at"])),
        )
        for row in store.db.execute(
            "SELECT r.id, r.task_id, t.project, r.started_at FROM runs r JOIN tasks t ON t.id=r.task_id WHERE r.started_at>=?",
            (buckets[0].isoformat(),),
        )
        if row["task_id"] in projects
    }
    locations = (
        (Path(expanded(config["paths"]["logs"])), LOG_NAME),
        (Path(expanded(config["paths"]["runs"])) / "routines", ROUTINE_NAME),
    )
    for directory, pattern in locations:
        for path in directory.glob("*"):
            match = pattern.fullmatch(path.name)
            if not match or match[1] not in projects:
                continue
            project = projects[match[1]]
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
                hour = utc_hour(datetime.fromtimestamp(stat.st_mtime, UTC))
                if hour < buckets[0]:
                    continue
                counts = _hourly_log(path, stat.st_mtime_ns, stat.st_size)
            except OSError:
                continue
            if match[2] and (pattern is ROUTINE_NAME or not match[3]):
                runs.pop((match[1], match[2]), None)
            if not counts and hour <= end:
                missing[project].add(hour)
            for hour, count in counts.items():
                if buckets[0] <= hour <= end:
                    totals[project][hour] += count
    for project, hour in runs.values():
        if hour <= end:
            missing[project].add(hour)
    return buckets, totals, missing
