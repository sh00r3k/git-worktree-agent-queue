"""Run operator-configured verification commands in the isolated checkout."""

import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import WORKER_BASE_ENV
from .store import QueueError


def verify_changes(checkout: Path, commands: list[list[str]]) -> str:
    """Return the private log path for checks run by the dispatcher."""
    if (
        not isinstance(commands, list)
        or not commands
        or any(
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and arg for arg in command)
            for command in commands
        )
    ):
        raise QueueError("build_checks must be a list of nonempty argument vectors")
    directory = Path.home() / ".cache/wtq/build"
    directory.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key in WORKER_BASE_ENV}
    with NamedTemporaryFile(
        dir=directory, prefix="verify-", suffix=".log", delete=False
    ) as log:
        for command in commands:
            result = subprocess.run(
                command,
                cwd=checkout,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=1800,
            )
            if result.returncode:
                raise QueueError(
                    f"verification exited with {result.returncode}; see {log.name}"
                )
        return log.name
