from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

WORKER_BASE_ENV = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "TMPDIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "CURL_CA_BUNDLE",
    "BUN_INSTALL",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "GOPATH",
    "UV_CACHE_DIR",
    "PLAYWRIGHT_BROWSERS_PATH",
    "SYSTEMROOT",
)


CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "wtq"
DEFAULTS: dict[str, Any] = {
    "queue": {
        "max_running": 1,
        "per_project": 1,
        "lease_seconds": 7200,
        "worker_timeout": 18000,
        "heartbeat_seconds": 30,
        "min_free_gb": 6,
        "max_failures_in_row": 3,
        "auto_triage": False,
        "auto_review": False,
        "interactive_approvals": True,
    },
    "paths": {
        "runs": "~/.local/state/wtq/runs",
        "logs": "~/.cache/wtq/logs",
        "pm_home": str(CONFIG_DIR),
    },
    "runtime": {
        "codex": "codex",
        "opencode": "opencode",
        "worktree": "",
    },
}


def load_config(
    path: Path | str | None = None, *, required: bool = False
) -> dict[str, Any]:
    selected = Path(
        path or os.environ.get("PM_QUEUE_CONFIG", CONFIG_DIR / "queue.toml")
    ).expanduser()
    config = {section: dict(values) for section, values in DEFAULTS.items()}
    if required and not selected.is_file():
        raise ValueError(f"missing configuration file: {selected}")
    if required or selected.exists():
        with selected.open("rb") as handle:
            loaded = tomllib.load(handle)
        for section, values in loaded.items():
            if isinstance(values, dict) and section in config:
                config[section].update(values)
            else:
                config[section] = values
    config["config_path"] = str(selected)
    return config


def expanded(value: str) -> str:
    return str(Path(value).expanduser().resolve())
