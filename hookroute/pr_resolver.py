"""Opt-in, ephemeral PR lookup through the user's authenticated gh."""

import json
import os
import re
import signal
import subprocess
from pathlib import Path

from .core import Event


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate gh and any descendants in its new session/process group."""
    if hasattr(os, "killpg") and isinstance(process.pid, int) and process.pid > 0:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    process.kill()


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
        with subprocess.Popen(
            ["gh", "pr", "list", "--head", event.branch, "--state", "open",
             "--json", "number", "--limit", "1"],
            cwd=event.workspace_path, env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_process_group(process)
                if process.stdout is not None:
                    process.stdout.close()
                process.wait()
                return None
        if process.returncode != 0:
            return None
        data = json.loads(stdout)
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired, RecursionError):
        return None
    return bool(data) if isinstance(data, list) else None
