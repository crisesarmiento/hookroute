"""Opt-in, ephemeral PR lookup through gh or the Bitbucket Cloud API."""

import json
import os
import re
import signal
import stat
import subprocess
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

from .core import Event
from .http_utils import NoRedirect, valid_secret


# Each reap attempt gets a short grace period, never an unbounded wait.
_CLEANUP_TIMEOUT = 0.2

# Bitbucket Cloud only; pr_provider = "bitbucket" never means Server / Data Center.
_BITBUCKET_HOST = "bitbucket.org"
_BITBUCKET_API = "https://api.bitbucket.org/2.0/repositories"
_BITBUCKET_TOKEN_FILE = "~/.config/hookroute/bitbucket-token"
# One byte over the bound detects an oversized body without trusting headers.
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# workspace / repo_slug charset; this also rejects "", ".", ".." and percent escapes.
_BITBUCKET_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# scp-like remotes without a scheme: [user@]host:path
_SCP_REMOTE = re.compile(r"(?:[^/@]+@)?([^:/]+):(.+)")


def resolve_pr_open(
    event: Event, *, pr_provider: str | None = None, timeout: float = 10
) -> bool | None:
    """Return unknown on any lookup failure, without disclosing child or API output."""
    # The branch is validated before any token read, subprocess or HTTP request.
    if event.branch.startswith("-") or not re.fullmatch(
        r"[A-Za-z0-9._/@+-]+", event.branch
    ):
        return None
    provider = pr_provider if pr_provider is not None else _detect_provider(event.git_remote)
    if provider == "bitbucket":
        return _resolve_with_bitbucket(event, timeout)
    return _resolve_with_gh(event, timeout)


def _detect_provider(git_remote: str | None) -> str:
    """A bitbucket.org remote host means Bitbucket Cloud; anything else keeps gh."""
    parts = None if git_remote is None else _remote_parts(git_remote)
    if parts is not None and parts[0].lower() == _BITBUCKET_HOST:
        return "bitbucket"
    return "github"


def _remote_parts(remote: str) -> tuple[str, str] | None:
    """Split a remote into (host, path); embedded credentials are never returned."""
    if "://" in remote:
        try:
            parsed = urlsplit(remote)
            return None if parsed.hostname is None else (parsed.hostname, parsed.path)
        except ValueError:
            return None
    match = _SCP_REMOTE.fullmatch(remote)
    return None if match is None else (match.group(1), match.group(2))


def _bitbucket_segments(path: str) -> tuple[str, str] | None:
    """Return (workspace, repo_slug) from exactly two valid path segments."""
    parts = path.strip("/").removesuffix(".git").split("/")
    if len(parts) != 2 or not all(
        _BITBUCKET_SEGMENT.fullmatch(part) for part in parts
    ):
        return None
    return parts[0], parts[1]


def _bitbucket_url(workspace: str, repo_slug: str, branch: str) -> str:
    """Build the pullrequests query; the open state must live inside q."""
    query = quote(f'state="OPEN" AND source.branch.name="{branch}"', safe="")
    return (
        f"{_BITBUCKET_API}/{quote(workspace, safe='')}/{quote(repo_slug, safe='')}"
        f"/pullrequests?pagelen=100&q={query}"
    )


def _read_bitbucket_token() -> str | None:
    """Read the fixed token file with the secret_file safety rules; None is unknown."""
    try:
        descriptor = os.open(
            os.path.expanduser(_BITBUCKET_TOKEN_FILE),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        with os.fdopen(descriptor, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096
            ):
                return None
            data = source.read(4097)
        if len(data) > 4096:
            return None
        token = data.decode("ascii")
        if token.endswith("\n"):
            token = token[:-1]
        return token if valid_secret(token) else None
    except (OSError, ValueError):
        return None


def _resolve_with_bitbucket(event: Event, timeout: float) -> bool | None:
    """Query Bitbucket Cloud read-only; every failure degrades to unknown."""
    parts = None if event.git_remote is None else _remote_parts(event.git_remote)
    segments = None if parts is None else _bitbucket_segments(parts[1])
    if segments is None:
        return None  # No usable workspace/repo_slug: unknown, token unread.
    token = _read_bitbucket_token()
    if token is None:
        return None
    request = Request(
        _bitbucket_url(segments[0], segments[1], event.branch),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        # No redirects: the Authorization header must never reach another host.
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            body = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        error.close()
        return None
    except (OSError, URLError, HTTPException, ValueError):
        return None
    if len(body) > _MAX_RESPONSE_BYTES:
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("values"), list):
        return None
    return _evaluate_pullrequests(data, event.branch, "/".join(segments))


def _source_branch_name(source: object) -> object:
    if isinstance(source, dict) and isinstance(source.get("branch"), dict):
        return source["branch"].get("name")
    return None


def _source_full_name(source: object) -> str | None:
    if (
        isinstance(source, dict) and isinstance(source.get("repository"), dict)
        and isinstance(source["repository"].get("full_name"), str)
    ):
        return source["repository"]["full_name"]
    return None


def _evaluate_pullrequests(data: dict, branch: str, repository: str) -> bool | None:
    """Count open, same-repository pull requests for this branch."""
    repository = repository.lower()
    undetermined = False
    for item in data["values"]:
        if not isinstance(item, dict) or item.get("state") != "OPEN":
            continue  # Declined, merged or superseded pull requests never count.
        source = item.get("source")
        if _source_branch_name(source) != branch:
            continue
        full_name = _source_full_name(source)
        if full_name is None:
            # The branch matches but the source repository cannot be determined,
            # so fork status is unknowable: unknown unless another value counts.
            undetermined = True
        elif full_name.lower() == repository:
            return True  # A draft stays state OPEN and counts as open.
        # Any other source repository is a fork pull request: ignore it.
    if undetermined:
        return None
    if isinstance(data.get("next"), str) and data["next"]:
        return None  # Never follow pagination; an unseen page could hold a match.
    return False


def _resolve_with_gh(event: Event, timeout: float) -> bool | None:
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
