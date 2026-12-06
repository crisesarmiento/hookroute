"""Breaker evidence: injected time, loopback HTTP, private persistence and concurrency."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import threading
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from hookroute.breaker import BreakerStore
from hookroute.cli import main
from hookroute.core import InputError
from hookroute.parsing import parse_event, parse_routes
from hookroute.state import StateError, StateStore
from tests.test_send import EVENT, ROOT, Receiver
from tests import test_send


NOW = 1800000000


class BreakerTests(unittest.TestCase):
    setUp = test_send.SendTests.setUp
    configure = test_send.SendTests.configure
    assert_private = test_send.SendTests.assert_private

    def invoke(self, flags=("--send",), event=None, now=NOW, command="event", check_state=True):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(EVENT if event is None else event))),
            patch("hookroute.cli.time.time", return_value=now),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            try:
                code = main([command, "--routes", str(self.routes),
                             "--state", str(self.state), *flags])
            except Exception:
                self.assert_private(traceback.format_exc())
                self.fail("unexpected exception (details omitted)")
        self.assert_private(out.getvalue() + err.getvalue())
        for path in (self.state, self.breaker.path):
            if check_state and path.exists():
                self.assert_private(path.read_text())
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    @property
    def breaker(self):
        return BreakerStore(self.state)

    def route(self):
        return parse_routes(self.routes.read_text())[0]

    def test_threshold_open_no_http_and_failed_probe_reopens(self):
        with Receiver(401, response_body=self.secret.encode()) as receiver:
            self.configure(receiver.url)
            for number in range(3):
                code, result, err = self.invoke(now=NOW + number)
                self.assertEqual((code, result["reason"], result["http_status"]),
                                 (3, "send_failed", 401))
                self.assertEqual(bool(err), number == 2)
            self.assertEqual(json.loads(err), {"circuit_open": {
                "route": "test", "consecutive_failures": 3, "open_until": NOW + 602}})
            self.assertFalse(self.state.exists())
            self.assertEqual(self.invoke(now=NOW + 601)[1]["reason"], "circuit_open")
            self.assertEqual(len(receiver.requests), 3)
            self.assertEqual(self.invoke(now=NOW + 602)[0], 3)
            record = self.breaker.status(self.route(), NOW + 602)
            self.assertEqual((record["state"], record["consecutive_failures"],
                              record["open_until"]), ("open", 4, NOW + 1202))
            self.assertEqual(len(receiver.requests), 4)

    def test_success_closes_probe_and_resets_count(self):
        with Receiver(204) as receiver:
            self.configure(receiver.url, limits="cooldown_seconds = 0\nbreaker_failures = 1")
            route = self.route()
            self.breaker.record_result(route, False, NOW)
            code, result, err = self.invoke(now=NOW + 600)
            self.assertEqual((code, result["sent"], err), (0, True, ""))
            record = self.breaker.status(route, NOW + 600)
            self.assertEqual((record["state"], record["consecutive_failures"],
                              record["open_until"], record["last_sent_time"],
                              record["last_failure_time"]), ("closed", 0, None, NOW + 600, NOW))
            self.assertEqual(len(StateStore(self.state).read()), 1)
            self.breaker.record_result(route, False, NOW + 601)
            self.breaker.record_result(route, True, NOW + 602)
            self.assertEqual(self.breaker.status(route, NOW + 602)["consecutive_failures"], 0)

    def test_status_and_decision_modes_are_private_read_only(self):
        self.configure("https://receiver.invalid/unique-sentinel-url")
        self.assertEqual(self.invoke((), command="status")[1][0]["state"], "closed")
        self.assertEqual(list(self.root.iterdir()), [self.routes])
        route = self.route()
        self.breaker.record_result(replace(route, breaker_failures=1), False, NOW)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        with patch("hookroute.cli.post", side_effect=AssertionError("HTTP attempted")), patch(
            "hookroute.cli.resolve_secret", side_effect=AssertionError("secret read")
        ):
            for flags in ((), ("--dry-run",)):
                self.assertEqual(self.invoke(flags, now=NOW + 599)[1]["reason"], "circuit_open")
                result = self.invoke(flags, now=NOW + 600)[1]
                self.assertTrue(result["would_send"])
                self.assertFalse(result["sent"])
            for now, expected in ((NOW, "open"), (NOW + 600, "half_open")):
                code, result, err = self.invoke((), now=now, command="status")
                self.assertEqual((code, result[0]["state"], err), (0, expected, ""))
                for marker in (str(self.root), "Authorization", "HOOKROUTE_TEST_SECRET"):
                    self.assertFalse(marker in json.dumps(result), "private metadata disclosed")
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        self.assertEqual(before, after)

    def test_history_precedes_breaker_and_routes_are_independent(self):
        self.configure("https://receiver.invalid/sentinel-url")
        route = self.route()
        canonical = parse_event(json.dumps(EVENT))
        StateStore(self.state).record_sent(canonical, route, NOW)
        self.breaker.record_result(replace(route, breaker_failures=1), False, NOW)
        self.assertEqual(self.invoke(())[1]["reason"], "deduped")
        self.assertEqual(self.invoke((), event=EVENT | {"head_sha": "b" * 40})[1]["reason"], "cooldown")
        self.configure(self.url, limits="cooldown_seconds = 0\nmax_per_branch_hour = 1")
        self.assertEqual(self.invoke((), event=EVENT | {"head_sha": "b" * 40})[1]["reason"], "hourly_cap")
        other = replace(route, name="other")
        self.assertIsNone(self.breaker.reason(other, NOW))
        self.breaker.record_result(other, True, NOW)
        self.assertEqual(self.breaker.status(route, NOW)["state"], "open")

    def test_fresh_process_observes_persisted_open_state(self):
        self.configure("https://receiver.invalid/sentinel-url")
        self.breaker.record_result(replace(self.route(), breaker_failures=1), False, NOW)
        script = """
import json, sys
from hookroute.breaker import BreakerStore
from hookroute.parsing import parse_routes
route = parse_routes(open(sys.argv[1]).read())[0]
print(json.dumps(BreakerStore(sys.argv[2]).status(route, float(sys.argv[3]))))
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.routes), str(self.state),
                                 str(NOW)], capture_output=True, text=True, cwd=ROOT)
        self.assert_private(result.stdout + result.stderr)
        self.assertEqual((result.returncode, json.loads(result.stdout)["state"], result.stderr),
                         (0, "open", ""))

    def test_open_route_does_not_block_another_receiver_route(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            source = self.routes.read_text()
            self.routes.write_text(source + "\n" + source.replace(
                'name = "test"', 'name = "other"'
            ).replace(json.dumps(EVENT["repo"]), '"other-repo"'))
            self.breaker.record_result(replace(self.route(), breaker_failures=1), False, NOW)
            self.assertEqual(self.invoke()[1]["reason"], "circuit_open")
            code, result, err = self.invoke(event=EVENT | {"repo": "other-repo"})
            self.assertEqual((code, result["rule"], result["sent"], err), (0, "other", True, ""))
            self.assertEqual(len(receiver.requests), 1)
            code, result, err = self.invoke((), command="status")
            self.assertEqual((code, [(item["route"], item["state"]) for item in result], err),
                             (0, [("test", "open"), ("other", "closed")], ""))

    def test_concurrent_writers_and_single_failed_probe(self):
        self.configure("https://receiver.invalid/sentinel-url")
        route = replace(self.route(), breaker_failures=1)
        self.breaker.record_result(route, False, NOW)
        barrier = threading.Barrier(2)
        attempted = []

        def probe():
            store = self.breaker
            barrier.wait(timeout=5)
            with store.guard(route):
                if store.reason(route, NOW + 600) is None:
                    attempted.append(True)
                    store.record_result(route, False, NOW + 600)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for future in [pool.submit(probe) for _ in range(2)]:
                future.result(timeout=10)
        self.assertEqual(len(attempted), 1)
        self.assertEqual(self.breaker.status(route, NOW + 600)["consecutive_failures"], 2)

        def failures(name):
            for _ in range(10):
                self.breaker.record_result(replace(route, name=name), False, NOW)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for future in [pool.submit(failures, name) for name in ("one", "two")]:
                future.result(timeout=10)
        for name in ("one", "two"):
            self.assertEqual(self.breaker.status(replace(route, name=name), NOW)["consecutive_failures"], 10)

    def test_two_cli_processes_send_only_one_failed_probe(self):
        with Receiver(503) as receiver:
            self.configure(receiver.url, limits="breaker_failures = 1")
            self.breaker.record_result(self.route(), False, NOW - 600)
            script = """
import sys
from unittest.mock import patch
from hookroute.cli import main
with patch("hookroute.cli.time.time", return_value=1800000000):
    sys.exit(main(sys.argv[1:]))
"""
            barrier = threading.Barrier(2)

            def invoke_process():
                barrier.wait(timeout=5)
                return subprocess.run(
                    [sys.executable, "-c", script, "event", "--send", "--routes",
                     str(self.routes), "--state", str(self.state)],
                    input=json.dumps(EVENT), capture_output=True, text=True, cwd=ROOT, timeout=10,
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(invoke_process) for _ in range(2)]
                results = [future.result(timeout=15) for future in futures]
            for result in results:
                self.assert_private(result.stdout + result.stderr)
            self.assertEqual(sorted(result.returncode for result in results), [0, 3])
            self.assertEqual(sorted(json.loads(result.stdout)["reason"] for result in results),
                             ["circuit_open", "send_failed"])
            self.assertEqual(len(receiver.requests), 1)

    def concurrent_cli_results(self, events):
        """Hold the guard until both CLIs have completed their initial checks."""
        script = """
import sys
from unittest.mock import patch
from hookroute.breaker import BreakerStore
from hookroute.cli import main
guard = BreakerStore.guard
def ready(store, route):
    print("ready", flush=True)
    return guard(store, route)
with patch.object(BreakerStore, "guard", ready), patch(
    "hookroute.cli.time.time", return_value=1800000000
):
    sys.exit(main(sys.argv[1:]))
"""
        processes = []
        try:
            with self.breaker.guard(self.route()):
                for number, event in enumerate(events):
                    event_file = self.root / f"concurrent-event-{number}.json"
                    event_file.write_text(json.dumps(event))
                    processes.append(subprocess.Popen(
                        [sys.executable, "-c", script, "event", "--send", "--routes",
                         str(self.routes), "--state", str(self.state), "--file", str(event_file)],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT,
                    ))
                for process in processes:
                    ready = process.stdout.readline()
                    self.assert_private(ready)
                    self.assertEqual(ready, "ready\n")
            results = []
            for process in processes:
                out, err = process.communicate(timeout=10)
                self.assert_private(out + err)
                self.assertEqual((process.returncode, err), (0, ""))
                results.append(json.loads(out))
            for path in (self.state, self.breaker.path):
                self.assert_private(path.read_text())
            return results
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()

    def test_concurrent_cli_same_event_is_deduped_under_guard(self):
        with Receiver() as receiver:
            self.configure(receiver.url, limits="cooldown_seconds = 0")
            results = self.concurrent_cli_results([EVENT, EVENT])
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(sorted(result["reason"] for result in results), ["deduped", "sent"])
            suppressed = next(result for result in results if not result["sent"])
            self.assertEqual(suppressed, {"rule": "test", "would_send": False,
                                         "reason": "deduped", "sent": False, "http_status": None})
            self.assertEqual(len(StateStore(self.state).read()), 1)

    def test_concurrent_cli_distinct_events_recheck_cooldown(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            results = self.concurrent_cli_results([EVENT, EVENT | {"head_sha": "b" * 40}])
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(sorted(result["reason"] for result in results), ["cooldown", "sent"])
            self.assertFalse(next(result for result in results if not result["sent"])["would_send"])

    def test_concurrent_cli_distinct_events_recheck_hourly_cap(self):
        with Receiver() as receiver:
            self.configure(receiver.url, limits="cooldown_seconds = 0\nmax_per_branch_hour = 1")
            results = self.concurrent_cli_results([EVENT, EVENT | {"head_sha": "b" * 40}])
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(sorted(result["reason"] for result in results), ["hourly_cap", "sent"])
            self.assertFalse(next(result for result in results if not result["sent"])["would_send"])

    def test_concurrent_cli_distinct_branch_remains_eligible(self):
        with Receiver() as receiver:
            self.configure(receiver.url, limits="cooldown_seconds = 0\nmax_per_branch_hour = 1")
            results = self.concurrent_cli_results([EVENT, EVENT | {"branch": "other-branch"}])
            self.assertEqual(len(receiver.requests), 2)
            self.assertTrue(all(result["sent"] for result in results))
            self.assertEqual(len(StateStore(self.state).read()), 2)

    def test_transport_failures_count_and_secret_unavailable_does_not(self):
        self.configure("http://127.0.0.1:1/sentinel-url")
        with patch("hookroute.cli.post", return_value=(False, None)):
            self.assertEqual(self.invoke()[0], 3)
            self.assertEqual(self.breaker.status(self.route(), NOW)["consecutive_failures"], 1)
        before = self.breaker.path.read_bytes()
        with patch("hookroute.cli.resolve_secret", return_value=None), patch(
            "hookroute.cli.post", side_effect=AssertionError("HTTP attempted")
        ):
            self.assertEqual(self.invoke()[1]["reason"], "secret_unavailable")
        self.assertEqual(self.breaker.path.read_bytes(), before)

    def test_bad_breaker_fails_closed_without_match_and_unsafe_locks_refused(self):
        self.configure("https://receiver.invalid/sentinel-url")
        self.breaker.record_result(self.route(), False, NOW)
        before = self.breaker.path.read_bytes()
        self.breaker.path.write_text(self.secret)
        self.assertEqual(self.invoke((), event=EVENT | {"state": "working"}, check_state=False)[0], 2)
        self.breaker.path.write_bytes(before)
        with patch("hookroute.breaker.os.open", side_effect=PermissionError(self.secret)):
            self.assertEqual(self.invoke((), command="status")[0], 2)
        lock = self.breaker.path.with_name(self.breaker.path.name + ".lock")
        lock.chmod(0o644)
        with self.assertRaises(StateError):
            self.breaker.record_result(self.route(), False, NOW)
        self.assertEqual(self.breaker.path.read_bytes(), before)
        lock.chmod(0o600)
        self.breaker.path.unlink()
        self.breaker.path.symlink_to(self.root / "missing")
        self.assertEqual(self.invoke((), command="status", check_state=False)[0], 2)

    def test_permissions_atomicity_and_safe_errors(self):
        self.configure("https://receiver.invalid/sentinel-url")
        self.state = self.root / "nested/private/state.json"
        old = os.umask(0)
        try:
            with patch("os.chmod", side_effect=AssertionError("late chmod")), patch(
                "os.fchmod", side_effect=AssertionError("late chmod")
            ):
                with self.breaker.guard(self.route()):
                    self.breaker.record_result(self.route(), False, NOW)
        finally:
            os.umask(old)
        for path in (self.root / "nested", self.state.parent, *self.state.parent.iterdir()):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
        before = self.breaker.path.read_bytes()
        with patch("hookroute.breaker.os.replace", side_effect=OSError(self.secret)):
            try:
                self.breaker.record_result(self.route(), False, NOW)
            except StateError as error:
                self.assert_private("".join(traceback.format_exception(error)))
            else:
                self.fail("failed replace accepted")
        self.assertEqual(before, self.breaker.path.read_bytes())
        self.assertFalse(any(p.name.startswith(".breaker-") for p in self.state.parent.iterdir()))
        for content in (self.secret, '{"test": {}}', '{"test":{},"test":{}}', "[]"):
            self.breaker.path.write_text(content)
            code, result, err = self.invoke((), command="status", check_state=False)
            self.assertEqual((code, result), (2, None))
            self.assertEqual(json.loads(err), {"error":
                f"hookroute: state file {self.breaker.path} is corrupt or unreadable"})
        self.breaker.path.write_bytes(before)
        self.breaker.path.chmod(0o644)
        self.assertEqual(self.invoke((), command="status")[0], 2)

    def test_validation_defaults_and_unknown_fields(self):
        self.configure("https://receiver.invalid/sentinel-url")
        route = self.route()
        self.assertEqual((route.breaker_failures, route.breaker_open_seconds), (3, 600))
        for field in ("breaker_failures", "breaker_open_seconds"):
            for value in (0, -1, True, 1.5, "3"):
                with self.assertRaises(InputError):
                    replace(route, **{field: value})
            for value in ("0", "-1", "true", "1.5", '"3"'):
                with self.assertRaises(InputError):
                    parse_routes(self.routes.read_text() + f"{field} = {value}\n")
        with self.assertRaises(InputError):
            parse_routes(self.routes.read_text() + "unknown_breaker = 3\n")
