"""Read one event; deliver only when explicitly requested and eligible."""

import argparse
import json
import sys
import time
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from . import __version__
from .core import Decision, InputError, decide
from .breaker import BreakerStore
from .parsing import parse_event, parse_routes
from .pr_resolver import resolve_pr_open
from .state import StateError, StatePersistenceError, StateStore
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
    try:
        package_version = version("hookroute")
    except PackageNotFoundError:
        package_version = __version__
    parser.add_argument("--version", action="version", version=package_version)
    commands = parser.add_subparsers(dest="command", required=True)
    event = commands.add_parser("event", allow_abbrev=False, help="route one JSON event")
    mode = event.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show the decision without sending")
    mode.add_argument("--send", action="store_true", help="deliver one eligible event")
    event.add_argument("--routes", default="routes.toml", metavar="PATH", help="TOML route file")
    event.add_argument("--file", metavar="PATH", help="JSON event file (default: stdin)")
    event.add_argument("--state", metavar="PATH", help="private JSON send history")
    event.add_argument("--check-pr", action="store_true",
                       help="look up missing PR status with gh or the Bitbucket Cloud API")
    status = commands.add_parser("status", allow_abbrev=False, help="show read-only breaker status")
    status.add_argument("--routes", default="routes.toml", metavar="PATH")
    status.add_argument("--state", metavar="PATH")
    warned = False
    warning = {"warning": "hookroute: state cannot be persisted; dedupe, cooldown and "
               "the hourly cap will not apply across runs"}
    try:
        args = parser.parse_args(argv)
        routes = parse_routes(_read(args.routes, "could not read routes"))
        store = StateStore(args.state)
        store.read()  # Invalid state fails closed even when no route matches.
        breaker = BreakerStore(args.state)
        breaker.read()
        if not store.can_persist():
            print(json.dumps(warning), file=sys.stderr)
            warned = True
        if args.command == "status":
            now = time.time()
            print(json.dumps([breaker.status(route, now) for route in routes]))
            return 0
        canonical = parse_event(_read(args.file, "could not read event"))
        decision = decide(canonical, routes,
                          pr_open_resolver=resolve_pr_open if args.check_pr else None,
                          state_store=store, now=time.time())
        sent, http_status = False, None
        state_saved = True
        reason = decision.reason
        if decision.would_send:
            route = next(route for route in routes if route.name == decision.rule)
            if breaker.reason(route, time.time()):
                decision = Decision(route.name, False, "circuit_open")
                reason = decision.reason
        if args.send and decision.would_send:
            route = next(route for route in routes if route.name == decision.rule)
            secret = resolve_secret(route)
            if secret is None and (route.secret_env is not None or route.secret_file is not None):
                reason = "secret_unavailable"
            else:
                with breaker.guard(route), store.guard(), breaker.lock():
                    # A preceding send may have changed history while we waited.
                    now = time.time()
                    suppression = store.reason(canonical, route, now) or breaker.reason(route, now)
                    if suppression is not None:
                        decision = Decision(route.name, False, suppression)
                        reason = decision.reason
                    else:
                        sent, http_status = post(canonical, route, secret)
                        reason = "sent" if sent else "send_failed"
                        try:
                            opened = breaker.record_result(route, sent, time.time())
                        except StateError:
                            if not sent:
                                raise
                            # Never classify a confirmed POST as safe to resend.
                            opened = None
                            state_saved = False
                        if opened is not None:
                            print(json.dumps({"circuit_open": opened}), file=sys.stderr)
                        if sent:
                            now = time.time()
                            try:
                                store.record_sent(canonical, route, now)
                            except StateError:
                                try:
                                    store.record_sent(canonical, route, now)
                                except StateError:
                                    state_saved = False
                            if not state_saved:
                                print(json.dumps({"error":
                                    f"hookroute: could not write state file {store.path}"}),
                                    file=sys.stderr)
    except InputError as error:
        if isinstance(error, StatePersistenceError) and not warned:
            print(json.dumps(warning), file=sys.stderr)
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    result = {**asdict(decision), "sent": sent, "http_status": http_status, "reason": reason}
    if not state_saved:
        result["state_saved"] = False
    print(json.dumps(result))
    if not state_saved:
        return 4
    return 3 if reason == "send_failed" else 0
