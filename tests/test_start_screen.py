import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from hookroute.cli import main
from hookroute.core import Decision, InputError, decide, is_start_screen
from hookroute.parsing import parse_event, parse_routes


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/start_screen"
EVENT = json.loads((ROOT / "examples/event.json").read_text(encoding="utf-8"))


def capture(kind):
    return (FIXTURES / f"codex-0.172.0-{kind}.txt").read_text(encoding="utf-8")


def event(**fields):
    return parse_event(json.dumps(EVENT | fields))


class StartScreenTests(unittest.TestCase):
    def test_real_captures_distinguish_start_from_reply_and_question(self):
        for kind, expected in (("start-1", True), ("start-2", True),
                               ("reply", False), ("question", False)):
            with self.subTest(kind=kind):
                self.assertIs(is_start_screen(capture(kind)), expected)

    def test_missing_empty_and_ansi_only_are_unknown(self):
        self.assertIsNone(event().tail)
        self.assertIsNone(event(tail=None).tail)
        for tail in (None, "", " \t\r\n", " \x1b[32m\x1b[0m\n\x1b]0;terminal\x07"):
            with self.subTest(tail=tail):
                self.assertIsNone(is_start_screen(tail))

    def test_start_screen_ignores_ansi_and_blank_lines(self):
        lines = capture("start-1").splitlines()
        decorated = "\r\n \t \r\n".join(f"\x1b[36m{line}\x1b[0m" for line in lines)
        self.assertIs(is_start_screen(f"\n\x1b]0;terminal\x1b\\{decorated}\r\n"), True)

    def test_accepts_both_absolute_and_tilde_paths(self):
        for path in ("/work/demo/feature", "~/Projects/demo"):
            with self.subTest(path=path):
                tail = capture("start-1").replace("[REDACTED_PATH]", path)
                self.assertIs(is_start_screen(tail), True)

    def test_unrecognized_or_incomplete_content_is_not_suppressed(self):
        tail = capture("start-1")
        lines = tail.splitlines()
        variants = {
            "different version": tail.replace("0.172.0", "0.173.0"),
            "missing banner": "\n".join(lines[1:]),
            "missing footer": "\n".join(lines[:-1]),
            "missing logo row": "\n".join(lines[:3] + lines[4:]),
            "unexpected extra row": "\n".join(lines[:3] + [lines[3]] + lines[3:]),
            "bare prompt": lines[-3],
            "changed prompt": tail.replace("Ask Codex to do anything", "Continue?"),
            "extra text above prompt": "\n".join(lines[:-3] + ["Still running"] + lines[-3:]),
            "extra text after footer": tail + "\nStill running\n",
            "changed model": tail.replace("GPT-6.2-Sol default", "GPT-6.2-Sol high"),
            "changed permissions": tail.replace("YOLO mode", "default"),
            "mismatched paths": tail.replace("[REDACTED_PATH]", "/work/demo", 1),
            "incomplete escape": tail + "\x1b[",
        }
        for description, variant in variants.items():
            with self.subTest(variant=description):
                self.assertIs(is_start_screen(variant), False)

    def test_parse_tail_truncates_utf8_suffix_without_splitting_codepoints(self):
        exact = "é" * 4096
        self.assertEqual(event(tail=exact).tail, exact)
        self.assertEqual(event(tail="discard me" + exact).tail, exact)
        kept = "x" + "é" * 4095
        parsed = event(tail="discard me🙂" + kept).tail
        self.assertEqual(parsed, kept)
        self.assertEqual(len(parsed.encode("utf-8")), 8191)

    def test_parse_tail_rejects_non_text_with_static_input_error(self):
        for invalid in (23, False, ["synthetic-tail-sentinel"], {"bad": 0}, "\ud800"):
            with (
                self.subTest(input_type=type(invalid).__name__),
                self.assertRaisesRegex(InputError, "^event tail must be UTF-8 text$"),
            ):
                event(tail=invalid)

    def test_event_construction_enforces_tail_invariant_without_parsing(self):
        original = event()
        kept = "x" + "é" * 4095
        self.assertEqual(replace(original, tail="discard me🙂" + kept).tail, kept)
        for invalid in (23, "\ud800"):
            with (
                self.subTest(input_type=type(invalid).__name__),
                self.assertRaisesRegex(InputError, "^event tail must be UTF-8 text$"),
            ):
                replace(original, tail=invalid)

    def test_route_decision_filters_only_done_after_full_match_and_before_history(self):
        first, second = parse_routes("""
[[routes]]
name = "first"
repo = "demo"
pr_open = true
states = ["done", "waiting", "blocked", "working"]
url = "https://example.invalid/hook"

[[routes]]
name = "second"
repo = "demo"
states = ["done"]
url = "https://example.invalid/hook"
""")
        tail = capture("start-1")
        history = Mock()
        history.reason.return_value = "deduped"
        self.assertEqual(
            decide(event(tail=tail), (first, second), state_store=history, now=1),
            Decision("first", False, "start_screen"),
        )
        history.reason.assert_not_called()
        self.assertEqual(decide(event(pr_open=False, tail=tail), (first, second)),
                         Decision("second", False, "start_screen"))
        self.assertEqual(decide(event(pr_open=None, tail=tail), (first,)),
                         Decision(None, False, "pr_open_unknown"))
        self.assertEqual(decide(event(repo="different", tail=tail), (first, second)),
                         Decision(None, False, "no_rule_matched"))
        for state in ("waiting", "blocked", "working"):
            with self.subTest(state=state):
                self.assertEqual(decide(event(state=state, tail=tail), (first,)),
                                 Decision("first", True, "rule_matched"))
        for allowed in (event(), event(tail=capture("reply")), event(tail=" \x1b[0m")):
            self.assertEqual(decide(allowed, (first,), state_store=history, now=1),
                             Decision("first", False, "deduped"))


class StartScreenCLITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state.json"

    def invoke(self, **fields):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(EVENT | fields))),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(["event", "--send", "--state", str(self.state),
                         "--routes", str(ROOT / "routes.toml")])
        return code, out.getvalue(), err.getvalue()

    def test_start_screen_precedes_breaker_and_does_not_send_or_write_state(self):
        sentinel = "synthetic-tail-sentinel"
        tail = capture("start-1").replace("[REDACTED_PATH]", f"/work/{sentinel}")
        with (
            patch("hookroute.cli.BreakerStore.reason", return_value="circuit_open") as breaker,
            patch("hookroute.cli.resolve_secret") as resolve,
            patch("hookroute.cli.post") as post,
        ):
            code, out, err = self.invoke(tail=tail)
        self.assertFalse(sentinel in out + err, "tail marker disclosed")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {
            "rule": "demo-pr", "would_send": False, "reason": "start_screen",
            "sent": False, "http_status": None,
        })
        breaker.assert_not_called()
        resolve.assert_not_called()
        post.assert_not_called()
        self.assertEqual(list(self.state.parent.iterdir()), [])

    def test_tail_never_reaches_cli_output_state_or_post_body(self):
        sentinel = "synthetic-tail-sentinel"
        self.assertFalse(sentinel in repr(event(tail=sentinel)), "tail marker disclosed")
        with patch("hookroute.send.build_opener") as build_opener:
            send = build_opener.return_value.open
            send.return_value.__enter__.return_value.status = 204
            code, out, err = self.invoke(tail=sentinel)
            self.assertFalse(sentinel in out + err, "tail marker disclosed")
            self.assertEqual((code, json.loads(out)["reason"], err), (0, "sent", ""))
            send.assert_called_once()
            body = send.call_args.args[0].data.decode("utf-8")
            self.assertFalse(sentinel in body, "tail marker disclosed in POST")
            self.assertNotIn("tail", json.loads(body))
            for path in (self.state, self.state.with_suffix(".json.breaker")):
                saved = path.read_text(encoding="utf-8")
                self.assertFalse(sentinel in saved, "tail marker disclosed in state")
                self.assertNotIn('"tail"', saved)
            for invalid in ([sentinel], sentinel + "\ud800"):
                with self.subTest(input_type=type(invalid).__name__):
                    code, out, err = self.invoke(tail=invalid)
                    self.assertFalse(sentinel in out + err, "invalid tail marker disclosed")
                    self.assertEqual((code, out, json.loads(err)),
                                     (2, "", {"error": "event tail must be UTF-8 text"}))
            send.assert_called_once()
