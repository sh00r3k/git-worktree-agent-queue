from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pmq.runner import Runner
from pmq.store import QueueError, QueueStore


class FakeRunner(Runner):
    def __init__(self, *args, worktree: Path, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fake_worktree = worktree
        self.decision = None

    def create_worktree(self, task, name: str) -> str:
        return str(self.fake_worktree)

    def execute_agent(
        self, cwd, prompt, log, run, timeout, permissions, environment=None
    ):
        if self.decision is None:
            return super().execute_agent(
                cwd, prompt, log, run, timeout, permissions, environment
            )
        log.write_text(
            json.dumps(
                {
                    "type": "text",
                    "part": {"type": "text", "text": json.dumps(self.decision)},
                }
            )
        )
        return 0, False, "pm-session"


class RunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        subprocess.run(["git", "init", "-q", self.worktree], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                self.worktree,
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "base",
                "--allow-empty",
            ],
            check=True,
        )
        self.opencode = self.root / "opencode"
        self.store = QueueStore(":memory:")
        self.config = {
            "queue": {
                "max_running": 1,
                "per_project": 1,
                "lease_seconds": 60,
                "worker_timeout": 5,
                "heartbeat_seconds": 0.01,
                "min_free_gb": 0,
                "max_failures_in_row": 2,
                "auto_triage": True,
                "auto_review": True,
                "interactive_approvals": False,
            },
            "paths": {
                "runs": str(self.root / "runs"),
                "logs": str(self.root / "logs"),
                "pm_home": str(self.root),
            },
            "runtime": {"opencode": str(self.opencode), "worktree": "unused"},
            "projects": {
                "sample": {
                    "workspace": str(self.root),
                    "enabled": True,
                    "auto_kinds": ["code", "research"],
                }
            },
        }

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def agent(self, body: str) -> None:
        self.opencode.write_text(f"#!/usr/bin/env python3\n{body}\n")
        self.opencode.chmod(0o755)

    def runner(self) -> FakeRunner:
        return FakeRunner(self.store, self.config, worktree=self.worktree)

    def task(self):
        return self.store.create_task(
            "sample",
            "test",
            goal="goal",
            acceptance="acceptance",
            status="ready",
            workspace=str(self.root),
        )

    def test_repository_names_rejected_at_each_input(self):
        task = self.task()
        for name in ("", ".", "..", "a/b", "a\\b", "two words", "tab\t", 2):
            with self.subTest(name=name):
                with self.assertRaises(QueueError):
                    self.store.create_task("pm", "test", repos=[name])
                with self.assertRaises(QueueError):
                    self.store.update_task(task["id"], repos=[name])
                with self.assertRaises(QueueError):
                    Runner.valid_repos([name])

    def test_direct_codex_execution_modes(self) -> None:
        self.config["runtime"]["codex"] = "codex"
        credentials = dict.fromkeys(
            (
                "GH_ENTERPRISE_TOKEN",
                "NPM_TOKEN",
                "AWS_SECRET_ACCESS_KEY",
                "SSH_AUTH_SOCK",
            ),
            "fixture",
        )
        cases = [
            ("pm", 0, None, "worker", "workspace-write"),
            ("pm", 0, True, "worker", "workspace-write"),
            ("pm", 1, None, "worker", None),
            ("pm", 1, False, "worker", None),
            ("pm", 1, "true", "worker", None),
            ("pm", 0, None, "pm", "read-only"),
            ("other-project", 1, False, "pm", "danger-full-access"),
            ("tools", 1, True, "worker", "workspace-write"),
            ("future-project", 1, True, "worker", "workspace-write"),
        ]
        for project in ("pm", "sample", "web-app", "backend"):
            cases.append((project, 1, True, "worker", "danger-full-access"))

        for project, flag, opt_in, lease, expected in cases:
            with self.subTest(project=project, flag=flag, opt_in=opt_in, lease=lease):
                runtime = self.config["runtime"]
                runtime.pop("codex_full_access_when_no_new_privs", None)
                runtime["codex_external_sandbox_projects"] = [
                    "pm",
                    "sample",
                    "web-app",
                    "backend",
                ]
                if opt_in is not None:
                    runtime["codex_full_access_when_no_new_privs"] = opt_in
                run = {
                    "id": 1,
                    "task_id": "Q1",
                    "lease_token": lease,
                    "project": project,
                    "route": {"model_id": "codex/test"},
                }
                log = self.root / "codex.jsonl"
                with (
                    mock.patch.dict("os.environ", credentials, HOME=str(self.root)),
                    mock.patch("pmq.runner.codex_uses_tmp_guard", return_value=False),
                    mock.patch("pmq.runner.no_new_privs", return_value=bool(flag)),
                    mock.patch("pmq.runner.Popen") as launch,
                ):
                    launch.return_value.wait.return_value = 0
                    if expected is None:
                        with self.assertRaisesRegex(
                            QueueError,
                            "NoNewPrivs=1.*codex_full_access_when_no_new_privs",
                        ):
                            self.runner().execute_agent(
                                self.worktree, "task", log, run, 5, {}
                            )
                        launch.assert_not_called()
                        continue
                    self.runner().execute_agent(self.worktree, "task", log, run, 5, {})
                self.assertTrue(
                    credentials.keys().isdisjoint(launch.call_args.kwargs["env"])
                )
                args = launch.call_args.args[0]
                self.assertEqual(args[args.index("--sandbox") + 1], expected)
                self.assertIn('approval_policy="never"', args)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
                event = json.loads(log.read_text())
                self.assertEqual(event["type"], "execution_mode")
                self.assertEqual(event["project"], project)
                self.assertEqual(event["execution_mode"], expected)
                if expected == "danger-full-access":
                    self.assertEqual(args[0], "/usr/bin/bwrap")
                    self.assertIn("NoNewPrivs=1", event["reason"])
                    if lease == "pm":
                        self.assertIn("read-only bwrap", event["reason"])
                        self.assertNotIn("--bind", args)
                    else:
                        self.assertIn("Do not push, deploy, or use SSH", args[-1])
                else:
                    self.assertEqual(args[0], "codex")

    def test_codex_isolation_and_missing_wrapper(self):
        self.config["queue"]["heartbeat_seconds"] = 5
        home = self.root / "home"
        for name in (
            ".ssh/key",
            ".config/pm/queue.env",
            ".git-credentials",
            "Projects/other/.env",
            ".codex/auth.json",
            ".codex/config.toml",
        ):
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        for name in (".env", "key.pem", "test.key", ".env.example"):
            (self.worktree / name).write_text("fixture")
        self.agent("""import os
from pathlib import Path
home = Path.home()
assert not any((home / name).exists() for name in (
    '.ssh/key', '.config/pm/queue.env', '.git-credentials', 'Projects/other/.env'))
for name in ('.env', 'key.pem', 'test.key'):
    try:
        assert Path(name).read_bytes() == b''
    except PermissionError:
        pass
assert Path('.env.example').read_text() == 'fixture'
assert os.environ['GIT_SSH_COMMAND'] == '/bin/false'
assert os.environ['GIT_TERMINAL_PROMPT'] == '0'
assert not set('SSH_AUTH_SOCK SSH_AGENT_PID GH_TOKEN GITHUB_TOKEN GITLAB_TOKEN '
               'CLOUDFLARE_API_TOKEN CF_API_TOKEN PM_QUEUE_TOKEN'.split()) & os.environ.keys()
assert not (home / '.codex/config.toml').exists()
assert (home / '.codex/auth.json').read_text() == 'fixture'
(home / '.codex/auth.json').write_text('private')
Path('result').touch()
""")
        # The fake executable belongs to the writable checkout.
        binary = self.worktree / "codex"
        self.opencode.rename(binary)
        self.config["runtime"].update(
            codex=str(binary),
            codex_full_access_when_no_new_privs=True,
            codex_external_sandbox_projects=["pm"],
        )
        run = {
            "id": 1,
            "task_id": "Q1",
            "lease_token": "worker",
            "project": "pm",
            "route": {"model_id": "codex/test"},
        }
        env = dict.fromkeys(
            (
                "SSH_AUTH_SOCK",
                "SSH_AGENT_PID",
                "GH_TOKEN",
                "GITHUB_TOKEN",
                "GITLAB_TOKEN",
                "CLOUDFLARE_API_TOKEN",
                "CF_API_TOKEN",
                "PM_QUEUE_TOKEN",
            ),
            "fixture",
        )
        log = self.root / "isolation.log"
        with (
            mock.patch.dict(
                "os.environ", HOME=str(home), CODEX_HOME=str(home / ".codex")
            ),
            mock.patch("pmq.runner.no_new_privs", return_value=True),
        ):
            runner = self.runner()
            runner.runtime["bwrap"] = "/missing/bwrap"
            with self.assertRaisesRegex(QueueError, "bwrap"):
                runner.execute_agent(self.worktree, "task", log, run, 5, {}, env)
            runner.runtime.pop("bwrap")
            rc, _, _ = runner.execute_agent(self.worktree, "task", log, run, 5, {}, env)
        self.assertEqual(rc, 0, log.read_text())
        self.assertTrue((self.worktree / "result").exists())
        self.assertEqual((home / ".codex/auth.json").read_text(), "fixture")

    def test_pm_bwrap_reads_linked_worktree_and_rejects_writes(self):
        linked = self.root / "review"
        subprocess.run(
            ["git", "-C", self.worktree, "worktree", "add", "-q", linked], check=True
        )
        (linked / "draft").write_text("pending review\n")
        subprocess.run(["git", "-C", linked, "add", "-N", "draft"], check=True)
        for name in (".env", "test.pem", "test.key"):
            (linked / name).write_text("fixture")
        (self.worktree / ".git/info/test.key").write_text("fixture")
        auth = self.root / ".codex/auth.json"
        auth.parent.mkdir()
        auth.write_text("fixture")
        (self.root / "private").touch()
        self.agent("""import errno, os, stat, subprocess, sys
from pathlib import Path
assert sys.argv[sys.argv.index('--sandbox') + 1] == 'danger-full-access'
assert subprocess.check_output(['git', 'show', '-s', '--format=%s', 'HEAD']).strip() == b'base'
assert b'+pending review' in subprocess.check_output(['git', 'diff', '--', 'draft'])
assert b'draft' in subprocess.check_output(['git', 'status', '--short'])
common = Path(subprocess.check_output(
    ['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], text=True).strip())
auth = Path(os.environ['CODEX_HOME']) / 'auth.json'
assert auth.read_text() == 'fixture'
assert not (Path.home() / 'private').exists()
for name in ('.env', 'test.pem', 'test.key', common / 'info/test.key'):
    masked = Path(name).stat()
    assert stat.S_ISCHR(masked.st_mode) and masked.st_rdev == Path('/dev/null').stat().st_rdev
for path in (Path('new-file'), Path('draft'), Path('.git'), common / 'config',
             Path(sys.argv[0]), auth):
    try:
        path.open('ab').close()
    except OSError as error:
        assert error.errno == errno.EROFS, (path, error)
    else:
        raise AssertionError(f'writable: {path}')
""")
        bins = self.root / ".local/bin"
        bins.mkdir(parents=True)
        vendor = bins / "codex.vendor"
        self.opencode.rename(vendor)
        guard = bins / "agent-tmp-guard"
        guard.write_text("#!/bin/sh\nexit 97\n")
        guard.chmod(0o755)
        (bins / "codex").symlink_to(guard)

        run = {
            "id": 1,
            "task_id": "Q1",
            "lease_token": "pm",
            "project": "other-project",
            "route": {"model_id": "codex/test"},
        }
        log = self.root / "review.log"
        for restricted, binary in ((True, vendor), (False, bins / "codex")):
            with (
                self.subTest(binary=binary),
                mock.patch.dict("os.environ", HOME=str(self.root)),
                mock.patch("pmq.runner.no_new_privs", return_value=restricted),
            ):
                self.config["runtime"]["codex"] = str(binary)
                rc, _, _ = self.runner().execute_agent(
                    linked, "review", log, run, 5, {}
                )
                self.assertEqual(rc, 0, log.read_text())
                self.assertFalse((linked / "new-file").exists())

    def test_guarded_codex_vendor_in_linked_worktree(self):
        self.config["queue"]["heartbeat_seconds"] = 5
        home = self.root / "home"
        home.mkdir()
        linked = self.root / "linked"
        subprocess.run(
            ["git", "-C", self.worktree, "worktree", "add", "-q", linked], check=True
        )
        guard = linked / "agent-tmp-guard"
        guard.write_text("#!/bin/sh\nexit 97\n")
        guard.chmod(0o755)
        (linked / "codex").symlink_to(guard)
        self.agent("""import errno, sys, tempfile
from pathlib import Path
assert Path(sys.argv[0]).name == "codex.vendor"
assert not Path(sys.argv[0]).with_name("private").exists()
assert sys.argv[sys.argv.index("--sandbox") + 1] == "danger-full-access"
assert "--ignore-user-config" in sys.argv and "--ephemeral" in sys.argv
assert [sys.argv[i+1] for i,x in enumerate(sys.argv) if x == "--disable"] == ["apps", "plugins"]
assert any(line.split()[4] == "/tmp" and " - tmpfs " in line for line in Path("/proc/self/mountinfo").read_text().splitlines())
with tempfile.NamedTemporaryFile(dir="/tmp") as f:
    f.write(b"private")
gitfile = Path(".git")
head = Path(gitfile.read_text().split(": ", 1)[1].strip()) / "HEAD"
for path in (gitfile, head):
    try:
        path.open("ab").close()
    except OSError as error:
        assert error.errno == errno.EROFS
    else:
        raise AssertionError(f"Writable metadata: {path}")
doc = Path("docs/example.md")
doc.parent.mkdir(parents=True)
doc.write_text("audit")
Path(".pmq-report.json").write_text("{}")
""")
        vendor = home / "relocated/codex.vendor"
        vendor.parent.mkdir()
        self.opencode.rename(vendor)
        vendor.with_name("private").touch()
        (linked / "codex.vendor").symlink_to(vendor)
        self.config["runtime"].update(
            codex=str(linked / "codex"),
            codex_full_access_when_no_new_privs=True,
            codex_external_sandbox_projects=["pm"],
        )
        run = {
            "id": 1,
            "task_id": "Q1",
            "lease_token": "worker",
            "project": "pm",
            "route": {"model_id": "codex/test"},
        }
        log = self.root / "guard.log"
        with (
            mock.patch.dict(
                "os.environ", HOME=str(home), CODEX_HOME=str(home / ".codex")
            ),
            mock.patch("pmq.runner.no_new_privs", return_value=False),
            mock.patch("pmq.runner.Popen", wraps=subprocess.Popen) as launch,
        ):
            rc, _, _ = self.runner().execute_agent(linked, "task", log, run, 5, {})
        self.assertEqual(rc, 0, log.read_text())
        self.assertEqual(launch.call_args.args[0][0], "/usr/bin/bwrap")
        self.assertIn("agent-tmp-guard", json.loads(log.read_text())["reason"])
        self.assertEqual((linked / "docs/example.md").read_text(), "audit")
        self.assertEqual((linked / ".pmq-report.json").read_text(), "{}")

    def test_worker_manifest_edits_do_not_change_report_membership(self):
        records = []
        for name in ("docs", "site"):
            repo = self.worktree / name
            subprocess.run(["git", "clone", "-q", self.worktree, repo], check=True)
            records.append(
                {"worktree_path": str(repo), "main_path": str(self.root / name)}
            )
        manifest = self.worktree / ".opencode-worktree.json"
        manifest.write_text(
            json.dumps({"repositories": records, "main_root": str(self.root)})
        )
        self.agent("""import json, os
from pathlib import Path
Path('.opencode-worktree.json').unlink()
Path(os.environ['PM_RUN_REPORT']).write_text(json.dumps({
    'status':'done', 'summary':'ok', 'revisions':{}, 'repositories':{'fake':{}}}))
""")
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "done", result)
        report = json.loads(
            Path(self.store.get_run(claimed["run"]["id"])["report_path"]).read_text()
        )
        self.assertEqual(set(report["revisions"]), {"docs", "site"})
        self.assertEqual(set(report["repositories"]), {"docs", "site"})

    def test_worker_and_pm_review_complete_the_cycle(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented','commits':[],'checks':{'unit':'green'}}))\n"
            "print(json.dumps({'sessionID':'session-1'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["task"]["status"], "review")
        run = self.store.get_run(claimed["run"]["id"])
        self.assertEqual(run["session_id"], "session-1")
        self.assertTrue((self.worktree / ".pmq-report.json").exists())
        self.assertTrue(Path(run["report_path"]).exists())
        self.assertNotEqual(Path(run["report_path"]).parent, self.worktree)
        reviewer = self.runner()
        reviewer.decision = {"action": "done", "summary": "verified"}
        reviewed = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertEqual(reviewed["status"], "done")

    def test_worker_stdin_is_detached_from_the_mcp_transport(self) -> None:
        self.agent(
            "import json, os\n"
            "open('stdin-target', 'w').write(os.readlink('/proc/self/fd/0'))\n"
            "print(json.dumps({'sessionID':'session-stdin'}))"
        )
        result = self.runner().execute_agent(
            self.worktree,
            "test",
            self.root / "stdin.log",
            {"id": 0, "task_id": "Q1", "lease_token": "pm"},
            5,
            {},
        )
        self.assertEqual(result[0], 0)
        self.assertEqual((self.worktree / "stdin-target").read_text(), "/dev/null")

    def test_missing_report_is_a_retryable_failure(self) -> None:
        self.agent("pass")
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["task"]["status"], "ready")
        self.assertIn("report", result["error"])

    def test_timeout_without_report_is_a_retryable_failure(self) -> None:
        self.config["queue"]["worker_timeout"] = 0
        self.agent("import time\ntime.sleep(10)")
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["task"]["status"], "ready")
        self.assertEqual(result["error"], "worker timeout without a final report")

    def test_timeout_preserves_a_completed_worker_report(self) -> None:
        self.config["queue"]["worker_timeout"] = 1
        self.agent(
            "import json, os, time\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented','commit_files':[]}))\n"
            "time.sleep(10)"
        )
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["task"]["status"], "review")
        self.assertEqual(result["error"], "implemented")
        run = self.store.get_run(claimed["run"]["id"])
        self.assertTrue(Path(run["report_path"]).exists())

    def test_timeout_recovers_the_final_report_from_the_log(self) -> None:
        self.config["queue"]["worker_timeout"] = 1
        self.agent(
            "import json, time\n"
            "print(json.dumps({'type':'text','part':{'type':'text','text':json.dumps("
            "{'status':'done','summary':'implemented'})}}), flush=True)\n"
            "time.sleep(10)"
        )
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(result["task"]["status"], "review")

    def test_losing_lease_kills_the_worker(self) -> None:
        self.agent(
            "import os, time\n"
            "with open('worker.pid.tmp', 'w') as handle: handle.write(str(os.getpid()))\n"
            "os.replace('worker.pid.tmp', 'worker.pid')\n"
            "time.sleep(30)"
        )
        run = {"id": 99, "task_id": "Q99", "lease_token": "lost"}

        def lose_lease(*args):
            deadline = time.monotonic() + 2
            while (
                not (self.worktree / "worker.pid").exists()
                and time.monotonic() < deadline
            ):
                time.sleep(0.001)
            raise QueueError("lost")

        with (
            mock.patch.object(self.store, "heartbeat", side_effect=lose_lease),
            self.assertRaises(QueueError),
        ):
            self.runner().execute_agent(
                self.worktree,
                "test",
                self.root / "lost.log",
                run,
                5,
                {},
            )
        pid = int((self.worktree / "worker.pid").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_symlink_report_is_rejected(self) -> None:
        secret = self.root / "host-only.json"
        secret.write_text('{"status":"done","summary":"host secret"}')
        self.agent(
            f"import os\nos.symlink({str(secret)!r}, os.environ['PM_RUN_REPORT'])"
        )
        self.task()
        claimed = self.store.claim("test")
        runner = self.runner()
        result = runner.run_claimed(claimed)
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("regular file", result["error"])
        self.assertFalse((runner.runs / f"Q1-r{claimed['run']['id']}.json").exists())

    def test_invalid_worker_approval_does_not_strand_task(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'waiting_user','approval_action':'start','summary':'bad approval'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["task"]["status"], "ready")
        self.assertEqual(self.store.list_approvals(), [])

    def test_blank_worker_approval_reason_is_a_failure(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'waiting_user','approval_action':'test','summary':' '}))"
        )
        self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["task"]["status"], "ready")
        self.assertEqual(self.store.list_approvals(), [])

    def test_blank_review_reason_gets_default(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        self.runner().run_claimed(claimed)
        reviewer = self.runner()
        reviewer.decision = {
            "action": "approval",
            "approval_action": "payment",
            "reason": " ",
        }
        result = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertEqual(
            self.store.get_task(claimed["task"]["id"])["status"], "waiting_user"
        )
        self.assertEqual(result["reason"], "owner review required")

    def test_requested_push_runs_in_dispatcher_after_review(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented'}))"
        )
        task = self.task()
        self.config["projects"]["sample"]["publish_actions"] = ["push"]
        self.store.update_task(task["id"], notes="owner requested [push]")
        claimed = self.store.claim("test")
        self.runner().run_claimed(claimed)
        reviewer = self.runner()
        reviewer.decision = {
            "action": "approval",
            "approval_action": "push",
            "reason": "green",
        }
        completed = subprocess.CompletedProcess(["git"], 0)
        with mock.patch("pmq.runner.subprocess.run", return_value=completed) as run:
            result = reviewer.review_task(self.store.get_task(task["id"]))
        self.assertEqual(result["status"], "done")
        self.assertEqual(run.call_args.args[0][:3], ["git", "-C", str(self.worktree)])
        self.assertEqual(run.call_args.args[0][3:5], ["push", "origin"])
        self.assertEqual(self.store.list_approvals(), [])

    def test_architecture_escalates_reviewer_to_codex(self) -> None:
        self.config["routing"] = {
            "models": {
                "kimi": "kimi-code-plan-global/kimi-for-coding",
                "kimi3": "kimi-code-plan-global/k3-256k",
                "astra": "codex/gpt-6.2-astra",
            },
            "reviewer": {"agent": "plan", "model": "kimi3"},
            "escalation_model": "astra",
        }
        task = self.task()
        self.store.update_task(task["id"], notes="[architecture] boundary change")
        task = self.store.get_task(task["id"])
        self.assertEqual(
            self.runner().pm_route("reviewer", task),
            {
                "agent": "plan",
                "model": "astra",
                "model_id": "codex/gpt-6.2-astra",
            },
        )

    def test_nonpayment_review_request_blocks_without_approval(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        self.runner().run_claimed(claimed)
        reviewer = self.runner()
        reviewer.decision = {
            "action": "approval",
            "approval_action": "test",
            "reason": "manual test",
        }
        result = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.store.list_approvals(), [])

    def test_failure_circuit_breaker_pauses_scheduler(self) -> None:
        runner = self.runner()
        runner.track_failures({"outcome": "failed"})
        self.assertEqual(self.store.get_meta("paused", "0"), "0")
        result = {"outcome": "failed"}
        runner.track_failures(result)
        self.assertEqual(self.store.get_meta("paused"), "1")
        self.assertTrue(result["paused"])

    def test_invalid_pm_review_blocks_instead_of_looping(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        self.runner().run_claimed(claimed)
        reviewer = self.runner()
        reviewer.decision = {"action": "approval", "approval_action": "deploy-prod-now"}
        result = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertFalse(result["ok"])
        self.assertEqual(result["task"]["status"], "blocked")
        self.assertEqual(reviewer.tick(run_pm=True, run_worker=False)["action"], "idle")
        self.store.reopen_review(claimed["task"]["id"])
        reviewer.decision = {"action": "done", "summary": "reviewed after recovery"}
        recovered = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertEqual(recovered["status"], "done")

    def test_start_review_approval_is_rejected_without_looping(self) -> None:
        self.agent(
            "import json, os\n"
            "open(os.environ['PM_RUN_REPORT'], 'w').write(json.dumps("
            "{'status':'done','summary':'implemented'}))"
        )
        self.task()
        claimed = self.store.claim("test")
        self.runner().run_claimed(claimed)
        reviewer = self.runner()
        reviewer.decision = {
            "action": "approval",
            "approval_action": "start",
            "reason": "bad",
        }
        result = reviewer.review_task(self.store.get_task(claimed["task"]["id"]))
        self.assertFalse(result["ok"])
        self.assertEqual(result["task"]["status"], "blocked")

    def test_triage_validation_failure_waits_for_input_not_retry(self) -> None:
        task = self.store.create_task("sample", "raw voice task")
        runner = self.runner()
        runner.decision = {"action": "input"}
        result = runner.triage_task(task)
        self.assertFalse(result["ok"])
        self.assertEqual(self.store.get_task(task["id"])["status"], "waiting_user")
        self.assertEqual(
            self.store.provide_input(task["id"], "clarified")["status"], "inbox"
        )

    def test_zero_interaction_starts_ask_tasks(self) -> None:
        task = self.task()
        self.store.update_task(task["id"], dispatch_policy="ask")
        self.agent("pass")
        result = self.runner().tick(run_pm=False)
        self.assertEqual(result["action"], "worker")
        self.assertEqual(self.store.get_task(task["id"])["dispatch_policy"], "auto")
        self.assertEqual(self.store.list_approvals(), [])

    def test_requested_push_deploy_are_scoped_to_owner_markers(self) -> None:
        task = self.task()
        runner = self.runner()
        permissions = runner.worker_permissions(self.worktree, task)
        self.assertEqual(
            permissions["external_directory"], {str(self.worktree / "*"): "allow"}
        )
        denied = permissions["bash"]
        self.assertEqual(denied["git push*"], "deny")
        self.assertEqual(denied["ssh *"], "deny")
        self.store.update_task(task["id"], notes="owner requested [ssh]")
        task = self.store.get_task(task["id"])
        ssh_denied = runner.worker_permissions(self.worktree, task)["bash"]
        self.assertEqual(ssh_denied["ssh *"], "deny")
        self.store.update_task(task["id"], notes="owner requested [push] and [deploy]")
        task = self.store.get_task(task["id"])
        allowed = runner.worker_permissions(self.worktree, task)["bash"]
        self.assertEqual(allowed["git push*"], "deny")
        self.assertEqual(allowed["ssh *"], "deny")
        self.store.update_task(
            task["id"], notes="PM retry: reviewer suggested [push], [deploy] and [ssh]"
        )
        task = self.store.get_task(task["id"])
        self.assertEqual(runner.requested_actions(task), set())
        self.store.update_task(
            task["id"], notes="owner requested [push]\nPM retry: [deploy] [ssh]"
        )
        task = self.store.get_task(task["id"])
        self.assertEqual(runner.requested_effects(task), {"push"})
        self.assertEqual(runner.requested_actions(task), {"push"})

    def test_quota_blocks_without_retry(self) -> None:
        self.agent(
            "import json\n"
            "print(json.dumps({'type':'error','error':{'type':'provider.quota','message':'usage limit'}}))\n"
            "raise SystemExit(1)"
        )
        task = self.task()
        claimed = self.store.claim("test")
        result = self.runner().run_claimed(claimed)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(self.store.get_task(task["id"])["status"], "blocked")
        self.assertEqual(self.store.get_task(task["id"])["attempts"], 1)

    def test_triage_validates_and_queues_task(self) -> None:
        task = self.store.create_task("sample", "raw voice task")
        runner = self.runner()
        runner.decision = {
            "action": "ready",
            "project": "sample",
            "kind": "research",
            "title": "clear task",
            "goal": "answer",
            "acceptance": "report exists",
            "dispatch_policy": "auto",
            "repos": [],
            "notes": "planner invented [push]",
        }
        result = runner.triage_task(task)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["title"], "clear task")
        self.assertEqual(runner.requested_actions(result), set())
        self.assertEqual(result["workspace"], str(self.root))


if __name__ == "__main__":
    unittest.main()
