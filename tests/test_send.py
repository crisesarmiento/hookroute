"""Delivery tests use disposable loopback receivers and synthetic markers only."""

import contextlib
import fcntl
import io
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import URLError

from hookroute import __version__
from hookroute.cli import main
from hookroute.core import MAX_SEND_TIMEOUT_SECONDS, InputError
from hookroute.parsing import parse_event, parse_routes
from hookroute.send import post, resolve_secret
from hookroute.state import LOCK_TIMEOUT_SECONDS, StateError, StateStore


ROOT = Path(__file__).resolve().parents[1]
EVENT = json.loads((ROOT / "examples/event.json").read_text())
EVENT["head_sha"] = "a" * 40


class Receiver:
    def __init__(self, status=204, location=None, delay=0, response_body=b""):
        self.requests = []
        self.request_received = threading.Event()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                receiver.requests.append((self.path, dict(self.headers), json.loads(body)))
                receiver.request_received.set()
                time.sleep(delay)
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                if response_body:
                    try:
                        self.wfile.write(response_body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            def do_GET(self):
                receiver.requests.append(("unexpected GET", {}, {}))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}/synthetic-url-marker"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class SendTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.routes = self.root / "routes.toml"
        self.state = self.root / "state.json"
        self.secret = "synthetic-secret-" + os.urandom(12).hex()
        self.header_value = "Bearer " + self.secret
        environment = patch.dict(os.environ, {
            "HOOKROUTE_TEST_SECRET": self.secret, "no_proxy": "*", "NO_PROXY": "*",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.url = ""

    def configure(self, url, extra='secret_env = "HOOKROUTE_TEST_SECRET"', limits=""):
        self.url = url
        self.routes.write_text(
            '[[routes]]\nname = "test"\nrepo = ' + json.dumps(EVENT["repo"])
            + '\nstates = ["done"]\nurl = ' + json.dumps(url)
            + '\n' + extra + '\n' + limits + '\n'
        )

    def assert_private(self, text):
        # Boolean assertions deliberately never render markers on failure.
        for marker in (self.secret, self.header_value, self.url):
            if marker:
                self.assertFalse(marker in text, "sensitive marker disclosed")

    def invoke(self, flags=("--send",), event=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(EVENT if event is None else event))),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            try:
                code = main(["event", "--routes", str(self.routes), "--state", str(self.state), *flags])
            except Exception:
                self.assert_private(traceback.format_exc())
                self.fail("unexpected CLI exception (details omitted)")
        self.assert_private(out.getvalue() + err.getvalue())
        if self.state.exists():
            self.assert_private(self.state.read_text())
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def test_one_post_payload_bearer_and_repeat_deduped(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            code, result, err = self.invoke()
            self.assertEqual((code, result["sent"], result["reason"], result["http_status"], err),
                             (0, True, "sent", 204, ""))
            code, result, err = self.invoke()
            self.assertEqual((code, result["sent"], result["reason"], err), (0, False, "deduped", ""))
            self.assertEqual(len(receiver.requests), 1)
            path, headers, body = receiver.requests[0]
            self.assertTrue(path == "/synthetic-url-marker", "unexpected request path")
            self.assertTrue(headers.get("Authorization") == self.header_value, "authentication mismatch")
            self.assertEqual(headers.get("Content-Type"), "application/json")
            self.assertEqual(headers.get("User-Agent"), f"hookroute/{__version__}")
            self.assertEqual(body, {
                "rule": "test", **{key: EVENT.get(key) for key in (
                    "repo", "workspace", "branch", "head_sha", "state", "pr_open"
                )}, "timestamp": EVENT["timestamp"].replace("Z", "+00:00"),
            })
            self.assertEqual(len(StateStore(self.state).read()), 1)

    def test_slow_send_concurrent_cli_waits_then_dedupes(self):
        with Receiver(delay=5) as receiver:
            self.configure(receiver.url)
            event_file = self.root / "event.json"
            event_file.write_text(json.dumps(EVENT))
            command = [
                sys.executable, "-m", "hookroute", "event", "--send",
                "--routes", str(self.routes), "--state", str(self.state),
                "--file", str(event_file),
            ]
            processes = []
            try:
                first = subprocess.Popen(command, cwd=ROOT, text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                processes.append(first)
                self.assertTrue(receiver.request_received.wait(timeout=5), "first POST not received")
                second = subprocess.Popen(command, cwd=ROOT, text=True,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                processes.append(second)
                results = []
                for process in processes:
                    out, err = process.communicate(timeout=15)
                    self.assert_private(out + err)
                    self.assertEqual((process.returncode, err), (0, ""))
                    results.append(json.loads(out))
                self.assertEqual((results[0]["reason"], results[0]["sent"]), ("sent", True))
                self.assertEqual((results[1]["reason"], results[1]["sent"]), ("deduped", False))
                self.assertEqual(len(receiver.requests), 1)
                self.assertEqual(len(StateStore(self.state).read()), 1)
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()

    def test_lock_wait_outlasts_maximum_configured_send_timeout(self):
        self.assertEqual(LOCK_TIMEOUT_SECONDS, 2 * MAX_SEND_TIMEOUT_SECONDS)
        base = ('[[routes]]\nname = "test"\nrepo = "demo"\nstates = ["done"]\n'
                'url = "https://receiver.invalid/hook"\n')
        self.assertEqual(parse_routes(base + f"timeout_seconds = {MAX_SEND_TIMEOUT_SECONDS}\n")[0]
                         .timeout_seconds, MAX_SEND_TIMEOUT_SECONDS)
        with self.assertRaises(InputError):
            parse_routes(base + f"timeout_seconds = {MAX_SEND_TIMEOUT_SECONDS + 1}\n")

    def test_output_never_contains_event_or_destination_content(self):
        event = EVENT | {
            "repo": "private-repo-sentinel-7c2d",
            "workspace": "private-workspace-sentinel-6a1e",
            "workspace_path": "/private/path-sentinel-4f8b",
            "branch": "private-branch-sentinel-3d9a",
            "head_sha": "b37c" * 10,
            "git_remote": "https://remote-sentinel.invalid/private",
        }

        def assert_private(text):
            self.assert_private(text)
            for marker in (event[key] for key in (
                "repo", "workspace", "workspace_path", "branch", "head_sha", "git_remote"
            )):
                self.assertFalse(marker in text, "event marker disclosed")

        with Receiver(response_body=b"private-event-text-sentinel-2b4c") as receiver:
            self.configure(receiver.url)
            self.routes.write_text(self.routes.read_text().replace(EVENT["repo"], event["repo"]))
            for flags in (("--dry-run",), ("--send",), ("--send",)):
                code, result, err = self.invoke(flags, event)
                self.assertEqual(code, 0)
                text = json.dumps(result) + err
                assert_private(text)
                self.assertFalse("private-event-text-sentinel-2b4c" in text, "body marker disclosed")
            self.assertEqual(len(receiver.requests), 1)
            code, result, err = self.invoke(("--dry-run",), event | {
                "text": "private-event-text-sentinel-2b4c"
            })
            self.assertEqual((code, result), (2, None))
            assert_private(err)
            self.assertFalse("private-event-text-sentinel-2b4c" in err, "event text disclosed")

    def test_held_locks_timeout_before_post_with_path_only_error(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            for suffix, error_path in (
                (".lock", self.state),
                (".breaker.test.lock", self.state.with_name("state.json.breaker")),
                (".breaker.lock", self.state.with_name("state.json.breaker")),
            ):
                with self.subTest(suffix=suffix):
                    lock = self.state.with_name(self.state.name + suffix)
                    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        ticks = itertools.count(0, 0.01)
                        with (
                            patch("hookroute.state.LOCK_TIMEOUT_SECONDS", 0.02),
                            patch("hookroute.state.time.monotonic", side_effect=lambda: next(ticks)),
                            patch("hookroute.state.time.sleep") as sleep,
                        ):
                            code, result, err = self.invoke()
                        self.assertEqual((code, result), (2, None))
                        self.assertEqual(json.loads(err), {"error":
                            f"hookroute: state locked {error_path}"})
                        self.assertTrue(sleep.called)
                        self.assertEqual(len(receiver.requests), 0)
                        self.assertFalse(self.state.exists())
                    finally:
                        os.close(fd)

    def test_unpersistable_state_warns_without_enabling_send(self):
        self.configure("https://receiver.invalid/synthetic-url-marker")
        # Deterministic permission failure, including when tests run as root.
        with patch("hookroute.state.os.access", return_value=False):
            code, result, err = self.invoke(("--dry-run",))
        self.assertEqual((code, result["reason"]), (0, "rule_matched"))
        warning = json.loads(err)["warning"]
        for word in ("dedupe", "cooldown", "hourly cap", "across runs"):
            self.assertIn(word, warning)
        self.assertFalse(self.state.exists())
        original_open = os.open

        def deny_lock(path, *args, **kwargs):
            if str(path).endswith(".lock"):
                raise PermissionError(self.secret)
            return original_open(path, *args, **kwargs)

        with (patch("hookroute.state.os.open", side_effect=deny_lock),
              patch("hookroute.cli.post", side_effect=AssertionError("POST attempted"))):
            code, result, err = self.invoke()
        self.assertEqual((code, result), (2, None))
        lines = [json.loads(line) for line in err.splitlines()]
        self.assertEqual(lines[0], {"warning": warning})
        self.assertIn("error", lines[1])
        self.state = self.root / "cannot-create/state.json"
        with (patch("pathlib.Path.mkdir", side_effect=PermissionError(self.secret)),
              patch("hookroute.cli.post", side_effect=AssertionError("POST attempted"))):
            code, result, err = self.invoke()
        self.assertEqual((code, result), (2, None))
        self.assertEqual(json.loads(err.splitlines()[0]), {"warning": warning})
        self.assertFalse(self.state.parent.exists())

    def test_missing_state_in_writable_directory_does_not_warn(self):
        self.configure("https://receiver.invalid/synthetic-url-marker")
        self.state = self.root / "new/private/state.json"
        code, result, err = self.invoke(("--dry-run",))
        self.assertEqual((code, result["reason"], err), (0, "rule_matched", ""))
        self.assertFalse(self.state.parent.exists())

    def test_sent_but_state_write_fails_twice(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            self.state.write_text("[]")
            self.state.chmod(0o600)
            original = self.state.read_bytes()
            # Even exception details containing private markers must not escape.
            failure = StateError(Path(self.url + " " + self.header_value))
            failure.__cause__ = OSError(self.secret)
            with patch.object(StateStore, "record_sent", side_effect=failure) as record:
                code, result, err = self.invoke()
            self.assertEqual(record.call_count, 2)
            self.assertEqual(code, 4)
            self.assertEqual(result, {
                "rule": "test", "would_send": True, "reason": "sent",
                "sent": True, "http_status": 204, "state_saved": False,
            })
            self.assertEqual(json.loads(err), {
                "error": f"hookroute: could not write state file {self.state}",
            })
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(self.state.read_bytes(), original)

    def test_sent_state_write_retries_once_and_recovers(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            original_record = StateStore.record_sent
            attempts = 0

            def record_with_first_failure(store, event, route, now):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise StateError()
                return original_record(store, event, route, now)

            with patch.object(StateStore, "record_sent", autospec=True,
                              side_effect=record_with_first_failure) as record:
                code, result, err = self.invoke()
            self.assertEqual(record.call_count, 2)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(result, {
                "rule": "test", "would_send": True, "reason": "sent",
                "sent": True, "http_status": 204,
            })
            self.assertEqual(len(StateStore(self.state).read()), 1)
            code, result, err = self.invoke()
            self.assertEqual((code, result["reason"], result["sent"], err),
                             (0, "deduped", False, ""))

    def test_sent_but_breaker_write_fails_never_reports_safe_to_resend(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            replace = os.replace

            def fail_breaker(source, destination):
                if str(destination).endswith(".breaker"):
                    raise OSError(self.secret)
                return replace(source, destination)

            with patch("hookroute.breaker.os.replace", side_effect=fail_breaker):
                code, result, err = self.invoke()
            self.assertEqual(code, 4)
            self.assertEqual((result["sent"], result["reason"], result["state_saved"]),
                             (True, "sent", False))
            self.assertEqual(json.loads(err), {
                "error": f"hookroute: could not write state file {self.state}",
            })
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(len(StateStore(self.state).read()), 1)
            self.assertEqual(len(receiver.requests), 1)

    def test_file_secret_and_custom_header(self):
        secret_file = self.root / "synthetic-secret"
        secret_file.write_text(self.secret + "\n")
        secret_file.chmod(0o600)
        with Receiver(201) as receiver:
            self.configure(receiver.url, 'secret_file = ' + json.dumps(str(secret_file))
                           + '\nsecret_header = "X-Webhook-Key"')
            code, result, err = self.invoke()
            self.assertEqual((code, result["http_status"], err), (0, 201, ""))
            headers = receiver.requests[0][1]
            self.assertTrue(headers.get("X-Webhook-Key") == self.secret, "custom authentication mismatch")
            self.assertFalse("Authorization" in headers)

    def test_no_secret_is_optional(self):
        with Receiver() as receiver:
            self.configure(receiver.url, "")
            code, result, _ = self.invoke()
            self.assertEqual((code, result["sent"]), (0, True))
            self.assertFalse("Authorization" in receiver.requests[0][1])

    def test_http_errors_and_timeout_do_not_record_or_disclose(self):
        for status, delay, expected in ((500, 0, 500), (400, 0, 400), (204, 1.2, None)):
            with self.subTest(status=status, delay=delay), Receiver(
                status, delay=delay, response_body=self.secret.encode()
            ) as receiver:
                self.state = self.root / f"state-{status}-{delay}.json"
                self.configure(receiver.url, 'secret_env = "HOOKROUTE_TEST_SECRET"\ntimeout_seconds = 1')
                with patch.object(StateStore, "record_sent") as record:
                    code, result, err = self.invoke()
                record.assert_not_called()
                self.assertEqual((code, result["sent"], result["reason"], result["http_status"], err),
                                 (3, False, "send_failed", expected, ""))
                self.assertEqual(len(receiver.requests), 1)
                self.assertFalse(self.state.exists())

    def test_transport_exception_details_never_escape(self):
        self.configure("http://127.0.0.1:1/synthetic-url-marker")
        route = parse_routes(self.routes.read_text())[0]
        canonical = parse_event(json.dumps(EVENT))
        detail = self.url + " " + self.header_value
        for exception in (URLError(detail), OSError(detail), ValueError(detail)):
            with patch("hookroute.send.build_opener", side_effect=exception):
                result = post(canonical, route, self.secret)
            self.assertEqual(result, (False, None))
        with patch("hookroute.send.os.open", side_effect=PermissionError(detail)):
            self.configure(self.url, 'secret_file = ' + json.dumps(str(self.root / "synthetic-secret")))
            route = parse_routes(self.routes.read_text())[0]
            try:
                resolve_secret(route)
            except InputError as error:
                self.assert_private(str(error))
                self.assert_private("".join(traceback.format_exception(error)))
            else:
                self.fail("file read failure accepted")

    def test_connection_refused_does_not_record_or_disclose(self):
        # A bound, non-listening socket reserves a local port without accepting.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            self.configure(f"http://127.0.0.1:{reserved.getsockname()[1]}/synthetic-url-marker")
            with patch.object(StateStore, "record_sent") as record:
                code, result, err = self.invoke()
            record.assert_not_called()
            self.assertEqual((code, result["reason"], result["http_status"], err),
                             (3, "send_failed", None, ""))
            self.assertFalse(self.state.exists())

    def test_redirects_are_never_followed(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status), Receiver() as target:
                with Receiver(status, location=target.url) as origin:
                    self.state = self.root / f"state-{status}.json"
                    self.configure(origin.url)
                    code, result, _ = self.invoke()
                    self.assertEqual((code, result["reason"], result["http_status"]),
                                     (3, "send_failed", status))
                    self.assertEqual(len(origin.requests), 1)
                    self.assertEqual(len(target.requests), 0)
                    self.assertFalse(self.state.exists())

    def test_decision_modes_never_resolve_or_connect(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            with (
                patch("hookroute.cli.resolve_secret", side_effect=AssertionError("secret read attempted")),
                patch("socket.create_connection", side_effect=AssertionError("network attempted")),
            ):
                for flags in ((), ("--dry-run",)):
                    code, result, err = self.invoke(flags)
                    self.assertEqual((code, result["sent"], result["reason"], err),
                                     (0, False, "rule_matched", ""))
            self.assertEqual(len(receiver.requests), 0)
            self.assertFalse(self.state.exists())
            self.assertFalse(self.state.with_suffix(".json.lock").exists())

    def test_suppression_and_no_match_never_resolve_or_connect(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            self.invoke()
            original = self.state.read_bytes()
            with patch("hookroute.cli.resolve_secret", side_effect=AssertionError("secret read attempted")):
                for event, expected in (
                    (EVENT, "deduped"),
                    (EVENT | {"head_sha": "b" * 40}, "cooldown"),
                    (EVENT | {"state": "working"}, "no_rule_matched"),
                ):
                    code, result, _ = self.invoke(event=event)
                    self.assertEqual((code, result["sent"], result["reason"]), (0, False, expected))
                self.configure(receiver.url, limits="cooldown_seconds = 0\nmax_per_branch_hour = 1")
                code, result, _ = self.invoke(event=EVENT | {"head_sha": "b" * 40})
                self.assertEqual((code, result["reason"]), (0, "hourly_cap"))
            self.assertEqual(len(receiver.requests), 1)
            self.assertEqual(self.state.read_bytes(), original)

    def test_unavailable_or_invalid_environment_secret(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            for value in (None, "", "has space", "has\nnewline", "has\ttab", "nonascii-\u00e9", "control-\x7f"):
                with self.subTest(case="missing" if value is None else "invalid"):
                    with patch.dict(os.environ):
                        if value is None:
                            os.environ.pop("HOOKROUTE_TEST_SECRET", None)
                        else:
                            os.environ["HOOKROUTE_TEST_SECRET"] = value
                        code, result, err = self.invoke()
                    self.assertEqual((code, result["reason"], result["sent"], err),
                                     (0, "secret_unavailable", False, ""))
            self.assertEqual(len(receiver.requests), 0)
            self.assertFalse(self.state.exists())

    def test_unsafe_secret_files_fail_closed_with_path_only(self):
        file = self.root / "synthetic-secret"
        file.write_text(self.secret)
        file.chmod(0o600)
        symlink = self.root / "link"
        symlink.symlink_to(file)
        fifo = self.root / "fifo"
        os.mkfifo(fifo, 0o600)
        with Receiver() as receiver:
            for path in (file, symlink, self.root, fifo, self.root / "missing"):
                if path == file:
                    file.chmod(0o644)
                self.configure(receiver.url, "secret_file = " + json.dumps(str(path)))
                code, result, err = self.invoke()
                self.assertEqual((code, result), (2, None))
                self.assertEqual(json.loads(err), {"error":
                    f"hookroute: secret file {path} is unreadable or has unsafe permissions"})
            file.chmod(0o600)
            self.configure(receiver.url, "secret_file = " + json.dumps(str(file)))
            real_uid = os.getuid()
            with patch("hookroute.send.os.getuid", return_value=real_uid + 1):
                code, result, err = self.invoke()
            self.assertEqual((code, result), (2, None))
            self.assertTrue(str(file) in err)
            self.assertEqual(len(receiver.requests), 0)
            self.assertFalse(self.state.exists())

    def test_file_size_content_and_safe_exception_text(self):
        file = self.root / "synthetic-secret"
        self.configure("http://127.0.0.1:1/synthetic-url-marker",
                       "secret_file = " + json.dumps(str(file)))
        route = parse_routes(self.routes.read_text())[0]
        for content in ("", self.secret + "\n\n", self.secret + "\r\n", "x" * 4097, "\u00e9", "\x00"):
            file.write_text(content)
            file.chmod(0o600)
            try:
                resolve_secret(route)
            except InputError as error:
                self.assert_private(str(error))
                self.assert_private("".join(traceback.format_exception(error)))
            else:
                self.fail("unsafe secret accepted")
        file.write_text("x" * 4096)
        self.assertTrue(resolve_secret(route) == "x" * 4096, "size boundary rejected")

    def test_route_validation_and_exclusive_flags(self):
        self.configure("https://receiver.invalid/synthetic-url-marker")
        base = self.routes.read_text()
        invalid = [
            base + 'secret_file = "/synthetic-secret"\n',
            base.replace('secret_env = "HOOKROUTE_TEST_SECRET"', 'secret_env = "bad-name"'),
            base.replace('secret_env = "HOOKROUTE_TEST_SECRET"', 'secret_file = "relative"'),
            base.replace("https://", "http://"),
            *[base + f"timeout_seconds = {value}\n" for value in ("0", "31", "true", "1.5", '"10"')],
            base + 'secret_header = "Bad Header"\n',
            base + 'secret_header = "Bad\\r\\nHeader"\n',
            base + 'secret_header = "Content-Type"\n',
        ]
        for source in invalid:
            try:
                parse_routes(source)
            except InputError as error:
                self.assert_private(str(error))
            else:
                self.fail("invalid route accepted")
        for host in ("127.0.0.1", "127.0.0.2", "[::1]", "localhost"):
            parse_routes(base.replace("https://receiver.invalid", "http://" + host))
        code, result, err = self.invoke(("--send", "--dry-run"))
        self.assertEqual((code, result), (2, None))
        self.assertEqual(json.loads(err), {"error": "invalid arguments; see hookroute --help"})

    def test_unusable_state_stops_before_delivery(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            self.state.write_text("invalid")
            self.state.chmod(0o600)
            code, result, _ = self.invoke()
            self.assertEqual((code, result), (2, None))
            self.assertEqual(len(receiver.requests), 0)

    def test_real_cli_entry_point(self):
        with Receiver() as receiver:
            self.configure(receiver.url)
            result = subprocess.run(
                [sys.executable, "-m", "hookroute", "event", "--send",
                 "--routes", str(self.routes), "--state", str(self.state)],
                input=json.dumps(EVENT), text=True, capture_output=True, cwd=ROOT, check=False,
            )
            self.assert_private(result.stdout + result.stderr)
            self.assertEqual((result.returncode, json.loads(result.stdout)["sent"], result.stderr),
                             (0, True, ""))
            self.assertEqual(len(receiver.requests), 1)
