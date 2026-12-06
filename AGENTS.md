# Working on git-worktree-agent-queue

Keep claim, retry and recovery state in the SQLite store. Exercise competing claims when changing eligibility or leases. Preserve policy enforcement across the CLI (`wtq` / `pmq`), MCP (`git-worktree-agent-queue` / `pmq.mcp_server:run_stdio`) and HTTP entry points. Keep `server.json` and `pyproject.toml` versions aligned, treat report paths as untrusted worker input, and keep verification ahead of publication.

Use disposable Git repositories, SQLite files and fake agent executables for tests. Run `ruff check .` and `python3 -m unittest discover -s tests -v` on Python 3.12 or newer. Linux CI installs Bubblewrap for the sandbox cases. Check the skip reasons when testing on a host with restricted namespaces.
