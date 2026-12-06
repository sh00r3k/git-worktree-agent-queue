# Security policy for git-worktree-agent-queue

## Threat model

A task controls its prompt and a worker controls its worktree and report. A separate checkout keeps patches attributable to a run, but processes under the same account can reach other files allowed by the host. Use the configured runtime sandbox for untrusted work and keep the queue database and configuration under operator control.

The local HTTP API requires its token and MCP clients can request state changes. Limit access to both transports. Only the dispatcher should evaluate publication markers and review decisions. A statement in a worker report cannot grant publication authority.

## Reporting a vulnerability

Email [sh00r3k@gmail.com](mailto:sh00r3k@gmail.com) with the affected revision, the boundary crossed, the observed impact and a minimal example using synthetic data. Keep identifying records and credentials out of the report. Coordinate disclosure privately while the maintainer evaluates a fix.
