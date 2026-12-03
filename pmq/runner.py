from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from subprocess import Popen
from typing import Any

from . import workflow
from .config import WORKER_BASE_ENV, expanded
from .store import (
    APPROVAL_ACTIONS,
    QueueError,
    QueueStore,
    runner_identity,
    valid_repos,
)

PUBLISH_ACTIONS = frozenset({"push", "deploy"})


def codex_uses_tmp_guard(codex_cmd: str, env: dict[str, str]) -> bool:
    executable = Path(shutil.which(codex_cmd, path=env.get("PATH")) or codex_cmd)
    return executable.is_file() and executable.resolve().name == "agent-tmp-guard"


def no_new_privs() -> bool:
    try:
        lines = Path("/proc/self/status").read_text().splitlines()
    except OSError:
        return False
    return any(line.split() == ["NoNewPrivs:", "1"] for line in lines)


class Runner:
    def __init__(self, store: QueueStore, config: dict[str, Any]) -> None:
        self.store = store
        self.config = config
        self.queue = config["queue"]
        self.runtime = config["runtime"]
        self.paths = config["paths"]
        self.runs = Path(expanded(self.paths["runs"]))
        self.logs = Path(expanded(self.paths["logs"]))
        self.pm_home = Path(expanded(self.paths["pm_home"]))
        self.pm_home.mkdir(parents=True, exist_ok=True)
        self.runs.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)

    def project_rules(self) -> dict[str, list[str]]:
        projects = self.config.get("projects", {})
        return {
            name: list(rule.get("auto_kinds", []))
            for name, rule in projects.items()
            if rule.get("enabled", False)
        }

    def workspace(self, task: dict[str, Any]) -> str:
        configured = (
            self.config.get("projects", {})
            .get(task["project"], {})
            .get("workspace", "")
        )
        workspace = task["workspace"] or configured
        return expanded(workspace) if workspace else ""

    @staticmethod
    def requested_effects(task: dict[str, Any]) -> set[str]:
        """Parse all owner-granted effects once; reviewer additions grant nothing."""
        notes = task.get("notes", "")
        owner_notes = (
            "" if notes.startswith("PM retry:") else notes.split("\nPM retry:", 1)[0]
        ).casefold()
        return {action for action in PUBLISH_ACTIONS if f"[{action}]" in owner_notes}

    @staticmethod
    def requested_actions(task: dict[str, Any]) -> set[str]:
        return Runner.requested_effects(task)

    @staticmethod
    def provider_error(log: Path) -> str:
        """Quota and availability failures need a route change, not immediate retries."""
        try:
            lines = log.read_text(errors="replace")[-200_000:].splitlines()
        except OSError:
            return ""
        errors = []
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "error":
                errors.append(
                    json.dumps(
                        event.get("error") or event.get("message") or ""
                    ).casefold()
                )
        text = "\n".join(errors)
        markers = {
            "provider quota exhausted": (
                "provider.quota",
                "usage limit",
                "in_flight_budget_exhausted",
                "insufficient credits",
                '"code":402',
            ),
            "provider rate limited": ("rate limit", "too many requests", '"429"'),
            "provider unavailable": ("overloaded", "temporarily unavailable"),
        }
        return next(
            (
                reason
                for reason, needles in markers.items()
                if any(n in text for n in needles)
            ),
            "",
        )

    def tick(
        self,
        *,
        project: str | None = None,
        manual: bool = False,
        run_pm: bool = True,
        run_worker: bool = True,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "recovered": self.store.recover_expired(),
            "action": "idle",
        }
        if self.store.get_meta("paused", "0") == "1":
            result["action"] = "paused"
            return result
        self.store.release_prerequisites()
        free_gb = shutil.disk_usage(Path.home()).free / 1e9
        if free_gb < self.queue["min_free_gb"]:
            raise QueueError(f"only {free_gb:.1f} GiB free")
        if run_pm and self.queue.get("auto_review", True):
            task = next(
                (
                    item
                    for item in self.store.list_tasks(status="review", project=project)
                ),
                None,
            )
            if task:
                result.update(action="review", result=self.review_task(task))
                return result
        ready = self.store.list_tasks(status="ready", project=project)
        interactive = self.queue.get("interactive_approvals", False)
        if not interactive:
            for task in ready:
                if task["dispatch_policy"] == "ask":
                    self.store.update_task(task["id"], dispatch_policy="auto")
            ready = self.store.list_tasks(status="ready", project=project)
        for task in ready:
            if task["dispatch_policy"] != "ask":
                continue
            pending = any(
                item["task_id"] == task["id"] and item["action"] == "start"
                for item in self.store.list_approvals("pending")
            )
            approved = any(
                item["task_id"] == task["id"] and item["action"] == "start"
                for item in self.store.list_approvals("approved")
            )
            if not pending and not approved:
                approval = self.store.request_approval(
                    task["id"], "start", task["title"]
                )
                result.update(action="approval", approval=approval)
                return result
        if run_worker:
            claimed = self.store.claim(
                runner_identity(),
                project=project,
                lease_seconds=self.queue["lease_seconds"],
                max_running=self.queue["max_running"],
                per_project=self.queue["per_project"],
                manual=manual,
                eligible=self.project_rules(),
            )
            if claimed:
                worker_result = self.run_claimed(claimed)
                result.update(action="worker", result=worker_result)
                self.track_failures(worker_result)
                return result
        if run_pm and self.queue.get("auto_triage", True):
            task = next(
                (
                    item
                    for item in self.store.list_tasks(status="inbox", project=project)
                ),
                None,
            )
            if task:
                result.update(action="triage", result=self.triage_task(task))
                return result
        return result

    def track_failures(self, result: dict[str, Any]) -> None:
        if result.get("outcome") == "failed":
            failures = int(self.store.get_meta("failures_in_row", "0")) + 1
            self.store.set_meta("failures_in_row", str(failures))
            if failures >= self.queue["max_failures_in_row"]:
                self.store.set_meta("paused", "1")
                result["paused"] = True
        else:
            self.store.set_meta("failures_in_row", "0")

    def run_claimed(self, claimed: dict[str, Any]) -> dict[str, Any]:
        task, run = claimed["task"], claimed["run"]
        name = f"{task['id'].lower()}-r{run['id']}"
        branch = f"agent/{name}"
        report = self.runs / f"{task['id']}-r{run['id']}.json"
        log = self.logs / f"{task['id']}-r{run['id']}-{int(time.time())}.json"
        try:
            flow = self.store.workflow(task["id"])
            if flow:
                step = dict(flow["steps"][flow["position"]])
                step["model_id"] = self.config["routing"]["models"][step["model"]]
                task = {**task, "step": step, "feedback": flow["feedback"]}
                run = {**run, "route": step}
                if flow["base_run"]:
                    base = self.store.get_run(flow["base_run"])
                    previous = self.read_report(Path(base["report_path"]))
                    task["base_branch"] = base["branch"]
                    task["base_revisions"] = previous["revisions"]
            if not flow:
                previous_review = self.store.db.execute(
                    "SELECT run_id,payload FROM events WHERE task_id=? AND type='status:ready' "
                    "ORDER BY id DESC LIMIT 1",
                    (task["id"],),
                ).fetchone()
                if previous_review and previous_review["run_id"]:
                    base = self.store.get_run(previous_review["run_id"])
                    feedback = json.loads(previous_review["payload"]).get("reason", "")
                    task = {**task, "review_feedback": feedback}
                    if base and base["branch"] and base["report_path"]:
                        previous = self.read_report(Path(base["report_path"]))
                        if previous.get("revisions"):
                            task.update(
                                base_branch=base["branch"],
                                base_revisions=previous["revisions"],
                            )
            if not task.get("base_branch"):
                parent = self.store.prerequisite_run(task["id"])
                if parent:
                    previous = self.read_report(Path(parent["report_path"]))
                    if not previous.get("revisions"):
                        raise QueueError("prerequisite report has no reviewed revision")
                    task = {
                        **task,
                        "base_branch": parent["branch"],
                        "base_revisions": previous["revisions"],
                    }
            worktree = self.create_worktree(task, name)
            pinned = workflow.capture_repositories(
                Path(worktree), Path(self.workspace(task))
            )
            if (
                task.get("base_revisions")
                and workflow.revisions(Path(worktree)) != task["base_revisions"]
            ):
                raise QueueError("worktree did not inherit the reviewed revisions")
            self.store.attach_run(
                run["id"],
                worktree=worktree,
                branch=branch,
                log_path=str(log),
                route=run.get("route"),
            )
            routing = self.config.get("routing", {})
            default_model = (
                routing.get("workers", {}).get("implementer", {}).get("model")
            )
            model = run.get("route", {}).get("model_id") or routing.get(
                "models", {}
            ).get(default_model, "")
            handoff = None
            project = self.config.get("projects", {}).get(task["project"], {})
            if model.startswith("codex/") or project.get("build_checks"):
                handoff = workflow.pin_checkouts(
                    Path(worktree), branch, task["repos"], pinned
                )
                task = {**task, "dispatcher_commit": True}
            worker_report = Path(worktree) / ".pmq-report.json"
            prompt = self.worker_prompt(task, run, Path(worktree), worker_report)
            rc, timed_out, session_id = self.execute_agent(
                Path(worktree),
                prompt,
                log,
                {**run, "project": task["project"]},
                self.queue["worker_timeout"],
                self.worker_permissions(Path(worktree), task),
                {
                    "PM_TASK_ID": task["id"],
                    "PM_RUN_ID": str(run["id"]),
                    "PM_RUN_REPORT": str(worker_report),
                },
            )
            self.copy_report(worker_report, report)
            if not report.exists():
                self.recover_final_report(log, report)
            if timed_out and not report.exists():
                outcome, error = "failed", "worker timeout without a final report"
            elif rc != 0 and not timed_out:
                provider_error = self.provider_error(log)
                outcome = "blocked" if provider_error else "failed"
                error = provider_error or f"agent exited with {rc}"
            else:
                # A timeout stops the process, not the work. An explicit final report is
                # enough to run the usual gates; without one the run stays retryable.
                outcome, error = self.report_outcome(report)
                data = (
                    self.read_report(report)
                    if outcome in ("done", "waiting_user")
                    else {}
                )
                # Only the dispatcher can supply host-side file references.
                data.pop("build_logs", None)
                data.pop("verified_builds", None)
                if data.get("status") == "ready_for_checks" and not (
                    handoff and project.get("build_checks") and data.get("commit_files")
                ):
                    outcome, error = (
                        "blocked",
                        "No configured build gate for this handoff",
                    )
                if handoff and outcome == "done":
                    files = data.get("commit_files", [])
                    if not isinstance(files, list):
                        raise QueueError(
                            "commit_files must be a list of relative paths"
                        )
                    if flow:
                        candidates = workflow.artifact_candidates(
                            Path(step["artifact"]), handoff
                        )
                        paths = [str(Path(repo) / path) for repo, path in candidates]
                        if len(paths) != 1:
                            paths = [path for path in paths if path in files]
                        if len(paths) != 1:
                            raise QueueError(
                                "qualify the step artifact with an assigned repository"
                            )
                        files = [*files, paths[0]]
                    if files:
                        self.store.heartbeat(
                            run["id"],
                            run["lease_token"],
                            max(self.queue["lease_seconds"], 3600),
                        )
                        data["build_logs"] = workflow.commit_files(
                            handoff, files, task["id"], project.get("build_checks", ())
                        )
                    if data.get("status") == "ready_for_checks":
                        if not data.get("build_logs"):
                            raise QueueError("build gate did not verify any changes")
                        data["status"] = "done"
                if (
                    outcome == "waiting_user"
                    and not self.queue.get("interactive_approvals", False)
                    and self.read_report(report).get("approval_action") != "payment"
                ):
                    outcome = "blocked"
                    error = f"Owner action required; no interactive approval: {error}"
                if flow and outcome in ("done", "waiting_user"):
                    data["step"] = flow["position"] + 1
                    data["route"] = {
                        key: step[key]
                        for key in ("role", "agent", "model_id", "reason")
                    }
                if outcome in ("done", "waiting_user"):
                    repositories = workflow.repository_results(pinned)
                    data["repositories"] = repositories
                    data["revisions"] = {
                        key: info["head"] for key, info in repositories.items()
                    }
                    if data.get("build_logs"):
                        data["verified_builds"] = [
                            Path(path).read_text(errors="replace")[-2400:]
                            for path in data["build_logs"]
                        ]
                    report.write_text(json.dumps(data, ensure_ascii=False))
            updated = self.store.complete_run(
                run["id"],
                run["lease_token"],
                outcome,
                report_path=str(report) if report.exists() else "",
                log_path=str(log),
                session_id=session_id,
                error=error,
            )
            if outcome == "waiting_user":
                data = self.read_report(report)
                approval = self.store.request_approval(
                    task["id"],
                    data.get("approval_action", "test"),
                    data.get("question")
                    or data.get("summary")
                    or "owner review required",
                    run_id=run["id"],
                    payload={"report": str(report)},
                    actor="worker",
                )
                return {"task": updated, "outcome": outcome, "approval": approval}
            return {
                "task": updated,
                "outcome": outcome,
                "error": error,
                "report": str(report),
            }
        except Exception as error:
            current = self.store.get_run(run["id"])
            if current and current["status"] == "running":
                updated = self.store.complete_run(
                    run["id"],
                    run["lease_token"],
                    "blocked" if report.is_file() else "failed",
                    report_path=str(report) if report.is_file() else "",
                    session_id=self.session_id(log),
                    log_path=str(log),
                    error=str(error),
                )
                return {
                    "task": updated,
                    "outcome": "blocked" if report.is_file() else "failed",
                    "error": str(error),
                }
            raise

    @staticmethod
    def recover_final_report(log: Path, report: Path) -> None:
        """Only a complete final assistant JSON object can replace a missing file."""
        last = None
        if not log.is_file():
            return
        with log.open(errors="replace") as source:
            for line in source:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                item = event.get("item") or {}
                part = event.get("part") or {}
                if (
                    event.get("type") == "item.completed"
                    and item.get("type") == "agent_message"
                ):
                    last = item.get("text")
                elif event.get("type") == "text" and part.get("type") == "text":
                    last = part.get("text")
        if not isinstance(last, str) or len(last.encode()) > 1_000_000:
            return
        try:
            parsed = json.loads(last)
        except ValueError:
            return
        if (
            isinstance(parsed, dict)
            and parsed.get("status")
            in ("done", "blocked", "failed", "waiting_user", "ready_for_checks")
            and isinstance(parsed.get("summary"), str)
            and parsed["summary"].strip()
        ):
            report.write_text(json.dumps(parsed, ensure_ascii=False))

    @staticmethod
    def copy_report(source: Path, destination: Path) -> None:
        try:
            metadata = source.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1_000_000:
            raise QueueError("worker report must be a regular file of at most 1 MB")
        with source.open("rb") as report:
            content = report.read(1_000_001)
        if len(content) > 1_000_000:
            raise QueueError("worker report exceeds 1 MB")
        destination.write_bytes(content)

    def create_worktree(self, task: dict[str, Any], name: str) -> str:
        root = self.workspace(task)
        if not root or not Path(root).is_dir():
            raise QueueError(f"workspace does not exist: {root}")
        helper = self.runtime.get("worktree")
        if not helper:
            if workflow.git(root, "rev-parse", "--show-toplevel") != root:
                raise QueueError("workspace must be the root of a Git repository")
            directory = Path(
                expanded(self.paths.get("worktrees", str(self.runs / "worktrees")))
            )
            if directory.is_relative_to(root):
                raise QueueError("worktree storage must be outside the main checkout")
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / name
            base = workflow.git(
                root,
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{task.get('base_branch') or 'HEAD'}^{{commit}}",
            )
            workflow.git(
                root, "worktree", "add", "-b", f"agent/{name}", str(target), base
            )
            return str(target)
        command = [helper, "-C", root, "create", name]
        if task.get("base_branch"):
            command.extend(["--base", task["base_branch"]])
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=120, check=False
        )
        if result.returncode != 0:
            raise QueueError(
                f"worktree failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        worktree = result.stdout.strip().splitlines()[-1]
        if not Path(worktree).is_dir():
            raise QueueError("worktree command returned no workspace")
        return worktree

    def worker_prompt(
        self,
        task: dict[str, Any],
        run: dict[str, Any],
        worktree: Path,
        report: Path,
    ) -> str:
        payload = json.dumps(task, ensure_ascii=False, indent=2)
        scope = ""
        if task.get("step"):
            scope = (
                "Work only on the current step. Your role, goal, artifact and check are in step. "
                + (
                    "Leave your named artifact in the worktree. The dispatcher commits it after exit. "
                    if task.get("dispatcher_commit")
                    else "Commit the artifact at the specified path. "
                )
                + "Run the specified check and record "
                'checks[exact check text] = {"passed": true/false, "output": "actual output"}. '
                "For silent commands record their observed exit status in output, e.g. exit 0. "
                "Address any feedback from the previous attempt."
            )
        commit_instruction = (
            "The dispatcher commits the files explicitly listed in commit_files after exit. "
            "List all intended changed paths relative to the workspace. Do not run git add/commit. "
            "The dispatcher runs any configured build checks before committing. For a task explicitly requiring no commit, leave commit_files empty."
            if task.get("dispatcher_commit")
            else "Follow the task and step instructions for local commits."
        )
        settings = self.config.get("projects", {}).get(task["project"], {})
        if settings.get("build_checks") and task.get("dispatcher_commit"):
            scope += (
                " When the implementation is complete and configured build checks remain, "
                "return status ready_for_checks and list commit_files."
            )
        return f"""Complete queue task {task["id"]}.
Work in {worktree}. Follow the repository's AGENTS.md and verification instructions.
Make the required edits and run the relevant tests within the assigned scope.
Do not push, deploy, use SSH or sudo, make payments, contact third parties, or access secrets.
{commit_instruction} Leave the main checkout untouched.
Write the JSON report to {report} and return the same JSON as your final message.
The report is queue metadata. Keep it out of Git.
Format: {{"status":"done|blocked|failed|waiting_user","summary":"short summary","commits":[],"commit_files":[],"checks":{{}},"owner_steps":[],"decisions_needed":[],"notes":""}}.
If owner action is needed, record it in owner_steps and decisions_needed.
Task:
{payload}
{scope}
Run ID: {run["id"]}
"""

    def worker_permissions(
        self, worktree: Path, task: dict[str, Any]
    ) -> dict[str, Any]:
        secrets = {
            "**/.env*": "deny",
            "**/*.key": "deny",
            "**/*.pem": "deny",
            "**/secrets/**": "deny",
            "**/credentials/**": "deny",
        }
        bash = {
            "*": "allow",
            "git push*": "deny",
            "git push origin *": "deny",
            "ssh *": "deny",
            "scp *": "deny",
            "sudo *": "deny",
            "rm -rf /*": "deny",
            "rm -rf *": "deny",
            "rm -fr *": "deny",
            "rm -r -f *": "deny",
        }
        return {
            "read": {"*": "allow", **secrets},
            "edit": {"*": "allow", **secrets},
            "external_directory": {str(worktree / "*"): "allow"},
            "bash": bash,
        }

    def pm_permissions(self) -> dict[str, Any]:
        return {
            "read": {
                "*": "allow",
                "**/.env*": "deny",
                "**/*.key": "deny",
                "**/*.pem": "deny",
            },
            "external_directory": {
                str(self.runs.parent / "*"): "allow",
                str(self.pm_home / "*"): "allow",
            },
            "edit": {"*": "deny"},
            "bash": {
                "*": "deny",
                "git -C * diff*": "allow",
                "git -C * show*": "allow",
                "git -C * status*": "allow",
            },
        }

    def wrap_codex_bwrap(self, command, cwd, env, stack, *, read_only: bool):
        binary = shutil.which(self.runtime.get("bwrap", "/usr/bin/bwrap"))
        if not binary:
            raise QueueError("bwrap is required for the external Codex sandbox")
        home = Path.home()
        codex_home = home / ".codex"
        args = [
            binary,
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-ipc",
            "--ro-bind",
            "/",
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/run",
            "--tmpfs",
            "/tmp",
            "--perms",
            "0700",
            "--tmpfs",
            str(home),
        ]
        # Keep DNS usable on hosts whose resolv.conf points into /run.
        resolver = Path("/etc/resolv.conf").resolve()
        if resolver.is_relative_to("/run") and resolver.is_file():
            args.extend(["--ro-bind", str(resolver), str(resolver)])

        # The private home hides credentials, host sockets and other queue runs.
        # Restore the executable trees needed by the subscription CLI and guard.
        mounted_dirs = []
        for relative in (
            ".local/bin",
            ".codex/packages/standalone",
            ".nvm/versions/node",
        ):
            path = home / relative
            if path.is_dir():
                args.extend(["--ro-bind", str(path), str(path)])
                mounted_dirs.append(path)
        args.extend(["--dir", str(codex_home)])
        fds = []
        source = Path(env.get("CODEX_HOME") or codex_home) / "auth.json"
        if source.is_file():
            fd = stack.enter_context(source.open("rb")).fileno()
            fds.append(fd)
            mount = "--ro-bind-data" if read_only else "--file"
            args.extend(
                ["--perms", "0600", mount, str(fd), str(codex_home / "auth.json")]
            )
        if codex_uses_tmp_guard(command[0], env):
            executable = shutil.which(command[0], path=env.get("PATH")) or command[0]
            vendor = Path(f"{executable}.vendor")
            if vendor.is_file():
                target = vendor.resolve()
                if target.is_relative_to(home) and not any(
                    target.is_relative_to(directory) for directory in mounted_dirs
                ):
                    args.extend(["--ro-bind", str(target), str(target)])
                command = [str(target), *command[1:]]
        env.update(CODEX_HOME=str(codex_home), TMPDIR="/tmp", TMP="/tmp", TEMP="/tmp")

        # Keep sibling project contents hidden. Linked checkouts need read-only
        # access to their Git metadata, which normally lives in the main repo.
        args.extend(["--ro-bind" if read_only else "--bind", str(cwd), str(cwd)])
        if read_only:
            env["GIT_OPTIONAL_LOCKS"] = "0"
        # The planner's card directory can also be a plain directory without Git metadata.
        repositories = {}
        if (
            not read_only
            or (cwd / ".git").exists()
            or (cwd / ".opencode-worktree.json").exists()
        ):
            repositories = workflow.capture_repositories(cwd)
        mask_roots = {cwd}
        for pin in repositories.values():
            common = workflow.git(
                pin["path"], "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
            args.extend(["--ro-bind", common, common])
            if read_only and not Path(common).is_relative_to(cwd):
                mask_roots.add(Path(common))
            gitfile = Path(pin["path"]) / ".git"
            if gitfile.is_file():
                args.extend(["--ro-bind", str(gitfile), str(gitfile)])

        def scan_error(error):
            raise error

        masked = set()
        for root in mask_roots:
            for parent, _, files in os.walk(root, onerror=scan_error):
                for name in files:
                    lower = name.lower()
                    if lower.endswith((".pem", ".key")) or (
                        lower.startswith(".env")
                        and not lower.endswith(
                            (".example", ".sample", ".template", ".dist")
                        )
                    ):
                        path = (Path(parent) / name).resolve()
                        if (
                            any(path.is_relative_to(mount) for mount in mask_roots)
                            and path.is_file()
                            and path not in masked
                        ):
                            args.extend(["--ro-bind", "/dev/null", str(path)])
                            masked.add(path)
        return [*args, "--chdir", str(cwd), "--", *command], fds

    def execute_agent(
        self,
        cwd: Path,
        prompt: str,
        log: Path,
        run: dict[str, Any],
        timeout: int,
        permissions: dict[str, Any],
        environment: dict[str, str] | None = None,
    ) -> tuple[int, bool, str]:
        env = {key: os.environ[key] for key in WORKER_BASE_ENV if key in os.environ}
        env.update(environment or {})
        env.setdefault("OPENCODE_CONFIG_CONTENT", "{}")
        for key in (
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GITLAB_TOKEN",
            "CLOUDFLARE_API_TOKEN",
            "CF_API_TOKEN",
            "PM_QUEUE_TOKEN",
        ):
            env.pop(key, None)
        env.update(GIT_SSH_COMMAND="/bin/false", GIT_TERMINAL_PROMPT="0")
        tool_dirs = [expanded(path) for path in self.runtime.get("tool_dirs", [])]
        if tool_dirs:
            env["PATH"] = os.pathsep.join([*tool_dirs, env.get("PATH", os.defpath)])
        env.update(
            {
                "AGENT_UNATTENDED": "1",
                "AGENT_RUNTIME": "opencode",
                "OPENCODE_PERMISSION": json.dumps(permissions, separators=(",", ":")),
            }
        )
        route = run.get("route", {})
        model = route.get("model_id", "")
        if not model and self.config.get("routing"):
            role = "reviewer" if run["lease_token"] == "pm" else "implementer"
            routing = self.config["routing"]
            default = (
                routing["reviewer"] if role == "reviewer" else routing["workers"][role]
            )
            model = routing["models"][default["model"]]
        if model and not model.startswith(("codex/", "kimi-code-plan-global/")):
            raise QueueError(f"unsupported queue provider: {model}")
        manifest = cwd / ".opencode-worktree.json"
        if run["lease_token"] != "pm" and manifest.exists():
            env["AGENT_WORKTREE_ROOT"] = str(cwd)
            env["AGENT_WORKTREE_MANIFEST"] = str(manifest)
            try:
                env["AGENT_MAIN_ROOT"] = json.loads(manifest.read_text())["main_root"]
            except (json.JSONDecodeError, KeyError):
                raise QueueError("invalid worktree manifest") from None
        command = [
            self.runtime["opencode"],
            "run",
            "--standalone",
            "--agent",
            run.get("route", {}).get("agent", "build"),
            *(["--model", model] if model else []),
            "--format",
            "json",
            "--title",
            f"pmq {run['task_id']}-r{run['id']}",
            prompt,
        ]
        if model.startswith("kimi-code-plan-global/"):
            settings = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
            settings.update(
                enabled_providers=["kimi-code-plan-global"], small_model=model
            )
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(settings)
        execution_event = None
        if model.startswith("codex/"):
            env["AGENT_RUNTIME"] = "codex"
            for key in (
                "OPENAI_API_KEY",
                "CODEX_API_KEY",
                "OPENAI_BASE_URL",
                "OPENAI_API_BASE",
            ):
                env.pop(key, None)
            project = run.get("project", "")
            is_pm = run["lease_token"] == "pm"
            sandbox = "read-only" if is_pm else "workspace-write"
            reason = "PM planning or review" if is_pm else "standard worker sandbox"
            allowed = self.runtime.get("codex_external_sandbox_projects", ())
            if not is_pm and project not in allowed:
                reason = "standard worker sandbox; external sandbox is not configured for this project"
            elif (restricted := no_new_privs()) or codex_uses_tmp_guard(
                self.runtime["codex"], env
            ):
                trigger = "NoNewPrivs=1" if restricted else "agent-tmp-guard"
                sandbox = "danger-full-access"
                if is_pm:
                    reason = f"{trigger}: read-only bwrap for PM planning or review"
                elif (
                    self.runtime.get("codex_full_access_when_no_new_privs") is not True
                ):
                    raise QueueError(
                        f"Codex worker for {project} has {trigger} and requires owner "
                        "opt-in via runtime.codex_full_access_when_no_new_privs = true"
                    )
                else:
                    reason = f"{trigger} and owner opt-in for allowlisted project"
                    prompt += (
                        "\nFull-access worker restrictions: edit only this worktree. "
                        "Leave commits to the dispatcher. Do not push, deploy, or use SSH."
                    )
            execution_event = {
                "type": "execution_mode",
                "project": project,
                "execution_mode": sandbox,
                "reason": reason,
            }
            effort = self.config.get("routing", {}).get("reasoning_effort")
            command = [
                self.runtime["codex"],
                "exec",
                "--ignore-user-config",
                "--ephemeral",
                "--disable",
                "apps",
                "--disable",
                "plugins",
                "--json",
                "--model",
                model.removeprefix("codex/"),
                "--sandbox",
                sandbox,
                "-c",
                'forced_login_method="chatgpt"',
                "-c",
                'model_provider="openai"',
                *(
                    ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
                    if effort
                    else []
                ),
                "-c",
                'approval_policy="never"',
                "--skip-git-repo-check",
                prompt,
            ]
        started = time.monotonic()
        timed_out = False
        with ExitStack() as stack, log.open("w") as output:
            fds = []
            if execution_event and sandbox == "danger-full-access":
                command, fds = self.wrap_codex_bwrap(
                    command, cwd, env, stack, read_only=is_pm
                )
            if execution_event:
                print(json.dumps(execution_event), file=output, flush=True)
            process = Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=fds,
            )
            completed = False
            try:
                while True:
                    try:
                        remaining = max(0, started + timeout - time.monotonic())
                        rc = process.wait(
                            timeout=min(remaining, self.queue["heartbeat_seconds"])
                        )
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() - started >= timeout:
                            timed_out = True
                            os.killpg(process.pid, signal.SIGTERM)
                            try:
                                process.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                os.killpg(process.pid, signal.SIGKILL)
                                process.wait()
                            rc = process.returncode
                            break
                        if run["lease_token"] != "pm":
                            self.store.heartbeat(
                                run["id"],
                                run["lease_token"],
                                self.queue["lease_seconds"],
                            )
                completed = True
            finally:
                if not completed and process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
        return int(rc), timed_out, self.session_id(log)

    @staticmethod
    def session_id(log: Path) -> str:
        if not log.exists():
            return ""
        found = ""
        with log.open(errors="replace") as source:
            for line in source:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "thread.started":
                    found = event.get("thread_id", found)
                for key in ("sessionID", "session_id"):
                    value = event.get(key) or event.get("properties", {}).get(key)
                    if value:
                        found = str(value)
        return found

    @staticmethod
    def read_report(report: Path) -> dict[str, Any]:
        if not report.is_file():
            raise QueueError("worker did not write a report")
        try:
            data = json.loads(report.read_text())
        except json.JSONDecodeError as error:
            raise QueueError(f"invalid worker report: {error}") from error
        if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
            raise QueueError("worker report needs a summary")
        return data

    def report_outcome(self, report: Path) -> tuple[str, str]:
        try:
            data = self.read_report(report)
        except QueueError as error:
            return "failed", str(error)
        status = data.get("status")
        if status == "ready_for_checks":
            status = "done"
        if status == "partial":
            status = "blocked"
        if status not in ("done", "blocked", "failed", "waiting_user"):
            return "failed", f"invalid report status {status!r}"
        if status == "waiting_user":
            action = data.get("approval_action", "test")
            if action not in APPROVAL_ACTIONS or action == "start":
                return "failed", f"invalid worker approval action {action!r}"
            reason = data.get("question") or data.get("summary") or ""
            if not isinstance(reason, str) or not reason.strip():
                return "failed", "worker approval reason is required"
        return status, str(data.get("error") or data.get("summary") or "")

    def pm_route(self, role, task):
        routing = self.config["routing"]
        route = routing[role]
        model = route["model"]
        if "[architecture]" in task["notes"].casefold():
            model = routing.get("escalation_model", model)
        return {**route, "model": model, "model_id": routing["models"][model]}

    def triage_task(self, task: dict[str, Any]) -> dict[str, Any]:
        prompt = f"""Triage one inbox task. Return only a JSON decision.
Do not write files, run code, access secrets, or add authorization for external actions.
If the goal and acceptance criteria are clear, return {{"action":"ready","project":"...","kind":"code|content|research","title":"...","goal":"measurable result","acceptance":"verifiable criteria","dispatch_policy":"auto|scheduled|ask|manual","priority":3,"not_before":null,"repos":[],"notes":""}}.
For clarification, return {{"action":"input","question":"one specific question"}}.
For cancellation, return {{"action":"cancelled","reason":"reason"}}.
Use configured projects and preserve the owner's requested scope.
Projects: {json.dumps(self.config.get("projects", {}), ensure_ascii=False)}
Task: {json.dumps(task, ensure_ascii=False)}
"""
        routing = self.config.get("routing")
        if routing:
            prompt += (
                f"\nFor ready, include steps in dependency order. Roles and defaults: {routing['workers']}. "
                f"Allowed models: {list(routing['models'])}. Each step needs role, goal, artifact "
                "(one concrete repo-relative file to commit), and check (one verifiable criterion). "
                "Optionally specify model and a reason for overriding its role default. "
                "Together all steps must deliver the parent acceptance criteria."
            )
        log = self.logs / f"{task['id']}-triage-{int(time.time())}.json"
        run = {
            "id": 0,
            "task_id": task["id"],
            "lease_token": "pm",
            "project": task["project"],
        }
        if routing:
            run["route"] = self.pm_route("planner", task)
        rc, _, _ = self.execute_agent(
            self.pm_home,
            prompt,
            log,
            run,
            1800,
            self.pm_permissions(),
        )
        try:
            if rc != 0:
                raise QueueError(f"agent exited with {rc}")
            data = self.pm_decision(log)
        except (QueueError, json.JSONDecodeError) as error:
            self.store.request_input(task["id"], f"Triage failed: {error}")
            return {"ok": False, "log": str(log)}
        (self.runs / f"{task['id']}-triage.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2)
        )
        try:
            return self.apply_triage(task, data)
        except (QueueError, ValueError, TypeError) as error:
            current = self.store.get_task(task["id"])
            if current and current["status"] != "inbox":
                return current
            self.store.request_input(
                task["id"],
                f"Triage returned an invalid decision: {error}. Please clarify the task",
            )
            return {"ok": False, "error": str(error)}

    def apply_triage(
        self, task: dict[str, Any], data: dict[str, Any]
    ) -> dict[str, Any]:
        action = data.get("action")
        if action == "input":
            question = str(data.get("question") or "").strip()
            if not question:
                raise QueueError("input action requires a question")
            return self.store.request_input(task["id"], question)
        if action == "cancelled":
            return self.store.transition(
                task["id"], "cancelled", actor="pm", reason=str(data.get("reason", ""))
            )
        if action != "ready":
            raise QueueError(f"invalid triage action {action!r}")
        project = str(data.get("project") or task["project"])
        rules = self.config.get("projects", {}).get(project)
        if not rules or not rules.get("enabled"):
            raise QueueError(f"project {project} is not enabled")
        kind = str(data.get("kind") or task["kind"])
        policy = str(data.get("dispatch_policy") or "manual")
        if policy == "auto" and kind not in rules.get("auto_kinds", []):
            policy = "manual"
        fields = {
            "project": project,
            "kind": kind,
            "title": str(data.get("title") or task["title"]),
            "goal": str(data.get("goal") or ""),
            "acceptance": str(data.get("acceptance") or ""),
            "notes": task["notes"],
            "dispatch_policy": policy,
            "priority": int(data.get("priority") or 3),
            "workspace": rules["workspace"],
            "repos": self.valid_repos(data.get("repos", [])),
        }
        if data.get("not_before"):
            fields["not_before"] = str(data["not_before"])
        routing = self.config.get("routing")
        plan = workflow.validated_plan(data.get("steps"), routing) if routing else None
        return self.store.update_task(task["id"], triaged=True, plan=plan, **fields)

    def publish_task(
        self, task: dict[str, Any], run: dict[str, Any], action: str, reason: str
    ) -> dict[str, Any]:
        """Run an owner-requested effect only after evidence and model review."""
        project = self.config.get("projects", {}).get(task["project"], {})
        if action not in project.get("publish_actions", ()):
            return self.invalid_review(
                task, run["id"], f"Dispatcher action disabled: {action}"
            )
        if action not in self.requested_actions(task):
            return self.store.transition(
                task["id"],
                "blocked",
                actor="pm",
                reason=f"External action was not explicitly requested: {reason}",
                run_id=run["id"],
            )
        worktree = Path(run["worktree"] or "")
        branch = run["branch"] or ""
        if not worktree.is_dir() or not branch.startswith("agent/"):
            return self.invalid_review(task, run["id"], "invalid publication checkout")
        if action == "push":
            command = ["git", "-C", str(worktree), "push", "origin", branch]
        else:
            configured = (
                self.config.get("projects", {})
                .get(task["project"], {})
                .get("deploy_command")
            )
            if (
                not isinstance(configured, list)
                or not configured
                or not all(isinstance(arg, str) and arg for arg in configured)
                or not Path(configured[0]).is_absolute()
            ):
                return self.invalid_review(
                    task, run["id"], "deploy_command is not configured"
                )
            command = [
                arg.format(worktree=worktree, branch=branch) for arg in configured
            ]
        log = self.logs / f"{task['id']}-r{run['id']}-{action}-{int(time.time())}.log"
        with log.open("w") as output:
            result = subprocess.run(
                command,
                cwd=worktree,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=1800,
                check=False,
            )
        if result.returncode:
            return self.invalid_review(
                task, run["id"], f"{action} exited with {result.returncode}; see {log}"
            )
        return self.store.transition(
            task["id"],
            "done",
            actor="pm",
            reason=f"{action} completed after review: {reason}",
            run_id=run["id"],
            step_verdict="pass" if self.store.workflow(task["id"]) else "",
        )

    def invalid_review(
        self, task: dict[str, Any], run_id: int, reason: str
    ) -> dict[str, Any]:
        blocked = self.store.transition(
            task["id"], "blocked", actor="pm", reason=reason
        )
        self.store._notify(task["id"], "failed", f"{task['id']}: {reason}")
        self.store.db.commit()
        return {"ok": False, "task": blocked, "error": reason}

    def review_task(self, task: dict[str, Any]) -> dict[str, Any]:
        with (self.runs / f"{task['id']}-review.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "review", "busy": True}
            current = self.store.get_task(task["id"])
            if not current or current["status"] != "review":
                return current or {}
            return self._review_task(current)

    def _review_task(self, task: dict[str, Any]) -> dict[str, Any]:
        run = self.store.db.execute(
            "SELECT * FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task["id"],),
        ).fetchone()
        if not run:
            raise QueueError(f"no run to review for {task['id']}")
        report = Path(run["report_path"] or "")
        try:
            data = self.read_report(report)
        except (QueueError, OSError, UnicodeError) as error:
            return self.invalid_review(
                task, run["id"], f"unreadable worker evidence: {error}"
            )
        prompt = f"""Review queue task {task["id"]}. Return only a JSON decision.
Acceptance criteria: {task["acceptance"]}
Worker report: {json.dumps(data, ensure_ascii=False)}
Session: {run["session_id"]}. Report: {report}. Worktree: {run["worktree"]}.
Inspect the diff and evidence without editing files or running checks.
Use {{"action":"done","summary":"verified result"}} when the evidence meets the criteria.
Use {{"action":"retry","reason":"specific correction"}} or {{"action":"blocked","reason":"specific blocker"}} as appropriate.
Use {{"action":"approval","approval_action":"payment","reason":"owner decision needed"}} for payment.
For an explicitly owner-requested [push] or [deploy], return the corresponding approval action only after verifying the required checks and revision.
"""
        log = self.logs / f"{task['id']}-r{run['id']}-review-{int(time.time())}.json"
        fake_run = {
            "id": run["id"],
            "task_id": task["id"],
            "lease_token": "pm",
            "project": task["project"],
        }
        flow = self.store.workflow(task["id"])
        if flow:
            step = flow["steps"][flow["position"]]
            final = flow["position"] == len(flow["steps"]) - 1
            prompt += (
                f"\nReview this step: {json.dumps(step)}. "
                f"Check the committed artifact and evidence against the recorded revisions. "
                f"Require the entire parent acceptance criteria only on the final step. Final: {final}."
            )
            approvals = [
                a["reason"]
                for a in self.store.list_approvals("approved")
                if a["run_id"] == run["id"]
            ]
            prompt += f" Owner approvals for this run: {json.dumps(approvals)}"
            fake_run["route"] = self.pm_route("reviewer", task)

        def review():
            rc, _, _ = self.execute_agent(
                Path(run["worktree"]) if run["worktree"] else self.pm_home,
                prompt,
                log,
                fake_run,
                1800,
                self.pm_permissions(),
            )
            if rc != 0:
                raise QueueError(f"agent exited with {rc}")
            return self.pm_decision(log)

        try:
            if flow:
                verdict = workflow.review_graph(
                    lambda: workflow.evidence(
                        step, data, Path(run["worktree"]), task["repos"]
                    ),
                    review,
                )
            else:
                verdict = review()
        except (QueueError, OSError, json.JSONDecodeError) as error:
            return self.invalid_review(task, run["id"], f"invalid PM review: {error}")
        (self.runs / f"{task['id']}-r{run['id']}-review.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2)
        )
        action = verdict.get("action")
        reason = (
            str(verdict.get("reason") or verdict.get("summary") or "").strip()
            or "owner review required"
        )
        if action == "approval" and (
            verdict.get("approval_action") not in APPROVAL_ACTIONS
            or verdict.get("approval_action") == "start"
        ):
            return self.invalid_review(
                task,
                run["id"],
                f"invalid approval action {verdict.get('approval_action')!r}",
            )
        if (
            action == "approval"
            and not self.queue.get("interactive_approvals", False)
            and verdict.get("approval_action") != "payment"
            and verdict.get("approval_action") not in PUBLISH_ACTIONS
        ):
            action = "blocked"
            reason = f"Owner action required; no interactive approval: {reason}"
        if action == "approval" and verdict.get("approval_action") in PUBLISH_ACTIONS:
            requested_action = str(verdict["approval_action"])
            if requested_action in self.requested_actions(task):
                return self.publish_task(task, run, requested_action, reason)
            action = "blocked"
            reason = f"External action was not explicitly requested: {reason}"
        if action == "done":
            result = self.store.transition(
                task["id"],
                "done",
                actor="pm",
                reason=reason,
                run_id=run["id"],
                step_verdict="pass" if flow else "",
            )
            return result
        if action == "retry":
            if task["attempts"] >= task["max_attempts"]:
                return self.store.transition(
                    task["id"],
                    "blocked",
                    actor="pm",
                    reason=f"attempts exhausted: {reason}",
                    run_id=run["id"],
                    step_verdict="retry" if flow else "",
                )
            if flow:
                return self.store.transition(
                    task["id"],
                    "ready",
                    actor="pm",
                    reason=reason,
                    run_id=run["id"],
                    step_verdict="retry",
                )
            result = self.store.transition(
                task["id"], "ready", actor="pm", reason=reason, run_id=run["id"]
            )
            notes = f"{task['notes']}\nPM retry: {reason}".strip()
            self.store.update_task(task["id"], notes=notes)
            return result
        if action == "approval":
            approval_action = str(verdict.get("approval_action") or "test")
            if approval_action not in APPROVAL_ACTIONS or approval_action == "start":
                return self.invalid_review(
                    task, run["id"], f"invalid approval action {approval_action!r}"
                )
            return self.store.request_approval(
                task["id"],
                approval_action,
                reason,
                run_id=run["id"],
                payload={
                    "report": str(report),
                    "worktree": run["worktree"],
                    "branch": run["branch"],
                },
            )
        if action == "blocked":
            return self.store.transition(
                task["id"], "blocked", actor="pm", reason=reason, run_id=run["id"]
            )
        return self.invalid_review(task, run["id"], f"invalid review action {action!r}")

    valid_repos = staticmethod(valid_repos)

    @staticmethod
    def pm_decision(log: Path) -> dict[str, Any]:
        chunks = []
        with log.open(errors="replace") as source:
            for line in source:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                item = event.get("item", {})
                if (
                    event.get("type") == "item.completed"
                    and item.get("type") == "agent_message"
                ):
                    chunks.append(str(item.get("text", "")))
                if (
                    event.get("type") == "text"
                    and event.get("part", {}).get("type") == "text"
                ):
                    chunks.append(str(event["part"].get("text", "")))
        text = "".join(chunks)
        decoder = json.JSONDecoder()
        decisions = []
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                data, _ = decoder.raw_decode(text[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and "action" in data:
                decisions.append(data)
        if not decisions:
            raise QueueError("PM returned no JSON decision")
        return decisions[-1]
