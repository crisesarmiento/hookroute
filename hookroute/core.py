"""Canonical event and stateless routing, independent of the CLI."""

import re
import ipaddress
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit


MAX_SEND_TIMEOUT_SECONDS = 30


class InputError(ValueError):
    """A validation error with a static message safe for CLI output."""


class State(StrEnum):
    WORKING = "working"
    BLOCKED = "blocked"
    WAITING = "waiting"
    DONE = "done"


def _text(value: object) -> bool:
    return (
        isinstance(value, str) and bool(value) and value == value.strip()
        and all(char.isprintable() for char in value)
    )


def _path(value: str, message: str) -> str:
    if not _text(value) or not value.startswith("/") or value.startswith("//"):
        raise InputError(message)
    path = PurePosixPath(value)
    if ".." in path.parts:
        raise InputError(message)
    return str(path)


def _valid_url(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-zA-Z0-9:/.%@!\[\]$&'()*+,;=_~\-]+", value
    ) or re.search(r"%(?![0-9a-fA-F]{2})", value):
        return False
    try:
        url = urlsplit(value)
        # urlsplit checks malformed bracketed hosts; accessing port checks its range.
        port = url.port
        if url.scheme not in ("http", "https") or not url.hostname or port == 0:
            return False
        if url.netloc.startswith("["):
            return bool(re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", url.netloc))
        label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
        return bool(re.fullmatch(rf"{label}(?:\.{label})*\.?(?::[0-9]+)?", url.netloc))
    except ValueError:
        return False


@dataclass(frozen=True, slots=True, repr=False)
class Event:
    repo: str
    workspace: str
    workspace_path: str
    branch: str
    state: State
    timestamp: datetime
    head_sha: str | None = None
    pr_open: bool | None = None
    git_remote: str | None = None

    def __post_init__(self) -> None:
        if not all(_text(value) for value in (self.repo, self.workspace, self.branch)):
            raise InputError("repo, workspace and branch must be nonempty text")
        object.__setattr__(self, "workspace_path", _path(
            self.workspace_path, "workspace_path must be an absolute POSIX path without '..'"
        ))
        if not isinstance(self.state, State):
            raise InputError("invalid event state")
        if not isinstance(self.timestamp, datetime) or self.timestamp.utcoffset() is None:
            raise InputError("timestamp must have a timezone")
        if self.head_sha is not None and (
            not isinstance(self.head_sha, str)
            or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", self.head_sha)
        ):
            raise InputError("head_sha must be a full Git object ID")
        if self.pr_open is not None and type(self.pr_open) is not bool:
            raise InputError("event pr_open must be a boolean")
        if self.git_remote is not None and not _text(self.git_remote):
            raise InputError("event git_remote must be nonempty text")


@dataclass(frozen=True, slots=True, repr=False)
class Route:
    name: str
    states: frozenset[State]
    url: str
    folder: str | None = None
    git_remote: str | None = None
    repo: str | None = None
    workspace: str | None = None
    pr_open: bool | None = None
    cooldown_seconds: int = 300
    max_per_branch_hour: int = 6
    secret_file: str | None = None
    secret_env: str | None = None
    secret_header: str = "Authorization"
    timeout_seconds: int = 10
    breaker_failures: int = 3
    breaker_open_seconds: int = 600

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,31}", self.name
        ):
            raise InputError("invalid route name")
        if not isinstance(self.states, frozenset) or not self.states or not all(
            isinstance(state, State) for state in self.states
        ):
            raise InputError("invalid route states")
        if not _valid_url(self.url):
            raise InputError("route url must be HTTP(S) without credentials, query or fragment")
        if all(value is None for value in (self.folder, self.git_remote, self.repo, self.workspace)):
            raise InputError("route must have at least one selector")
        if self.folder is not None:
            object.__setattr__(self, "folder", _path(
                self.folder, "folder must be an absolute POSIX path without '..'"
            ))
        if any(value is not None and not _text(value)
               for value in (self.git_remote, self.repo, self.workspace)):
            raise InputError("route selectors must be nonempty text")
        if self.pr_open is not None and type(self.pr_open) is not bool:
            raise InputError("route pr_open must be a boolean")
        if type(self.cooldown_seconds) is not int or self.cooldown_seconds < 0:
            raise InputError("cooldown_seconds must be an integer >= 0")
        if type(self.max_per_branch_hour) is not int or self.max_per_branch_hour < 1:
            raise InputError("max_per_branch_hour must be an integer >= 1")
        for field in ("breaker_failures", "breaker_open_seconds"):
            value = getattr(self, field)
            if type(value) is not int or value < 1:
                raise InputError(f"{field} must be an integer >= 1")
        if self.secret_file is not None and self.secret_env is not None:
            raise InputError("only one secret source is allowed")
        if self.secret_file is not None:
            _path(self.secret_file, "secret_file must be an absolute POSIX path without '..'")
        if self.secret_env is not None and (
            not isinstance(self.secret_env, str)
            or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", self.secret_env)
        ):
            raise InputError("invalid secret_env name")
        if not isinstance(self.secret_header, str) or not re.fullmatch(
            r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+", self.secret_header
        ):
            raise InputError("invalid secret_header name")
        if self.secret_header.lower() in {
            "host", "content-type", "content-length", "user-agent",
            "connection", "transfer-encoding", "proxy-authorization",
        }:
            raise InputError("secret_header conflicts with transport headers")
        if (type(self.timeout_seconds) is not int
                or not 1 <= self.timeout_seconds <= MAX_SEND_TIMEOUT_SECONDS):
            raise InputError(
                f"timeout_seconds must be an integer from 1 to {MAX_SEND_TIMEOUT_SECONDS}"
            )
        url = urlsplit(self.url)
        if url.scheme == "http" and (
            self.secret_file is not None or self.secret_env is not None
        ):
            try:
                loopback = ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:
                loopback = url.hostname == "localhost"
            if not loopback:
                raise InputError("HTTP with a secret requires a loopback host")


class PROpenResolver(Protocol):
    def __call__(self, event: Event, /) -> bool | None:
        """Return None if the PR status is unknown."""


class SendHistory(Protocol):
    def reason(self, event: Event, route: Route, now: float) -> str | None:
        """Return a suppression reason, or None when eligible."""


@dataclass(frozen=True, slots=True)
class Decision:
    rule: str | None
    would_send: bool
    reason: str


def decide(
    event: Event, routes: Iterable[Route], *, pr_open_resolver: PROpenResolver | None = None,
    state_store: SendHistory | None = None, now: float | None = None,
) -> Decision:
    """Apply the first complete match; an unknown PR status matches neither boolean."""
    path = PurePosixPath(event.workspace_path)
    pr_open = event.pr_open
    needs_lookup = pr_open is None and pr_open_resolver is not None
    saw_unknown = False
    for route in routes:
        if event.state not in route.states or (
            route.folder is not None and not path.is_relative_to(route.folder)
        ) or any(
            expected is not None and expected != actual
            for expected, actual in (
                (route.git_remote, event.git_remote),
                (route.repo, event.repo),
                (route.workspace, event.workspace),
            )
        ):
            continue
        if route.pr_open is not None:
            if needs_lookup and pr_open_resolver is not None:
                pr_open = pr_open_resolver(event)
                needs_lookup = False
            if type(pr_open) is not bool:
                saw_unknown = True
                continue
            if pr_open != route.pr_open:
                continue
        if state_store is not None:
            if now is None:
                raise InputError("state decisions require an injected clock")
            reason = state_store.reason(event, route, now)
            if reason is not None:
                return Decision(route.name, False, reason)
        return Decision(route.name, True, "rule_matched")
    return Decision(None, False, "pr_open_unknown" if saw_unknown else "no_rule_matched")
