"""POSIX-only, private send history. Reading never creates or changes files."""

import fcntl
import json
import math
import os
import re
import stat
import tempfile
from pathlib import Path

from .core import Event, InputError, Route, State, _text


class StateError(InputError):
    def __init__(self, path: Path | None = None) -> None:
        message = (f"hookroute: state file {path} is corrupt or unreadable"
                   if path is not None else "could not read or update state")
        super().__init__(message)


def default_state_path() -> Path:
    home = os.environ.get("XDG_STATE_HOME")
    base = Path(home) if home else Path.home() / ".local/state"
    return base / "hookroute/state.json"


def _timestamp(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise StateError()
        result[key] = value
    return result


def _private(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise StateError()


class StateStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_state_path()
        if ".ssh" in self.path.parts or self.path.name.startswith(".env") or self.path.name in {
            "auth.json", "service.json"
        }:
            raise StateError()

    def _read(self) -> list[dict]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, encoding="utf-8") as source:
            _private(source.fileno())
            records = json.load(source, object_pairs_hook=_unique)
        if not isinstance(records, list):
            raise StateError()
        fields = {"route", "repo", "branch", "head_sha", "state", "timestamp"}
        for record in records:
            if not isinstance(record, dict) or record.keys() != fields:
                raise StateError()
            if not isinstance(record["route"], str) or not re.fullmatch(
                r"[a-z][a-z0-9_-]{0,31}", record["route"]
            ) or not all(_text(record[key]) for key in ("repo", "branch")):
                raise StateError()
            if record["head_sha"] is not None and (
                not isinstance(record["head_sha"], str)
                or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", record["head_sha"])
            ):
                raise StateError()
            if record["state"] not in tuple(State) or not _timestamp(record["timestamp"]):
                raise StateError()
        return records

    def read(self) -> list[dict]:
        """Return a validated atomic snapshot, failing closed on any invalid state."""
        try:
            return self._read()
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise StateError(self.path) from None

    def reason(self, event: Event, route: Route, now: float) -> str | None:
        if not _timestamp(now):
            raise StateError()
        records = [
            record for record in self.read()
            if record["timestamp"] > now - 86400 and record["route"] == route.name
        ]
        branch = [record for record in records
                  if record["repo"] == event.repo and record["branch"] == event.branch]
        sha = event.head_sha.lower() if event.head_sha else None
        if sha and any(record["head_sha"] == sha and record["state"] == event.state
                       for record in branch):
            return "deduped"
        if any(record["timestamp"] > now - route.cooldown_seconds for record in records):
            return "cooldown"
        if sum(record["timestamp"] > now - 3600 for record in branch) >= route.max_per_branch_hour:
            return "hourly_cap"
        return None

    def record_sent(self, event: Event, route: Route, now: float) -> None:
        """Record a completed send, not a reservation; callers inject wall-clock seconds."""
        if not _timestamp(now):
            raise StateError()
        temporary = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self.path.parent.stat()
            if info.st_mode & 0o077:
                raise StateError()
            lock = self.path.with_name(self.path.name + ".lock")
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+") as locked:
                _private(locked.fileno())
                fcntl.flock(locked.fileno(), fcntl.LOCK_EX)
                records = self.read()
                records.append({
                    "route": route.name, "repo": event.repo, "branch": event.branch,
                    "head_sha": event.head_sha.lower() if event.head_sha else None,
                    "state": event.state.value, "timestamp": now,
                })
                records = sorted(
                    (record for record in records if record["timestamp"] > now - 86400),
                    key=lambda record: record["timestamp"],
                )[-1000:]
                fd, temporary = tempfile.mkstemp(prefix=".state-", dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as target:
                    json.dump(records, target, ensure_ascii=True, allow_nan=False)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, self.path)
                temporary = None
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise StateError() from None
        finally:
            if temporary is not None:
                os.unlink(temporary)
