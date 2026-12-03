"""Optional supervision for configured user services."""

import fcntl
import subprocess
import sys
from pathlib import Path


def supervise_services(config):
    for unit in config["sessions"].get("supervised_services", ()):
        command = ["systemctl", "--user"]
        try:
            state = subprocess.run(
                [
                    *command,
                    "show",
                    "-p",
                    "UnitFileState",
                    "-p",
                    "ActiveState",
                    "--",
                    unit,
                ],
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            )
            properties = dict(
                line.split("=", 1) for line in state.stdout.splitlines() if "=" in line
            )
            if (
                properties.get("UnitFileState") == "enabled"
                and properties.get("ActiveState") == "inactive"
            ):
                subprocess.run(
                    [*command, "start", "--no-block", "--", unit],
                    check=True,
                    timeout=10,
                )
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"PM could not supervise {unit}: {exc}", file=sys.stderr)


def tick(store, config):
    if store.get_meta("paused", "0") == "1" or not config.get("sessions", {}).get(
        "supervised_services"
    ):
        return
    lock = Path(store.path).with_suffix(".sessions.lock")
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        supervise_services(config)
