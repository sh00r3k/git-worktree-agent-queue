# Git Worktree Agent Queue

<!-- mcp-name: io.github.sh00r3k/git-worktree-agent-queue -->

[![CI](https://github.com/sh00r3k/git-worktree-agent-queue/actions/workflows/ci.yml/badge.svg)](https://github.com/sh00r3k/git-worktree-agent-queue/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Release](https://img.shields.io/github/v/release/sh00r3k/git-worktree-agent-queue)](https://github.com/sh00r3k/git-worktree-agent-queue/releases/latest)

Run software tasks through a local SQLite queue and give every agent run its own Git worktree. A dispatcher handles claims, leases, retries, reports, and review. The CLI, MCP server, HTTP API, and dashboard share one database.

## Architecture

```mermaid
flowchart LR
    CLI["CLI / MCP / HTTP"] --> DB["SQLite WAL"]
    DB --> Claim["Lease and policy check"]
    Claim --> Checkout["Per-run Git worktree"]
    Checkout --> Report["Worker report"]
    Report --> Review["Verification and review"]
    Review --> DB
```

## Requirements and installation

Use Python 3.12 or newer on a POSIX system with Git. The Python package has zero runtime dependencies. Dispatch requires an installed, authenticated Codex or OpenCode executable and a Git identity for creating commits. The optional Bubblewrap integration requires Linux and `bwrap`.

```sh
# Start the bundled MCP stdio server in an ephemeral uv environment
uvx git-worktree-agent-queue

# Run the queue CLI without cloning
uvx --from git-worktree-agent-queue wtq --help

# Or install persistent console scripts (`wtq`, `pmq`, `wtq-mcp`, `git-worktree-agent-queue`)
pipx install git-worktree-agent-queue
```

From a source checkout, use `python3 -m pmq.cli` or `./bin/pmq`. Packaging metadata lives in [`pyproject.toml`](./pyproject.toml), and the [Official MCP Registry](https://registry.modelcontextprotocol.io) manifest lives in [`server.json`](./server.json) (`io.github.sh00r3k/git-worktree-agent-queue`).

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

## MCP quickstart & Official MCP Registry

Published as `io.github.sh00r3k/git-worktree-agent-queue` ([`server.json`](./server.json)). Configure an MCP client to launch the stdio server directly with `uvx` (or `python3 -m pmq.mcp_server` from a checkout) and pass the same database and config paths used by the CLI:

```json
{
  "mcpServers": {
    "worktree-queue": {
      "command": "uvx",
      "args": ["git-worktree-agent-queue"],
      "env": {
        "PM_QUEUE_DB": "/path/to/queue.db",
        "PM_QUEUE_CONFIG": "/path/to/queue.toml"
      }
    }
  }
}
```

Use `pm_add` to create an inbox task, `pm_triage` to supply its definition of done, `pm_status` or `pm_show` to inspect it, and `pm_tick` to dispatch one iteration. The server speaks newline-delimited JSON-RPC on stdio. Run it in a trusted client because it exposes queue mutations and dispatch.

## Operational Failure Modes & Dogfooding

This dispatcher coordinates the author's own daily multi-repo autonomous queue (`160+` tasks and `430+` (`375+`) dispatched worker runs across systemd timers, MCP sessions, CLI ticks, and loopback HTTP clients). Every failure mode below occurred in live unattended operation and drove a specific guard in `pmq/store.py`, `pmq/runner.py`, and `pmq/dashboard.py`:

| Failure mode | What broke in live operation | Guard implemented in `pmq` |
| :--- | :--- | :--- |
| **SQLite WAL contention & startup races** | Concurrent first opens from the systemd timer, MCP server, and HTTP dashboard returned immediate `SQLITE_BUSY` during `PRAGMA journal_mode = WAL` upgrade even with `busy_timeout` set, and concurrent startups raced on `ALTER TABLE` schema migrations. | `QueueStore` sets `PRAGMA busy_timeout = 30000`, retries `SQLITE_BUSY` on the WAL lock upgrade in a bounded 30s loop, wraps claims and lease renewals in `BEGIN IMMEDIATE` write transactions, and re-checks column presence inside the write lock before running migrations. |
| **Git worktree lock & dead-dispatcher recovery** | Killed workers and host reboots left `running` rows in SQLite and partial checkouts on disk; naive PID checks risked reclaiming a live worker if the kernel recycled the PID. | Lease tokens bind `pm-runner:<nodename>:<boot_id>:<pid>:<start_ticks>` from `/proc/sys/kernel/random/boot_id` and `/proc/<pid>/stat` start ticks, so PID reuse or reboots never alias a live runner. Each attempt allocates a fresh `worktrees/q<id>-r<run>` directory and `agent/q<id>-r<run>` branch outside the main checkout, keeping interrupted worktrees inspectable without blocking the next retry. |
| **Bubblewrap `NoNewPrivileges` (`NoNewPrivs=1`) isolation** | Under hardened user units (`NoNewPrivileges=yes`) or `agent-tmp-guard`, Codex's internal Linux sandbox failed immediately because nested privilege transitions were blocked, breaking read-only PM review runs as well as workers. | `Runner.execute_agent` inspects `NoNewPrivs`, requires explicit per-project opt-in (`codex_external_sandbox_projects` + `codex_full_access_when_no_new_privs = true`), and wraps both workers and reviewers externally via `wrap_codex_bwrap` (`--die-with-parent --unshare-pid --unshare-ipc --ro-bind / / --tmpfs /run --tmpfs /tmp --tmpfs $HOME`), mounting `--git-common-dir` read-only (`GIT_OPTIONAL_LOCKS=0` for reviewers) and preserving `/run` DNS resolvers. |
| **Secret masking across filesystem, env, and UI** | Linked checkouts and inherited shells risked exposing `.env` files, SSH agents, cloud tokens, or pasted credentials in logs and reports. | `wrap_codex_bwrap` walks the worktree and `--git-common-dir` and mounts `--ro-bind /dev/null` over `.env*` (excluding `.example`/`.sample`/`.template`/`.dist`), `*.pem`, and `*.key` files while passing CLI auth via an anonymous FD over an empty `0700` `$HOME` tmpfs. `execute_agent` starts from a strict `WORKER_BASE_ENV` allowlist, strips `SSH_AUTH_SOCK`, `GH_TOKEN`, `GITHUB_TOKEN`, `CLOUDFLARE_API_TOKEN`, `PM_QUEUE_TOKEN`, and `OPENAI_API_KEY` with `GIT_SSH_COMMAND=/bin/false`, and `dashboard.py` redacts token patterns before rendering. |

## What This Tool Does NOT Do

- **It does not run a background daemon or cron scheduler by itself.** `wtq tick` executes a single bounded step; periodic execution is wired externally through `systemd`, `cron`, or an operator script.
- **It does not coordinate distributed multi-host worker pools.** Lease serialization relies on a single local SQLite WAL file on POSIX storage, not networked consensus or shared NFS mounts.
- **It does not replace OS/VM sandboxing by itself.** A Git worktree isolates checkout state only; filesystem and namespace isolation depend on the configured agent runtime and Linux Bubblewrap (`bwrap`) support.
- **It does not push, deploy, or auto-merge to `main` by default.** Workers run with `GIT_SSH_COMMAND=/bin/false`; external publication stays disabled unless `publish_actions` is enabled for the project, the original owner task notes contain `[push]` or `[deploy]`, and review approves that exact action.
- **It does not host models, store provider billing keys, or grade benchmark quality.** It dispatches installed local CLIs (`codex`, `opencode`) and enforces operator-configured `build_checks`.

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

## Design Decisions & Trade-offs

A SQLite transaction can serialize claims across the CLI, MCP and HTTP entry points on one host. Long-running agent processes hold a lease outside that transaction, so recovery has to reconcile stale claims. Worktrees share Git objects and make review cheap. Process isolation and publication authority require their own controls.

## Reproducible verification

Run from the repository root. [Source revision `6d81286`](https://github.com/sh00r3k/git-worktree-agent-queue/tree/6d8128617dedd63a5aaba9965b8f2739af70e2f8) · [CI recipe](.github/workflows/ci.yml) · [Passing run](https://github.com/sh00r3k/git-worktree-agent-queue/actions/runs/47221712934)

| Check | Command | Expected result |
| --- | --- | --- |
| Queue and dispatcher regression suite (Python 3.12+, Git) | `python3 -m unittest discover -s tests -v` | 94 discovered tests; inspect skips for host-specific sandbox coverage |
| Static checks (Ruff) | `ruff check .` | Exit 0 |

## License

[MIT](LICENSE)
