"""Opt-in, ephemeral PR lookup through the user's authenticated gh."""

import json
import os
import re
import signal
import subprocess
from pathlib import Path

from .core import Event


# Each reap attempt gets a short grace period, never an unbounded wait.
_CLEANUP_TIMEOUT = 0.2


def resolve_pr_open(event: Event, *, timeout: float = 10) -> bool | None:
    """Return unknown on any lookup failure, without disclosing child output."""
    if event.branch.startswith("-") or not re.fullmatch(
        r"[A-Za-z0-9._/@+-]+", event.branch
    ):
        return None
    try:
        if not Path(event.workspace_path).is_dir():
            return None
        environment = os.environ.copy()
        environment["GH_PROMPT_DISABLED"] = "1"
        process = subprocess.Popen(
            ["gh", "pr", "list", "--head", event.branch, "--state", "open",
             "--json", "number", "--limit", "1"],
            cwd=event.workspace_path, env=environment, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Kill descendants holding stdout open, even if gh already exited.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass  # A failed group signal must not prevent bounded cleanup.
                return None
            if process.returncode != 0:
                return None
        finally:
            process.stdout.close()
            try:
                process.wait(timeout=_CLEANUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=_CLEANUP_TIMEOUT)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        data = json.loads(stdout)
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired, RecursionError):
        return None
    return bool(data) if isinstance(data, list) else None
