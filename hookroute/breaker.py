"""Private per-route breaker snapshots; send guards serialize each route's probes."""

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .core import Route
from .state import StateError, StateStore, _private, _timestamp, _unique


def _empty() -> dict:
    return {"consecutive_failures": 0, "open_until": None,
            "last_failure_time": None, "last_sent_time": None}


class BreakerStore(StateStore):
    def __init__(self, path: str | Path | None = None) -> None:
        # Check the original path too, before deriving a sibling.
        super().__init__(path)
        self.path = self.path.with_name(self.path.name + ".breaker")

    def _read(self) -> dict:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, encoding="utf-8") as source:
            _private(source.fileno())
            records = json.load(source, object_pairs_hook=_unique)
        if not isinstance(records, dict):
            raise StateError()
        for name, record in records.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
                raise StateError()
            if not isinstance(record, dict) or record.keys() != _empty().keys():
                raise StateError()
            count = record["consecutive_failures"]
            if type(count) is not int or count < 0:
                raise StateError()
            if any(value is not None and not _timestamp(value)
                   for key, value in record.items() if key != "consecutive_failures"):
                raise StateError()
            if (count > 0 and record["last_failure_time"] is None
                    or count == 0 and record["open_until"] is not None):
                raise StateError()
        return records

    def status(self, route: Route, now: float) -> dict:
        if not _timestamp(now):
            raise StateError()
        record = self.read().get(route.name, _empty())
        until = record["open_until"]
        state = "closed" if until is None else "open" if now < until else "half_open"
        return {"route": route.name, "state": state, **record}

    def reason(self, route: Route, now: float) -> str | None:
        return "circuit_open" if self.status(route, now)["state"] == "open" else None

    @contextmanager
    def _lock(self, suffix: str) -> Iterator[None]:
        try:
            # mkdir(parents=True) would give intermediate directories default modes.
            missing = []
            parent = self.path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir(mode=0o700, exist_ok=True)
            if self.path.parent.stat().st_mode & 0o077:
                raise StateError()
            fd = os.open(self.path.with_name(self.path.name + suffix),
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "r+") as locked:
                _private(locked.fileno())
                fcntl.flock(locked.fileno(), fcntl.LOCK_EX)
                yield
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise StateError(self.path) from None

    def guard(self, route: Route):
        """Held through the HTTP result, not just the eligibility check."""
        return self._lock("." + route.name + ".lock")

    def record_result(self, route: Route, sent: bool, now: float) -> dict | None:
        """Return opening metadata only on a failure that opens/reopens."""
        if not _timestamp(now):
            raise StateError()
        temporary = None
        try:
            with self._lock(".lock"):
                records = self.read()
                record = records.get(route.name, _empty()).copy()
                opened = False
                if sent:
                    record.update(consecutive_failures=0, open_until=None, last_sent_time=now)
                else:
                    record["consecutive_failures"] += 1
                    record["last_failure_time"] = now
                    if (record["open_until"] is not None
                            or record["consecutive_failures"] >= route.breaker_failures):
                        record["open_until"] = now + route.breaker_open_seconds
                        opened = True
                records[route.name] = record
                fd, temporary = tempfile.mkstemp(prefix=".breaker-", dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as target:
                    json.dump(records, target, ensure_ascii=True, allow_nan=False)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, self.path)
                temporary = None
                return {"route": route.name, "consecutive_failures": record["consecutive_failures"],
                        "open_until": record["open_until"]} if opened else None
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            raise StateError(self.path) from None
        finally:
            if temporary is not None:
                os.unlink(temporary)
