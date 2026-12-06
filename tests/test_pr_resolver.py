import contextlib
from dataclasses import replace
from functools import partial
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from hookroute.cli import main
from hookroute.parsing import parse_event
from hookroute.pr_resolver import resolve_pr_open


ROOT = Path(__file__).resolve().parents[1]


class PRResolverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.calls = self.root / "calls.json"
        self.state = self.root / "state.json"
        self.routes = self.root / "routes.toml"
        self.route_text = (
            '[[routes]]\nname = "demo-pr"\nrepo = "demo"\nstates = ["done"]\n'
            'pr_open = true\nurl = "https://example.invalid/hook"\n'
        )
        self.routes.write_text(self.route_text)
        self.event = json.loads((ROOT / "examples/event.json").read_text())
        self.event.pop("pr_open")
        self.event["workspace_path"] = str(self.workspace)
        self.event["head_sha"] = "a" * 40
        environment = patch.dict(os.environ, {"PATH": str(self.bin)})
        environment.start()
        self.addCleanup(environment.stop)
        self.fake("print('[]')")

    def fake(self, body):
        executable = self.bin / "gh"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            f"with open({str(self.calls)!r}, 'w') as file:\n"
            "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
            "               'prompt': os.environ.get('GH_PROMPT_DISABLED')}, file)\n"
            + body + "\n"
        )
        executable.chmod(0o700)

    def invoke(self, *, check=True, event=None, mode="--dry-run"):
        argv = ["event", mode, "--routes", str(self.routes), "--state", str(self.state)]
        if check:
            argv.append("--check-pr")
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(self.event if event is None else event))),
            patch("socket.socket", side_effect=AssertionError("unexpected network")),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = main(argv)
        return status, stdout.getvalue(), stderr.getvalue()

    def assert_decision(self, result, would_send, reason):
        status, out, err = result
        self.assertEqual(status, 0)
        self.assertTrue(err == "", "unexpected stderr")
        decision = json.loads(out)
        self.assertEqual((decision["would_send"], decision["reason"]), (would_send, reason))
        self.assertFalse(decision["sent"])

    def test_exact_command_cwd_prompt_and_boolean_results(self):
        for output, expected in (("[]", False), ('[{"number":1}]', True)):
            for required in (False, True):
                with self.subTest(open=expected, required=required):
                    self.fake(f"print({output!r})")
                    self.routes.write_text(self.route_text.replace(
                        "pr_open = true", f"pr_open = {str(required).lower()}"
                    ))
                    with (
                        patch.object(subprocess.Popen, "communicate", autospec=True,
                                     side_effect=subprocess.Popen.communicate) as communicate,
                        patch("hookroute.pr_resolver.subprocess.Popen",
                              wraps=subprocess.Popen) as spawn,
                    ):
                        self.assert_decision(
                            self.invoke(), expected == required,
                            "rule_matched" if expected == required else "no_rule_matched",
                        )
                    self.assertEqual(communicate.call_args.kwargs["timeout"], 10)
                    self.assertTrue(spawn.call_args.kwargs["start_new_session"])
                    self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)
                    self.assertEqual(spawn.call_args.kwargs["stderr"], subprocess.DEVNULL)
                    self.assertEqual(json.loads(self.calls.read_text()), {
                        "argv": ["pr", "list", "--head", self.event["branch"], "--state",
                                 "open", "--json", "number", "--limit", "1"],
                        "cwd": str(self.workspace), "prompt": "1",
                    })

    def test_missing_binary_nonzero_and_invalid_json_are_unknown(self):
        for body in ("sys.exit(1)", "print('bad json')", "print('{}')",
                     "print('null')", "print('true')", "print('1')",
                     "sys.stdout.buffer.write(b'\\xff')"):
            with self.subTest(body=body):
                self.fake(body)
                self.assert_decision(self.invoke(), False, "pr_open_unknown")
        (self.bin / "gh").unlink()
        self.assert_decision(self.invoke(), False, "pr_open_unknown")

    def test_hanging_child_times_out_without_disclosure(self):
        marker = uuid.uuid4().hex
        self.fake(f"print({marker!r}, flush=True)\n"
                  f"print({marker!r}, file=sys.stderr, flush=True)\ntime.sleep(60)")
        start = time.monotonic()
        with patch("hookroute.cli.resolve_pr_open", partial(resolve_pr_open, timeout=0.2)):
            result = self.invoke()
        self.assertLess(time.monotonic() - start, 5)
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")
        self.assertTrue(self.calls.exists())

    def test_hanging_grandchild_times_out_without_disclosure(self):
        for parent_exits in (False, True):
            with self.subTest(parent_exits=parent_exits):
                marker = uuid.uuid4().hex
                pid_file = self.root / "grandchild.pid"
                child_code = (
                    "import os, sys, time\n"
                    f"print({marker!r}, flush=True)\n"
                    f"print({marker!r}, file=sys.stderr, flush=True)\n"
                    f"with open({str(pid_file)!r}, 'w') as file:\n"
                    "    file.write(str(os.getpid()) + ' ' + str(os.getpgrp()))\n"
                    "time.sleep(3)\n"
                )
                self.fake(
                    "import subprocess\n"
                    f"subprocess.Popen([sys.executable, '-c', "
                    f"{child_code!r}])\n"
                    + ("sys.exit(0)" if parent_exits else "time.sleep(3)")
                )
                result = (None, "", "")
                error_text = ""
                group_pid = None
                start = time.monotonic()
                try:
                    with patch("hookroute.cli.resolve_pr_open",
                               partial(resolve_pr_open, timeout=0.2)), patch(
                        "hookroute.pr_resolver.os.killpg", wraps=os.killpg
                    ) as kill_group:
                        try:
                            result = self.invoke()
                        except Exception as error:
                            error_text = str(error)
                    elapsed = time.monotonic() - start
                finally:
                    # Also clean up when the resolver or an assertion fails.
                    if pid_file.exists():
                        try:
                            child_pid, group_pid = map(int, pid_file.read_text().split())
                            os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        pid_file.unlink()
                self.assert_private(marker, result + (error_text,))
                self.assertTrue(error_text == "", "resolver raised an exception")
                self.assertTrue(elapsed < 1.5, "grandchild exceeded timeout budget")
                self.assert_decision(result, False, "pr_open_unknown")
                self.assertIsNotNone(group_pid, "grandchild did not record its process group")
                self.assertNotEqual(group_pid, os.getpgrp())
                kill_group.assert_called_once_with(group_pid, signal.SIGKILL)

    def test_timeout_group_exit_race_is_unknown_without_disclosure(self):
        marker = uuid.uuid4().hex
        with (
            patch("hookroute.pr_resolver.subprocess.Popen") as spawn,
            patch("hookroute.pr_resolver.os.killpg",
                  side_effect=ProcessLookupError(marker)) as kill_group,
        ):
            process = spawn.return_value
            process.pid = 12345
            process.communicate.side_effect = subprocess.TimeoutExpired(
                ["gh"], 0.2, output=marker, stderr=marker
            )
            result = self.invoke()
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")
        kill_group.assert_called_once_with(process.pid, signal.SIGKILL)

    def test_group_signal_error_uses_bounded_kill_fallback_without_disclosure(self):
        marker = uuid.uuid4().hex
        self.fake(f"print({marker!r}, flush=True)\n"
                  f"print({marker!r}, file=sys.stderr, flush=True)\ntime.sleep(3)")
        start = time.monotonic()
        with (
            patch("hookroute.cli.resolve_pr_open", partial(resolve_pr_open, timeout=0.2)),
            patch("hookroute.pr_resolver.os.killpg", side_effect=OSError(marker)),
        ):
            result = self.invoke()
        self.assertTrue(time.monotonic() - start < 1.5, "cleanup exceeded timeout budget")
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")

    def test_cleanup_waits_remain_bounded_even_after_kill(self):
        marker = uuid.uuid4().hex
        with (
            patch("hookroute.pr_resolver.subprocess.Popen") as spawn,
            patch("hookroute.pr_resolver.os.killpg", side_effect=OSError(marker)),
        ):
            process = spawn.return_value
            process.communicate.side_effect = subprocess.TimeoutExpired(
                ["gh"], 0.2, output=marker, stderr=marker
            )
            process.wait.side_effect = subprocess.TimeoutExpired(["gh"], 0.2)
            process.kill.side_effect = OSError(marker)
            result = self.invoke()
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")
        self.assertEqual(process.wait.call_count, 2)
        for call in process.wait.call_args_list:
            self.assertEqual(call.args, ())
            self.assertEqual(call.kwargs, {"timeout": 0.2})
        process.kill.assert_called_once_with()
        process.stdout.close.assert_called_once_with()
        process.__exit__.assert_not_called()

    def test_privacy_assertion_messages_do_not_disclose_output(self):
        marker = uuid.uuid4().hex
        with self.assertRaises(AssertionError) as failure:
            self.assert_private(marker, (0, marker, ""))
        self.assertTrue(marker not in str(failure.exception), "assertion disclosure")

    def test_invalid_branch_and_missing_workspace_never_spawn(self):
        canonical = parse_event(json.dumps(self.event))
        for branch in ("--foo", "-foo", "has space", "has\nnewline", "owner:branch", ""):
            # A newline/empty branch is rejected by event parsing already; test the
            # resolver guard too, without changing the core's validation contract.
            event = replace(canonical, branch="placeholder")
            object.__setattr__(event, "branch", branch)
            with self.subTest(branch=branch), patch("subprocess.Popen") as spawn:
                self.assertIsNone(resolve_pr_open(event))
                spawn.assert_not_called()
        for path in (self.workspace / "missing", self.routes):
            with patch("subprocess.Popen") as spawn:
                self.assert_decision(
                    self.invoke(event=self.event | {"workspace_path": str(path)}),
                    False, "pr_open_unknown",
                )
                spawn.assert_not_called()
        for branch in ("--foo", "has space", "has\nnewline"):
            with patch("subprocess.Popen") as spawn:
                status, out, err = self.invoke(event=self.event | {"branch": branch})
                if "\n" in branch:
                    self.assertEqual((status, out), (2, ""))
                else:
                    self.assert_decision((status, out, err), False, "pr_open_unknown")
                self.assertNotIn("Traceback", out + err)
                spawn.assert_not_called()

    def test_allowed_branch_characters(self):
        event = parse_event(json.dumps(self.event | {"branch": "feature/A-z_1.2/@+test"}))
        self.assertIs(resolve_pr_open(event), False)
        self.assertEqual(json.loads(self.calls.read_text())["argv"][3], event.branch)

    def test_lazy_no_flag_event_precedence_and_unneeded_routes(self):
        self.fake("sys.exit('must not run')")
        with patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")):
            self.assert_decision(self.invoke(check=False), False, "pr_open_unknown")
            for value in (True, False):
                self.assert_decision(
                    self.invoke(event=self.event | {"pr_open": value}), value,
                    "rule_matched" if value else "no_rule_matched",
                )
            for selector in (
                'repo = "other"', 'workspace = "other"', 'folder = "/other"',
                'git_remote = "other"',
            ):
                self.routes.write_text(self.route_text.replace('repo = "demo"', selector))
                self.assert_decision(self.invoke(), False, "no_rule_matched")
            self.routes.write_text(self.route_text.replace('["done"]', '["waiting"]'))
            self.assert_decision(self.invoke(), False, "no_rule_matched")
            self.routes.write_text(self.route_text.replace("pr_open = true\n", ""))
            self.assert_decision(self.invoke(), True, "rule_matched")
        self.assertFalse(self.calls.exists())

    def test_one_lookup_across_routes_even_when_unknown(self):
        self.routes.write_text(self.route_text + self.route_text.replace(
            '"demo-pr"', '"second"'
        ).replace("pr_open = true", "pr_open = false"))
        for body, reason in (("print('[]')", "rule_matched"),
                             ("sys.exit(1)", "pr_open_unknown")):
            self.fake(body)
            with patch("hookroute.pr_resolver.subprocess.Popen", wraps=subprocess.Popen) as spawn:
                self.assert_decision(self.invoke(), reason == "rule_matched", reason)
                self.assertEqual(spawn.call_count, 1)

    def assert_private(self, marker, result):
        # Boolean assertions deliberately avoid including the marker or captured
        # child/exception contents in unittest's failure messages.
        self.assertTrue(all(marker not in text for text in result[1:]), "output disclosure")
        for file in (self.state, Path(str(self.state) + ".breaker")):
            if file.exists():
                self.assertTrue(marker not in file.read_text(), "state disclosure")

    def test_child_output_and_exception_details_never_escape(self):
        marker = "https://example.invalid/" + uuid.uuid4().hex
        for body, expected in (
            (f"print({marker!r})\nprint({marker!r}, file=sys.stderr)\nsys.exit(1)", False),
            (f"print({marker!r})", False),
            (f"print('[]')\nprint({marker!r}, file=sys.stderr)", False),
            (f"print('[{{\"number\":1}}]')\nprint({marker!r}, file=sys.stderr)", True),
        ):
            self.fake(body)
            result = self.invoke()
            self.assert_private(marker, result)
            self.assertEqual(result[0], 0)
            self.assertEqual(json.loads(result[1])["would_send"], expected)
        for error in (OSError(marker), subprocess.TimeoutExpired(
            ["gh"], 10, output=marker, stderr=marker
        )):
            with patch("hookroute.pr_resolver.subprocess.Popen", side_effect=error):
                result = self.invoke()
            self.assert_private(marker, result)
            self.assert_decision(result, False, "pr_open_unknown")

    def test_lookup_not_persisted_and_dedupe_still_applies(self):
        self.fake("print('[{\"number\":1}]')")
        with patch("hookroute.cli.post", return_value=(True, 200)):
            status, out, err = self.invoke(mode="--send")
        self.assertEqual((status, json.loads(out)["reason"], err), (0, "sent", ""))
        files = (self.state, Path(str(self.state) + ".breaker"))
        before = [file.read_bytes() for file in files]
        record = json.loads(before[0])
        self.assertTrue("pr_open" not in json.dumps(record))
        self.assertTrue("pr_open" not in before[1].decode())
        self.assert_decision(self.invoke(), False, "deduped")
        marker = uuid.uuid4().hex
        self.fake(f"print({marker!r})\nprint({marker!r}, file=sys.stderr)\nsys.exit(1)")
        result = self.invoke()
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")
        self.assertEqual([file.read_bytes() for file in files], before)
        self.fake(f"print({marker!r}, flush=True)\ntime.sleep(60)")
        with patch("hookroute.cli.resolve_pr_open", partial(resolve_pr_open, timeout=0.2)):
            result = self.invoke()
        self.assert_private(marker, result)
        self.assert_decision(result, False, "pr_open_unknown")
        self.assertEqual([file.read_bytes() for file in files], before)

    def test_status_never_invokes_gh(self):
        with (
            patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main([
                "status", "--routes", str(self.routes), "--state", str(self.state)
            ]), 0)
        self.assertFalse(self.calls.exists())
