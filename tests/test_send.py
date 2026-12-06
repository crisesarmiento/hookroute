"""Delivery tests use disposable loopback receivers and synthetic markers only."""

import contextlib
import io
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
from hookroute.core import InputError
from hookroute.parsing import parse_event, parse_routes
from hookroute.send import post, resolve_secret
from hookroute.state import StateError, StateStore


ROOT = Path(__file__).resolve().parents[1]
EVENT = json.loads((ROOT / "examples/event.json").read_text())
EVENT["head_sha"] = "a" * 40


class Receiver:
    def __init__(self, status=204, location=None, delay=0, response_body=b""):
        self.requests = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                receiver.requests.append((self.path, dict(self.headers), json.loads(body)))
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
