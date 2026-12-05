"""Explicit one-shot delivery. Never expose transport exceptions or response bodies."""

import json
import os
import stat
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .core import Event, InputError, Route


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_secret(route: Route) -> str | None:
    """Read only after eligibility; validate the opened file before reading bytes."""
    secret = None
    if route.secret_file is not None:
        try:
            fd = os.open(route.secret_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 4096
                ):
                    raise ValueError
                data = source.read(4097)
                if len(data) > 4096:
                    raise ValueError
                secret = data.decode("ascii")
                if secret.endswith("\n"):
                    secret = secret[:-1]
                if not _valid_secret(secret):
                    raise ValueError
        except (OSError, ValueError):
            raise InputError(
                f"hookroute: secret file {route.secret_file} is unreadable or has unsafe permissions"
            ) from None
    elif route.secret_env is not None:
        secret = os.environ.get(route.secret_env)
        if not _valid_secret(secret):
            return None
    return secret


def _valid_secret(secret: str | None) -> bool:
    return bool(secret) and all(33 <= ord(char) <= 126 for char in secret)


def post(event: Event, route: Route, secret: str | None) -> tuple[bool, int | None]:
    """Send once, without redirects, retries, or reading a response body."""
    body = {
        "rule": route.name, "repo": event.repo, "workspace": event.workspace,
        "branch": event.branch, "head_sha": event.head_sha, "state": event.state.value,
        "pr_open": event.pr_open, "timestamp": event.timestamp.isoformat(),
    }
    headers = {"Content-Type": "application/json", "User-Agent": f"hookroute/{__version__}"}
    if secret is not None:
        headers[route.secret_header] = (
            f"Bearer {secret}" if route.secret_header.lower() == "authorization" else secret
        )
    try:
        request = Request(route.url, data=json.dumps(body).encode("utf-8"),
                          headers=headers, method="POST")
        with build_opener(_NoRedirect()).open(request, timeout=route.timeout_seconds) as response:
            status = response.status
        return 200 <= status < 300, status
    except HTTPError as error:
        status = error.code
        error.close()
        return False, status
    except (OSError, URLError, HTTPException, ValueError):
        return False, None
