"""Sequential task plans. SQLite owns all durable state between graph invocations."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .build_host import verify_changes
from .store import QueueError


def validated_plan(raw, routing):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        raise QueueError("triage requires 1–32 ordered steps")
    steps = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise QueueError("step must be an object")
        role = entry.get("role")
        if role not in routing["workers"]:
            raise QueueError(f"unknown worker role {role!r}")
        default = routing["workers"][role]["model"]
        model = entry.get("model", default)
        reason = entry.get("reason", "")
        if model not in routing["models"] or (
            model != default and (not isinstance(reason, str) or not reason.strip())
        ):
            raise QueueError("model override requires a configured model and reason")
        step = {
            "role": role,
            "model": model,
            "reason": reason,
            "agent": routing["workers"][role]["agent"],
            "model_id": routing["models"][model],
        }
        for key in ("goal", "artifact", "check"):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise QueueError(f"missing step {key}")
            step[key] = value.strip()
        path = Path(step["artifact"])
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise QueueError("artifact must be a relative file path")
        steps.append(step)
    return steps


def git(root, *args, env=None):
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        env=env,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise QueueError(
            f"git {args[0]} failed in {root}: {result.stderr.strip()[-1000:]}"
        )
    return result.stdout.rstrip("\n")


def capture_repositories(root, workspace=None):
    manifest = root / ".opencode-worktree.json"
    if manifest.is_symlink():
        raise QueueError("invalid worktree manifest")
    records = (
        [{"worktree_path": root, "main_path": workspace or root}]
        if not manifest.exists()
        else json.loads(manifest.read_text())["repositories"]
    )
    pins = {}
    for record in records:
        repo = Path(record["worktree_path"])
        if not repo.is_relative_to(root) or repo != repo.resolve():
            raise QueueError("invalid managed repository path")
        key = str(repo.relative_to(root))
        if key in pins or Path(git(repo, "rev-parse", "--show-toplevel")) != repo:
            raise QueueError("invalid managed repository identity")
        metadata = Path(git(repo, "rev-parse", "--absolute-git-dir")).resolve()
        pins[key] = {
            "path": repo,
            "git_dir": str(metadata),
            "name": Path(record.get("main_path", repo)).resolve().name,
        }
    if not pins:
        raise QueueError("empty managed workspace")
    return pins


def repository_results(pins):
    results = {}
    for key, pin in pins.items():
        repo = pin["path"]
        if (
            repo != repo.resolve()
            or git(repo, "rev-parse", "--show-toplevel") != str(repo)
            or str(Path(git(repo, "rev-parse", "--absolute-git-dir")).resolve())
            != pin["git_dir"]
        ):
            raise QueueError("managed repository identity changed")
        results[key] = {
            "name": pin["name"],
            "git_dir": pin["git_dir"],
            "head": git(repo, "rev-parse", "HEAD"),
        }
    return results


def revisions(root):
    return {
        key: info["head"]
        for key, info in repository_results(capture_repositories(root)).items()
    }


def matches_allowed_repo(key, repo_name, allowed):
    return any(name != "." and name in allowed for name in (key, repo_name))


def artifact_candidates(path, repos, allowed=()):
    """Prefer a workspace-qualified path. Otherwise interpret it within each assigned repo."""
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return []
    explicit = [repo for repo in repos if repo != "." and path.is_relative_to(repo)]
    names = [max(explicit, key=len)] if explicit else repos
    return [
        (repo, path.relative_to(repo) if explicit else path)
        for repo in names
        if not allowed or matches_allowed_repo(repo, repos[repo]["name"], allowed)
    ]


def evidence(step, report, root, allowed=()):
    if report.get("status") != "done":
        return "Step needs a completed worker report"
    checks = report.get("checks")
    proof = checks.get(step["check"]) if isinstance(checks, dict) else None
    if (
        not isinstance(proof, dict)
        or proof.get("passed") is not True
        or not isinstance(proof.get("output"), str)
        or not proof["output"].strip()
    ):
        return f"Missing passing check and output for {step['check']}"
    heads = report.get("revisions")
    recorded = report.get("repositories")
    if recorded is None:
        pins = capture_repositories(root)
    else:
        if not isinstance(recorded, dict):
            raise QueueError("invalid recorded repositories")
        pins = {}
        for key, info in recorded.items():
            path = Path(key)
            if (
                path.is_absolute()
                or ".." in path.parts
                or str(path) != key
                or not isinstance(info, dict)
                or not all(
                    isinstance(info.get(field), str)
                    for field in ("git_dir", "name", "head")
                )
            ):
                raise QueueError("invalid recorded repository")
            pins[key] = {**info, "path": root / path}
    repos = repository_results(pins)
    if (
        not heads
        or heads != {key: info["head"] for key, info in repos.items()}
        or recorded is not None
        and recorded != repos
    ):
        return "Worktree revisions differ from the recorded worker result"
    path = Path(step["artifact"])
    matches = []
    for repo, relative in artifact_candidates(path, repos, allowed):
        try:
            entry = git(
                root / repo,
                "--literal-pathspecs",
                "ls-tree",
                "-z",
                "--full-tree",
                heads[repo],
                "--",
                str(relative),
            )
            header, _, filename = entry.partition("\t")
            if filename == f"{relative}\0" and header.split()[:2] in (
                ["100644", "blob"],
                ["100755", "blob"],
            ):
                matches.append(repo)
        except QueueError:
            continue
    if len(matches) == 1:
        return ""
    if matches:
        return f"Ambiguous committed artifact {path} in {', '.join(matches)}"
    return f"Missing committed artifact {path}"


def review_graph(check, review):
    error = check()
    if error:
        return {"action": "retry", "reason": error}
    verdict = review()
    if not isinstance(verdict, dict) or verdict.get("action") not in {
        "done",
        "retry",
        "approval",
        "blocked",
    }:
        raise QueueError("review graph returned an invalid verdict")
    return verdict


def pin_checkouts(root, branch, allowed, repositories=None):
    """Capture repository identities before any worker-controlled content is read."""
    pins = {}
    for name, info in repository_results(
        repositories or capture_repositories(root)
    ).items():
        if allowed and not matches_allowed_repo(name, info["name"], allowed):
            continue
        repo = root / name
        if git(repo, "branch", "--show-current") != branch:
            raise QueueError("unexpected worker branch")
        metadata = git(repo, "rev-parse", "--absolute-git-dir")
        pins[name] = (repo, metadata, branch, info["head"])
    if not pins:
        raise QueueError("none of the requested repositories exists in the worktree")
    return pins


def commit_files(pins, files, task_id, build_checks=()):
    """Validate the entire handoff before staging anything on the worker branches."""
    groups = {}
    for raw in files:
        if not isinstance(raw, str):
            raise QueueError("expected a relative file path")
        path = Path(raw)
        if (
            not path.parts
            or path.is_absolute()
            or str(path) != raw
            or any(
                part.startswith((".git", ".env", ".pmq", ".opencode", ".claude"))
                or part in {"..", "secrets", "credentials", ".ssh"}
                or part.endswith((".pem", ".key"))
                for part in path.parts
            )
        ):
            raise QueueError("invalid dispatcher commit path")
        names = [n for n in pins if path.is_relative_to(n)]
        if not names:
            raise QueueError("file is outside the assigned repositories")
        name = max(names, key=len)
        repo = pins[name][0]
        relative = path.relative_to(name)
        target = repo / relative
        if (
            target.resolve() != target
            or not relative.parts
            or target.exists()
            and not target.is_file()
        ):
            raise QueueError("expected a regular file or tracked deletion")
        groups.setdefault(name, set()).add(str(relative))

    pending = []
    for name, (repo, metadata, branch, head) in pins.items():
        if (
            repo.resolve() != repo
            or git(repo, "rev-parse", "--absolute-git-dir") != metadata
            or git(repo, "branch", "--show-current") != branch
            or git(repo, "rev-parse", "HEAD") != head
        ):
            raise QueueError("worker checkout changed before handoff")
        declared = groups.get(name, set())
        # Disabling rename detection gives separate literal paths for a delete and add.
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--untracked-files=all",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        dirty = {entry[3:].decode() for entry in result.stdout.split(b"\0") if entry}
        for entry in result.stdout.split(b"\0"):
            if entry[3:] in {
                b".pmq-report.json",
                b".opencode-worktree.json",
            } and not entry.startswith(b"?? "):
                raise QueueError(
                    "queue metadata must never be staged or modified in the index"
                )
        dirty -= {".pmq-report.json", ".opencode-worktree.json"}
        if dirty - declared:
            raise QueueError("worktree contains changes outside the declared files")
        if dirty:
            pending.append((repo, branch, head, sorted(dirty)))
    logs = []
    for repo, _, _, _ in pending:
        if build_checks:
            logs.append(verify_changes(repo, build_checks))
    for repo, branch, head, paths in pending:
        if (
            git(repo, "rev-parse", "HEAD") != head
            or git(repo, "branch", "--show-current") != branch
        ):
            raise QueueError("verification changed the checkout revision")
        staged = git(repo, "diff", "--cached", "--name-only", "-z").split("\0")
        if set(filter(None, staged)) - set(paths):
            raise QueueError(
                "index contains paths outside the declared files after verification"
            )
        git(repo, "--literal-pathspecs", "add", "--", *paths)
        hook_args = []
        if (repo / ".githooks/pre-commit").is_file():
            configured = subprocess.run(
                ["git", "-C", str(repo), "config", "--get", "core.hooksPath"],
                capture_output=True,
                check=False,
                timeout=10,
            )
            if configured.returncode == 1:
                hook_args = ["-c", "core.hooksPath=.githooks"]
            elif configured.returncode:
                raise QueueError("cannot determine the project hook configuration")
        cache = Path.home() / ".cache/wtq/build"
        cache.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=cache, prefix="commit-") as temp:
            git(
                repo,
                *hook_args,
                "commit",
                "-m",
                f"chore(wtq): record worker changes for {task_id}",
                env={**os.environ, "TMPDIR": temp},
            )
    return logs
