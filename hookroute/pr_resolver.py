"""Opt-in, ephemeral PR lookup through the user's authenticated gh."""

import json
import os
import re
import subprocess
from pathlib import Path

from .core import Event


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
        result = subprocess.run(
            ["gh", "pr", "list", "--head", event.branch, "--state", "open",
             "--json", "number", "--limit", "1"],
            cwd=event.workspace_path, env=environment, timeout=timeout,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
    except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired, RecursionError):
        return None
    return bool(data) if isinstance(data, list) else None
