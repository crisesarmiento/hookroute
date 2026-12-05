"""Read one event; deliver only when explicitly requested and eligible."""

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .core import InputError, decide
from .parsing import parse_event, parse_routes
from .state import StateStore
from .send import post, resolve_secret


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InputError("invalid arguments; see hookroute --help")


def _read(path: str | None, message: str) -> str:
    try:
        if path is None:
            return sys.stdin.read()
        file = Path(path)
        if ".ssh" in file.parts or file.name.startswith(".env") or file.name in {
            "auth.json", "service.json"
        }:
            raise InputError(message)
        return file.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError):
        raise InputError(message) from None


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="hookroute", allow_abbrev=False, description="Decide locally; send only with --send.")
    commands = parser.add_subparsers(dest="command", required=True)
    event = commands.add_parser("event", allow_abbrev=False, help="route one JSON event")
    mode = event.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show the decision without sending")
    mode.add_argument("--send", action="store_true", help="deliver one eligible event")
    event.add_argument("--routes", default="routes.toml", metavar="PATH", help="TOML route file")
    event.add_argument("--file", metavar="PATH", help="JSON event file (default: stdin)")
    event.add_argument("--state", metavar="PATH", help="private JSON send history")
    try:
        args = parser.parse_args(argv)
        routes = parse_routes(_read(args.routes, "could not read routes"))
        store = StateStore(args.state)
        store.read()  # Invalid state fails closed even when no route matches.
        canonical = parse_event(_read(args.file, "could not read event"))
        decision = decide(canonical, routes,
                          state_store=store, now=time.time())
        sent, http_status = False, None
        reason = decision.reason
        if args.send and decision.would_send:
            route = next(route for route in routes if route.name == decision.rule)
            secret = resolve_secret(route)
            if secret is None and (route.secret_env is not None or route.secret_file is not None):
                reason = "secret_unavailable"
            else:
                sent, http_status = post(canonical, route, secret)
                reason = "sent" if sent else "send_failed"
                if sent:
                    store.record_sent(canonical, route, time.time())
    except InputError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    print(json.dumps({**asdict(decision), "sent": sent, "http_status": http_status, "reason": reason}))
    return 3 if reason == "send_failed" else 0
