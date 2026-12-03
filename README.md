# Git Worktree Agent Queue

[![CI](https://github.com/sh00r3k/git-worktree-agent-queue/actions/workflows/ci.yml/badge.svg)](https://github.com/sh00r3k/git-worktree-agent-queue/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue)](https://github.com/sh00r3k/git-worktree-agent-queue/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/sh00r3k/git-worktree-agent-queue/blob/main/LICENSE)

Run software tasks through a local SQLite queue and give every agent run its own Git worktree. A dispatcher handles claims, leases, retries, reports, and review. The CLI, MCP server, HTTP API, and dashboard share one database.

```text
 CLI / MCP stdio / HTTP API
            |
            v
 SQLite WAL state machine
            |
            v
 Eligibility and policy gates
            |
            v
 Isolated Git worktree and branch per run
            |
            v
 Headless Codex or OpenCode session
            |
            v
 Worker report -> verification -> review / approval boundary
                                       |
                                       v
                       Done, retry, or owner action
                       Worker policy forbids push and deploy
```

## Requirements and installation

Use Python 3.12 or newer on a POSIX system with Git. The Python package has zero runtime dependencies. Dispatch requires an installed, authenticated Codex or OpenCode executable and a Git identity for creating commits. The optional Bubblewrap integration requires Linux and `bwrap`.

```sh
python3 -m pip install .
wtq --help
```

The installation also provides `pmq` as an alias. From a source checkout, use `python3 -m pmq.cli` or `./bin/pmq`.

## CLI quickstart

The default database is `~/.local/state/wtq/queue.db`. Configuration loads from `$XDG_CONFIG_HOME/wtq/queue.toml` or `~/.config/wtq/queue.toml`. Export `PM_QUEUE_DB` and `PM_QUEUE_CONFIG` to share overrides across entry points, or pass `--db` and `--config` before a CLI subcommand.

Create the config directory and save the following as `queue.toml` there. Set `workspace` to the root of an existing Git checkout with at least one commit.

```toml
[projects.example]
enabled = true
workspace = "~/src/example"
auto_kinds = ["code"]
```

This uses OpenCode's configured default model. Add a task with concrete acceptance criteria, inspect its eligibility, and dispatch one run.

```sh
wtq add example "Document the configuration flags" \
  --goal "Add a configuration section to README.md" \
  --acceptance "Describe each configurable flag and run the repository checks" \
  --policy manual --ready
wtq status --text
wtq tick --project example --manual --no-pm
wtq show Q1
wtq review Q1 done --reason "Checked the diff and test output"
```

Use the task ID printed by `add` on a populated database. Each run gets a branch such as `agent/q1-r1`. By default, checkouts are stored under the `worktrees` subdirectory of `paths.runs`. They inherit the committed starting revision, stay available after the run, and can be removed with `git worktree remove` after review. Keep worktree storage outside the source checkout. If running multiple independent databases, configure separate `paths.runs`, `paths.logs`, and `paths.worktrees` for each.

### Dispatch policies and recovery

| Policy | When it can run |
| --- | --- |
| `auto` | When the task is ready and its project, kind, and capacity checks pass |
| `scheduled` | When it is ready and its ISO 8601 `--not-before` timestamp has passed |
| `ask` | After a start approval with the default interactive settings |
| `manual` | When the operator calls `tick --manual` |

A task enters `inbox` unless created with `--ready`. Use `triage --ready` to supply its goal and acceptance criteria. Use `approvals`, `approve`, and `reject` to handle approval records. A successful run enters `review`. Failed runs can retry within their attempt limit. The next tick can recover expired leases and detect a dead local dispatcher on Linux. `pause` prevents new dispatches while active workers finish. `retro` summarizes recent outcomes.

A tick is a single invocation. For periodic dispatch, configure a local scheduler to invoke `wtq tick` under the operator account. Optional `sessions-tick` supervises explicitly named user services under `[sessions].supervised_services`.

### Codex and optional automation

Set a model route to run Codex directly. Replace `YOUR_CODEX_MODEL` with a model available to your installation. A route with an OpenCode model supported by the dispatcher can also be configured. Leaving routing unset uses OpenCode's default.

```toml
[routing.models]
default = "codex/YOUR_CODEX_MODEL"

[routing.workers.implementer]
model = "default"
agent = "build"
```

Review and inbox triage are manual by default. To use agent-assisted triage or review, enable `auto_triage` or `auto_review` under `[queue]`. When using explicit routing, configure `[routing.planner]` and `[routing.reviewer]` with a model alias and an agent. Automatic triage with routing can produce a sequence of steps. Define a worker route for each role used by the plan. Steps pin their artifact and check, and a reviewed revision supplies the base for dependent work.

The dispatcher can commit declared files after a Codex run. Set a project's `build_checks` to a list of argument vectors, such as `[["python3", "-m", "unittest"]]`, to run operator-configured checks before a dispatcher commit. Git hooks are honored. A worker's structured report and observed revisions are retained for review alongside the run log.

OpenCode runs with an explicit permission policy. Codex uses its workspace-write sandbox for workers and read-only mode for review. On hosts that require external Bubblewrap isolation, opt in per project with `runtime.codex_external_sandbox_projects` and `runtime.codex_full_access_when_no_new_privs = true`. Use trusted repositories and runtimes. A Git worktree isolates checkout state. Process and credential isolation depend on the selected runtime and host.

The worker is instructed to leave push and deploy to the dispatcher. Publication is disabled by default. An operator can enable actions per project through `publish_actions`. Dispatcher publication then requires the original task notes to contain the corresponding `[push]` or `[deploy]` marker and automated review to request that same action. Deploy also requires an explicit absolute executable and arguments in `deploy_command`. Recording a general approval does not run an external command.

## MCP quickstart

Configure an MCP client to start the stdio server with the Python interpreter where the package is installed. Pass the same database and config paths used by the CLI.

```json
{
  "mcpServers": {
    "worktree-queue": {
      "command": "python3",
      "args": ["-m", "pmq.mcp_server"],
      "env": {
        "PM_QUEUE_DB": "/path/to/queue.db",
        "PM_QUEUE_CONFIG": "/path/to/queue.toml"
      }
    }
  }
}
```

Use `pm_add` to create an inbox task, `pm_triage` to supply its definition of done, `pm_status` or `pm_show` to inspect it, and `pm_tick` to dispatch one iteration. The server speaks newline-delimited JSON-RPC on stdio. Run it in a trusted client because it exposes queue mutations and dispatch.

## HTTP API and dashboard

Generate a local credential and start the service. Keep that value out of shell history and repository files.

```sh
export PM_QUEUE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
wtq serve --host 127.0.0.1 --port 8766
```

From another terminal that has the same value in `PM_QUEUE_TOKEN`:

```sh
curl -fsS http://127.0.0.1:8766/health
curl -fsS -H "Authorization: Bearer $PM_QUEUE_TOKEN" \
  http://127.0.0.1:8766/v1/tasks
curl -fsS -H "Authorization: Bearer $PM_QUEUE_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"project":"example","title":"Review the documentation","dispatch_policy":"manual"}' \
  http://127.0.0.1:8766/v1/tasks
```

Open `http://127.0.0.1:8766/dashboard` and authenticate as `pm` using the same credential as the password. The dashboard shows queue health, run history, decisions, and model usage. The inbox supports owner replies and approvals. Server-sent events refresh the selected view as queue data changes. Keep the listener on loopback for local use. Remote access needs a trusted TLS termination and access controls.

## Verification

```sh
python3 -m pip install ruff
ruff check .
python3 -m unittest discover -s tests -v
```

The suite uses temporary Git repositories and SQLite databases, fake agent executables, and loopback HTTP servers. Linux sandbox integration tests use Bubblewrap. No live model credentials are required.

## License

[MIT](LICENSE)
