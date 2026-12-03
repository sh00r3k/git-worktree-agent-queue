from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

from .naming import TYPE_CODES, task_label

TASK_STATUSES = (
    "inbox",
    "ready",
    "running",
    "review",
    "waiting_user",
    "blocked",
    "done",
    "failed",
    "cancelled",
    "deferred",
)
POLICIES = ("auto", "scheduled", "ask", "manual")
APPROVAL_ACTIONS = ("start", "test", "push", "deploy", "external", "payment")
TRANSITIONS = {
    "inbox": {"ready", "waiting_user", "cancelled"},
    "ready": {"running", "waiting_user", "blocked", "cancelled", "deferred"},
    "running": set(),
    "review": {"done", "ready", "waiting_user", "blocked", "failed", "cancelled"},
    "waiting_user": {"ready", "blocked", "cancelled", "deferred"},
    "deferred": {"ready", "cancelled"},
    "blocked": {"ready", "review", "waiting_user", "cancelled"},
    "failed": {"ready", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  type_code TEXT NOT NULL DEFAULT '',
  codename TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  goal TEXT NOT NULL DEFAULT '',
  acceptance TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  dispatch_policy TEXT NOT NULL DEFAULT 'auto',
  priority INTEGER NOT NULL DEFAULT 3,
  not_before TEXT,
  workspace TEXT NOT NULL DEFAULT '',
  repos TEXT NOT NULL DEFAULT '[]',
  source TEXT NOT NULL DEFAULT 'cli',
  external_ref TEXT,
  dedupe_key TEXT UNIQUE,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 2,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(source, external_ref)
);
CREATE TABLE IF NOT EXISTS prerequisites (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  parent_id TEXT NOT NULL REFERENCES tasks(id),
  released INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  worker_id TEXT NOT NULL,
  status TEXT NOT NULL,
  lease_token TEXT NOT NULL UNIQUE,
  lease_expires_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL DEFAULT '',
  session_id TEXT,
  worktree TEXT,
  branch TEXT,
  report_path TEXT,
  log_path TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  run_id INTEGER REFERENCES runs(id),
  action TEXT NOT NULL,
  reason TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  head_sha TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  decided_by TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT REFERENCES tasks(id),
  run_id INTEGER REFERENCES runs(id),
  actor TEXT NOT NULL,
  type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT REFERENCES tasks(id),
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  delivered_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflows (
  task_id TEXT PRIMARY KEY REFERENCES tasks(id),
  steps TEXT NOT NULL,
  position INTEGER NOT NULL DEFAULT 0,
  base_run INTEGER REFERENCES runs(id),
  feedback TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(status, dispatch_policy, priority, created_at);
CREATE INDEX IF NOT EXISTS runs_active ON runs(status, task_id, lease_expires_at);
CREATE INDEX IF NOT EXISTS approvals_pending ON approvals(status, task_id, action);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE INDEX IF NOT EXISTS notifications_pending ON notifications(delivered_at, id);
"""


def runner_identity():
    pid = os.getpid()
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        ticks = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return f"runner-{pid}"
    return f"pm-runner:{os.uname().nodename}:{boot}:{pid}:{ticks}"


def runner_gone(identity):
    parts = identity.split(":")
    if (
        len(parts) != 5
        or parts[:2] != ["pm-runner", os.uname().nodename]
        or not parts[3].isdigit()
    ):
        return False
    try:
        if Path("/proc/sys/kernel/random/boot_id").read_text().strip() != parts[2]:
            return True
        stat = Path(f"/proc/{parts[3]}/stat").read_text().rsplit(")", 1)[1].split()
        return stat[0] == "Z" or stat[19] != parts[4]
    except FileNotFoundError:
        return Path("/proc/self/stat").exists()
    except (OSError, IndexError):
        return False


def now() -> datetime:
    return datetime.now(UTC)


def stamp(value: datetime | None = None) -> str:
    return (value or now()).isoformat(timespec="seconds")


def parse_stamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def default_db() -> Path:
    return Path(
        os.environ.get("PM_QUEUE_DB", "~/.local/state/wtq/queue.db")
    ).expanduser()


class QueueError(ValueError):
    pass


def valid_repos(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise QueueError("repos must be a list of repository names")
    for name in value:
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or "/" in name
            or "\\" in name
            or any(c.isspace() for c in name)
        ):
            raise QueueError("repos must contain plain repository names")
    return value


class QueueStore:
    def __init__(
        self, path: Path | str | None = None, *, read_only: bool = False
    ) -> None:
        self.path = path or default_db()
        if read_only:
            uri = Path(self.path).expanduser().resolve().as_uri() + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, timeout=30)
            self.db.row_factory = sqlite3.Row
            return
        if str(self.path) != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA busy_timeout = 30000")
        if str(self.path) != ":memory:":
            # Concurrent first opens can return SQLITE_BUSY on the WAL lock
            # upgrade immediately, even with a busy_timeout.
            deadline = time.monotonic() + 30
            while True:
                try:
                    self.db.execute("PRAGMA journal_mode = WAL").fetchone()
                    break
                except sqlite3.OperationalError as error:
                    if (
                        error.sqlite_errorcode != sqlite3.SQLITE_BUSY
                        or time.monotonic() >= deadline
                    ):
                        self.db.close()
                        raise
                    time.sleep(0.02)
        self.db.executescript(SCHEMA)

        def missing_columns():
            existing = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
            return {"type_code", "codename"} - existing

        if missing_columns():
            with self.db:
                self._begin()
                for name in sorted(missing_columns()):
                    self.db.execute(
                        f"ALTER TABLE tasks ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                    )

        def needs_heartbeat():
            return all(
                row["name"] != "heartbeat_at"
                for row in self.db.execute("PRAGMA table_info(runs)")
            )

        if needs_heartbeat():
            with self.db:
                self._begin()
                if needs_heartbeat():
                    self.db.execute(
                        "ALTER TABLE runs ADD COLUMN heartbeat_at TEXT NOT NULL DEFAULT ''"
                    )
                    self.db.execute(
                        "UPDATE runs SET heartbeat_at = started_at WHERE heartbeat_at = ''"
                    )

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _begin(self) -> None:
        self.db.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _task(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["repos"] = json.loads(result["repos"])
        result["label"] = task_label(result)
        return result

    @staticmethod
    def _run(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    @staticmethod
    def _approval(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result["payload"])
        return result

    def _event(
        self,
        actor: str,
        event_type: str,
        *,
        task_id: str | None = None,
        run_id: int | None = None,
        payload: Any = None,
    ) -> int:
        cursor = self.db.execute(
            "INSERT INTO events(task_id, run_id, actor, type, payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, run_id, actor, event_type, self._json(payload or {}), stamp()),
        )
        return int(cursor.lastrowid)

    def _notify(self, task_id: str | None, kind: str, text: str) -> int:
        cursor = self.db.execute(
            "INSERT INTO notifications(task_id, kind, text, created_at) VALUES (?, ?, ?, ?)",
            (task_id, kind, text, stamp()),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _validate_name(type_code: str, codename: str) -> None:
        if type_code and type_code not in TYPE_CODES:
            raise QueueError(f"unknown type code; choose from {', '.join(TYPE_CODES)}")
        if codename and (not codename.isalnum() or len(codename) > 32):
            raise QueueError(
                "codename must be one word of at most 32 letters or digits"
            )

    def name_task(self, task_id: str, type_code: str, codename: str) -> dict[str, Any]:
        self._validate_name(type_code, codename)
        with self.db:
            self._begin()
            task = self.get_task(task_id)
            if not task:
                raise QueueError(f"no task {task_id}")
            if (type_code, codename) != (task["type_code"], task["codename"]):
                self.db.execute(
                    "UPDATE tasks SET type_code=?,codename=?,updated_at=? WHERE id=?",
                    (type_code, codename, stamp(), task_id),
                )
                self._event(
                    "pm",
                    "named",
                    task_id=task_id,
                    payload={"type_code": type_code, "codename": codename},
                )
        return self.get_task(task_id) or {}

    def create_task(
        self,
        project: str,
        title: str,
        *,
        kind: str = "code",
        type_code: str = "",
        codename: str = "",
        goal: str = "",
        acceptance: str = "",
        notes: str = "",
        status: str = "inbox",
        dispatch_policy: str = "auto",
        priority: int = 3,
        not_before: str | None = None,
        workspace: str = "",
        repos: list[str] | None = None,
        source: str = "cli",
        external_ref: str | None = None,
        dedupe_key: str | None = None,
        max_attempts: int = 2,
        actor: str = "user",
    ) -> dict[str, Any]:
        repos = valid_repos([] if repos is None else repos)
        self._validate_name(type_code, codename)
        project, title = project.strip(), title.strip()
        if not project or not title:
            raise QueueError("project and title are required")
        if status not in ("inbox", "ready"):
            raise QueueError("new tasks start in inbox or ready")
        if dispatch_policy not in POLICIES:
            raise QueueError(f"dispatch_policy must be one of {POLICIES}")
        if not_before:
            parse_stamp(not_before)
        if dispatch_policy == "scheduled" and not not_before:
            raise QueueError("scheduled tasks require not_before")
        if status == "ready" and (not goal.strip() or not acceptance.strip()):
            raise QueueError("goal and acceptance are required before ready")
        if max_attempts < 1:
            raise QueueError("max_attempts must be positive")
        created = stamp()
        self._begin()
        try:
            if dedupe_key:
                existing = self.db.execute(
                    "SELECT * FROM tasks WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone()
                if existing:
                    self.db.rollback()
                    return self._task(existing) or {}
            if external_ref:
                existing = self.db.execute(
                    "SELECT * FROM tasks WHERE source = ? AND external_ref = ?",
                    (source, external_ref),
                ).fetchone()
                if existing:
                    self.db.rollback()
                    return self._task(existing) or {}
            next_id = self.db.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(id, 2) AS INTEGER)), 0) + 1 FROM tasks"
            ).fetchone()[0]
            task_id = f"Q{next_id}"
            self.db.execute(
                """INSERT INTO tasks(
                  id, project, kind, type_code, codename, title, goal, acceptance, notes, status, dispatch_policy,
                  priority, not_before, workspace, repos, source, external_ref, dedupe_key,
                  max_attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    project,
                    kind,
                    type_code,
                    codename,
                    title,
                    goal.strip(),
                    acceptance.strip(),
                    notes.strip(),
                    status,
                    dispatch_policy,
                    int(priority),
                    not_before,
                    workspace.strip(),
                    self._json(repos),
                    source,
                    external_ref,
                    dedupe_key,
                    int(max_attempts),
                    created,
                    created,
                ),
            )
            self._event(
                actor,
                "created",
                task_id=task_id,
                payload={"source": source, "title": title},
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_task(task_id) or {}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self._task(
            self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        )

    def list_tasks(
        self,
        *,
        status: str | None = None,
        project: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM tasks WHERE 1=1", []
        if status:
            query += " AND status = ?"
            params.append(status)
        if project:
            query += " AND project = ?"
            params.append(project)
        query += " ORDER BY priority, created_at LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return [self._task(row) or {} for row in self.db.execute(query, params)]

    def task_details(self, task_id: str) -> dict[str, Any] | None:
        task = self.get_task(task_id)
        dependency = self.db.execute(
            "SELECT p.parent_id, p.released, t.status FROM prerequisites p "
            "JOIN tasks t ON t.id=p.parent_id WHERE p.task_id=?",
            (task_id,),
        ).fetchone()
        if task and dependency:
            task["prerequisite"] = dict(dependency)
        flow = self.workflow(task_id)
        if task and flow:
            for index, step in enumerate(flow["steps"]):
                if index < flow["position"]:
                    step["status"] = "done"
                elif index == flow["position"]:
                    step["status"] = task["status"]
                else:
                    step.update(status="waiting", after_step=index)
            task["workflow"] = flow
        return task

    def workflow(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM workflows WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            return None
        return {**dict(row), "steps": json.loads(row["steps"])}

    def update_task(
        self,
        task_id: str,
        actor: str = "pm",
        *,
        triaged: bool = False,
        plan: list | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        allowed = {
            "project",
            "kind",
            "title",
            "goal",
            "acceptance",
            "notes",
            "dispatch_policy",
            "priority",
            "not_before",
            "workspace",
            "repos",
            "max_attempts",
        }
        changes = {
            key: value
            for key, value in fields.items()
            if key in allowed and value is not None
        }
        if not changes:
            raise QueueError("nothing to update")
        current = self.get_task(task_id)
        if not current:
            raise QueueError(f"no task {task_id}")
        if current["status"] not in ("inbox", "ready", "blocked", "failed", "deferred"):
            raise QueueError(f"cannot edit task in {current['status']}")
        if "dispatch_policy" in changes and changes["dispatch_policy"] not in POLICIES:
            raise QueueError(f"dispatch_policy must be one of {POLICIES}")
        if changes.get("not_before"):
            parse_stamp(str(changes["not_before"]))
        merged = {**current, **changes}
        if (triaged or current["status"] == "ready") and (
            not merged["goal"].strip() or not merged["acceptance"].strip()
        ):
            raise QueueError("goal and acceptance cannot be empty on a ready task")
        if merged["dispatch_policy"] == "scheduled" and not merged["not_before"]:
            raise QueueError("scheduled tasks require not_before")
        repos = valid_repos(merged["repos"])
        if "repos" in changes:
            changes["repos"] = self._json(repos)
        changes["updated_at"] = stamp()
        if triaged:
            changes["status"] = "ready"
        assignments = ", ".join(f"{key} = ?" for key in changes)
        self._begin()
        try:
            if triaged:
                if self.get_task(task_id)["status"] != "inbox":
                    raise QueueError("triage requires an inbox task")
                if plan is not None:
                    self.db.execute(
                        "INSERT INTO workflows(task_id,steps) VALUES (?,?)",
                        (task_id, self._json(plan)),
                    )
                self._event(
                    actor,
                    "status:ready",
                    task_id=task_id,
                    payload={"from": "inbox", "reason": "triaged"},
                )
            self.db.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*changes.values(), task_id),
            )
            self._event(actor, "updated", task_id=task_id, payload=fields)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_task(task_id) or {}

    def transition(
        self,
        task_id: str,
        target: str,
        *,
        actor: str,
        reason: str = "",
        run_id: int | None = None,
        notify: bool = True,
        step_verdict: str = "",
    ) -> dict[str, Any]:
        if target not in TASK_STATUSES:
            raise QueueError(f"unknown status {target}")
        self._begin()
        try:
            row = self.db.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            task = self._task(row)
            if not task:
                raise QueueError(f"no task {task_id}")
            flow = self.workflow(task_id)
            if flow and target == "done" and step_verdict != "pass":
                raise QueueError("planned tasks require a passing final review")
            if step_verdict:
                latest = self.db.execute(
                    "SELECT MAX(id) FROM runs WHERE task_id=?", (task_id,)
                ).fetchone()[0]
                if not flow or latest != run_id or task["status"] != "review":
                    raise QueueError("stale workflow review")
                passed = step_verdict == "pass"
                position = flow["position"] + int(passed)
                if passed:
                    target = "done" if position == len(flow["steps"]) else "ready"
                    self.db.execute(
                        "UPDATE tasks SET attempts=0 WHERE id=?", (task_id,)
                    )
                self.db.execute(
                    "UPDATE workflows SET position=?, base_run=?, feedback=? WHERE task_id=?",
                    (position, run_id, "" if passed else reason, task_id),
                )
            if target not in TRANSITIONS[task["status"]]:
                raise QueueError(
                    f"cannot move {task_id} from {task['status']} to {target}"
                )
            if target == "ready":
                valid_repos(task["repos"])
                dependency = self.db.execute(
                    "SELECT parent_id FROM prerequisites p JOIN tasks t ON t.id=p.parent_id "
                    "WHERE task_id=? AND t.status!='done'",
                    (task_id,),
                ).fetchone()
                if dependency:
                    raise QueueError(f"waiting for {dependency[0]}")
                if not task["goal"] or not task["acceptance"]:
                    raise QueueError("goal and acceptance are required before ready")
                if task["dispatch_policy"] == "scheduled" and not task["not_before"]:
                    raise QueueError("scheduled tasks require not_before")
            if target in ("deferred", "cancelled"):
                self.db.execute(
                    "UPDATE approvals SET status=?, decided_at=?, decided_by=? "
                    "WHERE task_id=? AND status='pending'",
                    (target, stamp(), actor, task_id),
                )
            self.db.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (target, stamp(), task_id),
            )
            self._event(
                actor,
                f"status:{target}",
                task_id=task_id,
                run_id=run_id,
                payload={"from": task["status"], "reason": reason},
            )
            if notify and target == "waiting_user":
                self._notify(
                    task_id, "waiting_user", f"{task_id}: {reason or task['title']}"
                )
            elif notify and target == "done":
                self._notify(
                    task_id, "done", f"{task_id}: done — {reason or task['title']}"
                )
            elif notify and target == "failed":
                self._notify(
                    task_id, "failed", f"{task_id}: failed — {reason or task['title']}"
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_task(task_id) or {}

    def wait_for_task(self, task_id, parent_id):
        """Bind a blocked task to one reviewed baseline in the same project."""
        with self.db:
            self._begin()
            task, parent = self.get_task(task_id), self.get_task(parent_id)
            if not task or not parent or task["project"] != parent["project"]:
                raise QueueError("prerequisite must belong to the same project")
            if task["status"] != "blocked":
                raise QueueError("record a prerequisite only for a blocked task")
            ancestors = self.db.execute(
                "WITH RECURSIVE parents(id) AS (VALUES(?) UNION "
                "SELECT parent_id FROM prerequisites JOIN parents ON task_id=id) "
                "SELECT id FROM parents WHERE id=?",
                (parent_id, task_id),
            ).fetchone()
            if ancestors:
                raise QueueError("cyclic prerequisite")
            current = self.db.execute(
                "SELECT parent_id FROM prerequisites WHERE task_id=?", (task_id,)
            ).fetchone()
            if current and current[0] != parent_id:
                raise QueueError("task already has a different prerequisite")
            if not current:
                self.db.execute(
                    "INSERT INTO prerequisites(task_id,parent_id) VALUES(?,?)",
                    (task_id, parent_id),
                )
                self._event(
                    "pm", "prerequisite", task_id=task_id, payload={"parent": parent_id}
                )

    def release_prerequisites(self):
        with self.db:
            self._begin()
            rows = self.db.execute(
                "SELECT p.task_id,p.parent_id FROM prerequisites p JOIN tasks child ON child.id=p.task_id "
                "JOIN tasks parent ON parent.id=p.parent_id WHERE parent.status='done' "
                "AND child.status='blocked' AND p.released=0"
            ).fetchall()
            for row in rows:
                try:
                    baseline = self.prerequisite_run(row["task_id"])
                    receipt = json.loads(Path(baseline["report_path"]).read_text())
                    if not isinstance(receipt, dict) or not receipt.get("revisions"):
                        raise QueueError("reviewed report has no revision")
                except (QueueError, OSError, ValueError) as error:
                    reason = f"Prerequisite {row['parent_id']} needs a verified branch: {error}"
                    last = self.db.execute(
                        "SELECT payload FROM events WHERE task_id=? AND type='status:blocked' ORDER BY id DESC LIMIT 1",
                        (row["task_id"],),
                    ).fetchone()
                    if not last or json.loads(last[0]).get("reason") != reason:
                        self._event(
                            "pm",
                            "status:blocked",
                            task_id=row["task_id"],
                            payload={"reason": reason},
                        )
                    continue
                self.db.execute(
                    "UPDATE prerequisites SET released=1 WHERE task_id=?",
                    (row["task_id"],),
                )
                self.db.execute(
                    "UPDATE tasks SET status='ready',updated_at=? WHERE id=?",
                    (stamp(), row["task_id"]),
                )
                self._event(
                    "pm",
                    "status:ready",
                    task_id=row["task_id"],
                    payload={
                        "from": "blocked",
                        "reason": f"Prerequisite {row['parent_id']} reviewed",
                    },
                )

    def prerequisite_run(self, task_id):
        parent = self.db.execute(
            "SELECT parent_id FROM prerequisites WHERE task_id=?", (task_id,)
        ).fetchone()
        if not parent:
            return None
        run = self.db.execute(
            "SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (parent[0],)
        ).fetchone()
        if (
            self.get_task(parent[0])["status"] != "done"
            or not run
            or not run["branch"]
            or not run["report_path"]
        ):
            raise QueueError(f"missing reviewed baseline from {parent[0]}")
        return dict(run)

    def submit_verification(
        self, task_id, source_run, *, report_path, worktree, branch
    ):
        """Append a supervisor verification without overwriting the original failure."""
        with self.db:
            self._begin()
            task = self.get_task(task_id)
            latest = self.db.execute(
                "SELECT id FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if (
                not task
                or task["status"] != "blocked"
                or not latest
                or latest[0] != source_run
            ):
                raise QueueError("verification does not match the latest blocked task")
            timestamp = stamp()
            run_id = self.db.execute(
                "INSERT INTO runs(task_id,worker_id,status,lease_token,worktree,branch,report_path,"
                "created_at,started_at,finished_at,lease_expires_at) VALUES(?,?,'succeeded',?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    "pm-verification",
                    uuid.uuid4().hex,
                    worktree,
                    branch,
                    report_path,
                    timestamp,
                    timestamp,
                    timestamp,
                    timestamp,
                ),
            ).lastrowid
            self.db.execute(
                "UPDATE tasks SET status='review',updated_at=? WHERE id=?",
                (timestamp, task_id),
            )
            self._event(
                "pm",
                "status:review",
                task_id=task_id,
                run_id=run_id,
                payload={
                    "from": "blocked",
                    "verified_run": source_run,
                    "report": report_path,
                },
            )
        return self.get_run(run_id)

    def reopen_review(self, task_id: str, actor: str = "pm") -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task or task["status"] != "blocked":
            raise QueueError("reopening requires a blocked task")
        run = self.db.execute(
            "SELECT status,report_path FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if not run or run["status"] != "succeeded" or not run["report_path"]:
            raise QueueError("no successful run with a report")
        return self.transition(task_id, "review", actor=actor, reason="review reopened")

    def claim(
        self,
        worker_id: str,
        *,
        project: str | None = None,
        task_id: str | None = None,
        lease_seconds: int = 7200,
        max_running: int = 1,
        per_project: int = 1,
        manual: bool = False,
        eligible: dict[str, list[str]] | None = None,
    ) -> dict[str, Any] | None:
        self._begin()
        try:
            running = self.db.execute(
                "SELECT COUNT(*) FROM tasks WHERE status = 'running'"
            ).fetchone()[0]
            if running >= max_running:
                self.db.rollback()
                return None
            rows = self.db.execute(
                "SELECT * FROM tasks WHERE status = 'ready' ORDER BY priority, created_at"
            ).fetchall()
            selected = None
            for row in rows:
                task = self._task(row) or {}
                if task_id and task["id"] != task_id:
                    continue
                if project and task["project"] != project:
                    continue
                if eligible is not None:
                    if task["project"] not in eligible:
                        continue
                    if not manual and task["kind"] not in eligible[task["project"]]:
                        continue
                if task["not_before"] and parse_stamp(task["not_before"]) > now():
                    continue
                policy = task["dispatch_policy"]
                if policy == "manual" and not manual:
                    continue
                if policy == "scheduled" and not task["not_before"]:
                    continue
                if policy == "ask":
                    approved = self.db.execute(
                        """SELECT 1 FROM approvals
                        WHERE task_id = ? AND action = 'start' AND status = 'approved'""",
                        (task["id"],),
                    ).fetchone()
                    if not approved:
                        continue
                active = self.db.execute(
                    "SELECT COUNT(*) FROM tasks WHERE project = ? AND status = 'running'",
                    (task["project"],),
                ).fetchone()[0]
                if active >= per_project:
                    continue
                selected = task
                break
            if selected is None:
                self.db.rollback()
                return None
            run_id = self._record_claim(selected["id"], worker_id, lease_seconds)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return {"task": self.get_task(selected["id"]), "run": self.get_run(run_id)}

    def _record_claim(self, task_id: str, worker_id: str, lease_seconds: int) -> int:
        created = stamp()
        token = uuid.uuid4().hex
        expires = stamp(now() + timedelta(seconds=lease_seconds))
        cursor = self.db.execute(
            """INSERT INTO runs(
              task_id, worker_id, status, lease_token, lease_expires_at, heartbeat_at,
              created_at, started_at
            ) VALUES (?, ?, 'running', ?, ?, ?, ?, ?)""",
            (task_id, worker_id, token, expires, created, created, created),
        )
        run_id = int(cursor.lastrowid)
        self.db.execute(
            "UPDATE tasks SET status = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
            (created, task_id),
        )
        self._event(
            worker_id,
            "claimed",
            task_id=task_id,
            run_id=run_id,
            payload={"lease_expires_at": expires},
        )
        return run_id

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        return self._run(
            self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        )

    def heartbeat(
        self, run_id: int, token: str, lease_seconds: int = 7200
    ) -> dict[str, Any]:
        current = stamp()
        expires = stamp(now() + timedelta(seconds=lease_seconds))
        cursor = self.db.execute(
            """UPDATE runs SET lease_expires_at = ?, heartbeat_at = ?
            WHERE id = ? AND lease_token = ? AND status = 'running' AND lease_expires_at > ?""",
            (expires, current, run_id, token, current),
        )
        if cursor.rowcount != 1:
            self.db.rollback()
            raise QueueError(f"no active lease for run {run_id}")
        self.db.commit()
        return self.get_run(run_id) or {}

    def attach_run(
        self, run_id: int, *, worktree: str, branch: str, log_path: str, route=None
    ) -> None:
        cursor = self.db.execute(
            "UPDATE runs SET worktree = ?, branch = ?, log_path = ? WHERE id = ? AND status = 'running'",
            (worktree, branch, log_path, run_id),
        )
        if cursor.rowcount != 1:
            self.db.rollback()
            raise QueueError(f"no running run {run_id}")
        if route:
            run = self.get_run(run_id)
            self._event(
                "runner",
                "worker-route",
                task_id=run["task_id"],
                run_id=run_id,
                payload={k: route[k] for k in ("role", "model_id") if k in route},
            )
        self.db.commit()

    def complete_run(
        self,
        run_id: int,
        token: str,
        outcome: str,
        *,
        report_path: str = "",
        log_path: str = "",
        session_id: str = "",
        error: str = "",
        actor: str = "worker",
        input_question: str = "",
    ) -> dict[str, Any]:
        if outcome not in ("done", "blocked", "failed", "waiting_user"):
            raise QueueError("outcome must be done, blocked, failed or waiting_user")
        self._begin()
        try:
            run = self.get_run(run_id)
            if not run or run["lease_token"] != token or run["status"] != "running":
                raise QueueError(f"no active lease for run {run_id}")
            if parse_stamp(run["lease_expires_at"]) <= now():
                raise QueueError(f"lease expired for run {run_id}")
            task = self.get_task(run["task_id"])
            if not task:
                raise QueueError(f"no task for run {run_id}")
            run_status = {
                "done": "succeeded",
                "blocked": "blocked",
                "failed": "failed",
                "waiting_user": "waiting_user",
            }[outcome]
            self.db.execute(
                """UPDATE runs SET status = ?, report_path = ?, log_path = ?, session_id = ?,
                error = ?, finished_at = ? WHERE id = ?""",
                (
                    run_status,
                    report_path,
                    log_path or run["log_path"] or "",
                    session_id,
                    error,
                    stamp(),
                    run_id,
                ),
            )
            if outcome == "done":
                target = "review"
            elif outcome == "failed":
                target = (
                    "ready" if task["attempts"] < task["max_attempts"] else "failed"
                )
            else:
                target = outcome
            self.db.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (target, stamp(), task["id"]),
            )
            self._event(
                actor,
                f"run:{outcome}",
                task_id=task["id"],
                run_id=run_id,
                payload={"target": target, "error": error},
            )
            if input_question and target == "waiting_user":
                self._event(
                    actor,
                    "input-requested",
                    task_id=task["id"],
                    run_id=run_id,
                    payload={"question": input_question},
                )
            if target == "waiting_user":
                self._notify(
                    task["id"],
                    "waiting_user",
                    f"{task['id']}: {input_question or error or task['title']}",
                )
            elif target == "failed":
                self._notify(
                    task["id"], "failed", f"{task['id']}: {error or 'worker failed'}"
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_task(task["id"]) or {}

    def recover_expired(self, force: bool = False) -> list[str]:
        expired = stamp()
        heartbeat_stale = stamp(now() - timedelta(seconds=90))
        self._begin()
        try:
            rows = self.db.execute(
                "SELECT * FROM runs WHERE status = 'running'"
            ).fetchall()
            recovered = []
            for row in rows:
                run = self._run(row) or {}
                dead = (
                    runner_gone(run["worker_id"])
                    and (run["heartbeat_at"] or run["started_at"]) <= heartbeat_stale
                )
                if not force and run["lease_expires_at"] > expired and not dead:
                    continue
                reason = "dispatcher process ended" if dead else "lease expired"
                task = self.get_task(run["task_id"])
                if not task:
                    continue
                target = (
                    "ready" if task["attempts"] < task["max_attempts"] else "failed"
                )
                self.db.execute(
                    "UPDATE runs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
                    (reason, stamp(), run["id"]),
                )
                self.db.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (target, stamp(), task["id"]),
                )
                self._event(
                    "scheduler",
                    "lease-expired",
                    task_id=task["id"],
                    run_id=run["id"],
                    payload={"target": target},
                )
                if target == "failed":
                    self._notify(task["id"], "failed", f"{task['id']}: lease expired")
                recovered.append(task["id"])
            self.db.commit()
            return recovered
        except Exception:
            self.db.rollback()
            raise

    def request_input(
        self, task_id: str, question: str, actor: str = "pm"
    ) -> dict[str, Any]:
        if not question.strip():
            raise QueueError("question is required")
        task = self.get_task(task_id)
        if not task:
            raise QueueError(f"no task {task_id}")
        if task["status"] not in ("inbox", "blocked", "waiting_user"):
            raise QueueError(f"cannot request input from {task['status']}")
        if task["status"] == "waiting_user":
            latest = self.db.execute(
                """SELECT type FROM events
                WHERE task_id = ? AND type IN ('input-requested', 'input-provided', 'approval-requested')
                ORDER BY id DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
            if not latest or latest["type"] != "input-requested":
                raise QueueError(f"task {task_id} has a pending approval")
        else:
            self.transition(
                task_id, "waiting_user", actor=actor, reason=question, notify=False
            )
        self._event(
            actor,
            "input-requested",
            task_id=task_id,
            payload={"question": question.strip()},
        )
        self._notify(task_id, "input", f"{task_id}: {question}")
        self.db.commit()
        return self.get_task(task_id) or {}

    def provide_input(
        self,
        task_id: str,
        text: str,
        actor: str = "user",
        *,
        expected_event: int | None = None,
    ) -> dict[str, Any]:
        if not text.strip():
            raise QueueError("input text is required")
        self._begin()
        try:
            task = self.get_task(task_id)
            if not task:
                raise QueueError(f"no task {task_id}")
            if task["status"] != "waiting_user":
                raise QueueError(f"task {task_id} is not waiting for input")
            latest = self.db.execute(
                """SELECT id,type FROM events
                WHERE task_id = ? AND type IN ('input-requested', 'input-provided', 'approval-requested')
                ORDER BY id DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
            if not latest or latest["type"] != "input-requested":
                raise QueueError(
                    f"task {task_id} needs an approval decision, not more input"
                )
            if expected_event is not None and latest["id"] != expected_event:
                raise QueueError("This question has changed. Refresh the inbox.")
            notes = "\n".join(
                part for part in (task["notes"], f"owner input: {text.strip()}") if part
            )
            self.db.execute(
                "UPDATE tasks SET notes = ?, status = ?, updated_at = ? WHERE id = ?",
                (
                    notes,
                    "inbox",
                    stamp(),
                    task_id,
                ),
            )
            self._event(
                actor, "input-provided", task_id=task_id, payload={"text": text.strip()}
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_task(task_id) or {}

    def request_approval(
        self,
        task_id: str,
        action: str,
        reason: str,
        *,
        run_id: int | None = None,
        payload: dict[str, Any] | None = None,
        head_sha: str = "",
        actor: str = "pm",
    ) -> dict[str, Any]:
        if action not in APPROVAL_ACTIONS:
            raise QueueError(f"action must be one of {APPROVAL_ACTIONS}")
        if not reason.strip():
            raise QueueError("approval reason is required")
        self._begin()
        try:
            task = self.get_task(task_id)
            if not task:
                raise QueueError(f"no task {task_id}")
            existing = self.db.execute(
                "SELECT * FROM approvals WHERE task_id = ? AND action = ? AND status = 'pending'",
                (task_id, action),
            ).fetchone()
            if existing:
                self.db.rollback()
                return self._approval(existing) or {}
            if action == "start" and task["status"] != "ready":
                raise QueueError("start approval requires a ready task")
            if action == "test":
                finished_run = (
                    run_id
                    and self.db.execute(
                        "SELECT 1 FROM runs WHERE id = ? AND task_id = ? AND status != 'running'",
                        (run_id, task_id),
                    ).fetchone()
                )
                if task["status"] != "review" and not (
                    task["status"] == "waiting_user" and finished_run
                ):
                    raise QueueError(
                        "test approval requires a finished run under review"
                    )
            if action in ("push", "deploy", "external") and task["status"] not in (
                "review",
                "waiting_user",
            ):
                raise QueueError(f"{action} approval requires a reviewed result")
            cursor = self.db.execute(
                """INSERT INTO approvals(
                  task_id, run_id, action, reason, payload, head_sha, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    task_id,
                    run_id,
                    action,
                    reason.strip(),
                    self._json(payload or {}),
                    head_sha,
                    stamp(),
                ),
            )
            approval_id = int(cursor.lastrowid)
            if task["status"] != "waiting_user":
                if "waiting_user" not in TRANSITIONS[task["status"]]:
                    raise QueueError(f"cannot request approval from {task['status']}")
                self.db.execute(
                    "UPDATE tasks SET status = 'waiting_user', updated_at = ? WHERE id = ?",
                    (stamp(), task_id),
                )
            self._event(
                actor,
                "approval-requested",
                task_id=task_id,
                run_id=run_id,
                payload={
                    "approval_id": approval_id,
                    "action": action,
                    "reason": reason,
                },
            )
            self._notify(
                task_id,
                "approval",
                f"{task_id}: approval required for {action} — {reason}",
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_approval(approval_id) or {}

    def get_approval(self, approval_id: int) -> dict[str, Any] | None:
        return self._approval(
            self.db.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        )

    def list_approvals(self, status: str | None = "pending") -> list[dict[str, Any]]:
        if status:
            rows = self.db.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM approvals ORDER BY id DESC"
            ).fetchall()
        return [self._approval(row) or {} for row in rows]

    def decide_approval(
        self, approval_id: int, approved: bool, actor: str = "user"
    ) -> dict[str, Any]:
        self._begin()
        try:
            approval = self.get_approval(approval_id)
            if not approval or approval["status"] != "pending":
                raise QueueError(f"no pending approval {approval_id}")
            task = self.get_task(approval["task_id"])
            if not task:
                raise QueueError(f"no task {approval['task_id']}")
            decision = "approved" if approved else "rejected"
            self.db.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
                (decision, stamp(), actor, approval_id),
            )
            if not approved:
                target = "blocked"
            elif approval["action"] == "start":
                if not task["goal"] or not task["acceptance"]:
                    raise QueueError("goal and acceptance are required before start")
                target = "ready"
            elif approval["action"] == "test":
                target = "review" if self.workflow(task["id"]) else "done"
            else:
                target = "waiting_user"
            if task["status"] != target:
                allowed = target in TRANSITIONS[task["status"]] or (
                    approved
                    and approval["action"] == "test"
                    and target in ("done", "review")
                    and task["status"] == "waiting_user"
                )
                if not allowed:
                    raise QueueError(
                        f"cannot move {task['id']} from {task['status']} to {target}"
                    )
                self.db.execute(
                    "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                    (target, stamp(), task["id"]),
                )
            self._event(
                actor,
                f"approval:{decision}",
                task_id=task["id"],
                run_id=approval["run_id"],
                payload={"approval_id": approval_id, "action": approval["action"]},
            )
            if target == "done":
                self._notify(task["id"], "done", f"{task['id']}: verification approved")
            elif approved and target == "waiting_user":
                self._notify(
                    task["id"],
                    "action-approved",
                    f"{task['id']}: {approval['action']} approved; owner action required",
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return self.get_approval(approval_id) or {}

    def decide(
        self, text: str, *, task_id: str | None = None, actor: str = "pm"
    ) -> int:
        if not text.strip():
            raise QueueError("decision text is required")
        self._begin()
        try:
            event_id = self._event(
                actor, "decision", task_id=task_id, payload={"text": text.strip()}
            )
            self.db.commit()
            return event_id
        except Exception:
            self.db.rollback()
            raise

    def decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE type = 'decision' ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result

    def notifications(
        self, after: int = 0, pending: bool = False
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM notifications WHERE id > ?"
        params: list[Any] = [after]
        if pending:
            query += " AND delivered_at IS NULL"
        query += " ORDER BY id LIMIT 200"
        return [dict(row) for row in self.db.execute(query, params)]

    def mark_delivered(self, notification_id: int) -> None:
        self.db.execute(
            "UPDATE notifications SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL",
            (stamp(), notification_id),
        )
        self.db.commit()

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.db.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else default

    def brief(self, project: str | None = None) -> dict[str, Any]:
        """Read the PM desk without claiming work or acknowledging notifications."""
        query = "SELECT * FROM tasks"
        params = []
        if project:
            query += " WHERE project = ?"
            params.append(project)
        query += " ORDER BY priority, created_at"
        groups: dict[str, list[dict[str, Any]]] = {
            status: [] for status in TASK_STATUSES
        }
        for row in self.db.execute(query, params):
            task = dict(row)
            latest = self.db.execute(
                "SELECT id, status, error, session_id, worktree, report_path, "
                "log_path, finished_at FROM runs WHERE task_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            groups[task["status"]].append(
                {
                    key: task[key]
                    for key in (
                        "id",
                        "project",
                        "title",
                        "dispatch_policy",
                        "attempts",
                        "max_attempts",
                        "not_before",
                    )
                }
                | {
                    "label": task_label(task),
                    "latest_run": dict(latest) if latest else None,
                }
            )
        task_ids = {task["id"] for group in groups.values() for task in group}
        return {
            "project": project,
            "paused": self.get_meta("paused", "0") == "1",
            "tasks": groups,
            "pending_approvals": [
                item
                for item in self.list_approvals("pending")
                if item["task_id"] in task_ids
            ],
        }

    def status(self) -> dict[str, Any]:
        counts = {status: 0 for status in TASK_STATUSES}
        for row in self.db.execute(
            "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
        ):
            counts[row["status"]] = row["n"]
        return {
            "tasks": counts,
            "pending_approvals": len(self.list_approvals("pending")),
            "paused": self.get_meta("paused", "0") == "1",
        }
