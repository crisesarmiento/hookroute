import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from hookroute.cli import main
from hookroute.core import InputError, decide
from hookroute.parsing import parse_event, parse_routes
from hookroute.state import StateError, StateStore, default_state_path
from tests.test_core import EVENT, route


ROOT = Path(__file__).resolve().parents[1]
NOW = 1800000000


class StateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "private/state.json"
        self.store = StateStore(self.path)
        self.event = parse_event(json.dumps(EVENT | {"head_sha": "a" * 40}))
        self.route = parse_routes(route())[0]

    def decision(self, event=None, route=None, now=NOW):
        return decide(event or self.event, [route or self.route],
                      state_store=self.store, now=now)

    def test_dedupe_tuple_and_expiry_with_injected_clock(self):
        self.store.record_sent(self.event, self.route, NOW)
        self.assertEqual(self.decision(now=NOW + 301).reason, "deduped")
        for changed in (
            replace(self.event, head_sha="b" * 40),
            replace(self.event, branch="other"),
            replace(self.event, repo="other"),
        ):
            with self.subTest(event=changed):
                rule = replace(self.route, repo=changed.repo)
                self.assertTrue(self.decision(changed, rule, NOW + 301).would_send)
        waiting = replace(self.event, state=type(self.event.state).WAITING)
        self.assertTrue(self.decision(waiting, replace(
            self.route, states=frozenset({waiting.state})
        ), NOW + 301).would_send)
        self.assertTrue(self.decision(now=NOW + 86400).would_send)
        self.assertEqual(self.decision(replace(self.event, head_sha="A" * 40)).reason, "deduped")
        self.assertFalse(self.decision().would_send)
        suppressed = decide(self.event, [self.route, replace(self.route, name="fallback")],
                            state_store=self.store, now=NOW + 301)
        self.assertEqual((suppressed.rule, suppressed.reason), ("primary", "deduped"))

    def test_missing_head_degrades_to_cooldown_and_zero_disables_it(self):
        event = replace(self.event, head_sha=None)
        self.store.record_sent(event, self.route, NOW)
        self.assertEqual(self.decision(event, now=NOW + 299).reason, "cooldown")
        self.assertTrue(self.decision(event, now=NOW + 300).would_send)
        self.assertTrue(self.decision(event, replace(self.route, cooldown_seconds=0)).would_send)

    def test_route_cooldown_is_shared_across_branches_not_routes(self):
        self.store.record_sent(self.event, self.route, NOW)
        changed = replace(self.event, branch="other", head_sha="b" * 40)
        decision = self.decision(changed, now=NOW + 1)
        self.assertEqual((decision.reason, decision.would_send), ("cooldown", False))
        self.assertTrue(self.decision(changed, replace(self.route, name="other")).would_send)
        longer = replace(self.route, cooldown_seconds=600)
        self.assertEqual(self.decision(changed, longer, NOW + 599).reason, "cooldown")
        self.assertTrue(self.decision(changed, longer, NOW + 600).would_send)

    def test_rolling_hourly_cap_is_scoped_to_route_repo_branch(self):
        rule = replace(self.route, cooldown_seconds=0, max_per_branch_hour=2)
        self.store.record_sent(self.event, rule, NOW)
        self.store.record_sent(replace(self.event, head_sha="b" * 40), rule, NOW + 10)
        fresh = replace(self.event, head_sha="c" * 40)
        decision = self.decision(fresh, rule, NOW + 3599)
        self.assertEqual((decision.reason, decision.would_send), ("hourly_cap", False))
        self.assertTrue(self.decision(fresh, rule, NOW + 3600).would_send)
        for event, other in (
            (replace(fresh, branch="other"), rule),
            (replace(fresh, repo="other"), replace(rule, repo="other")),
            (fresh, replace(rule, name="other")),
        ):
            self.assertTrue(self.decision(event, other, NOW + 20).would_send)

    def test_restart_in_a_fresh_process(self):
        self.store.record_sent(self.event, self.route, NOW)
        script = """
import json, sys
from hookroute.parsing import parse_event, parse_routes
from hookroute.core import decide
from hookroute.state import StateStore
event, route, path, now = sys.argv[1:]
d = decide(parse_event(event), parse_routes(route), state_store=StateStore(path), now=float(now))
print(json.dumps([d.reason, d.would_send]))
"""
        result = subprocess.run(
            [sys.executable, "-c", script, json.dumps(EVENT | {"head_sha": "a" * 40}),
             route(), str(self.path), str(NOW + 301)],
            capture_output=True, text=True, cwd=ROOT, check=False,
        )
        self.assertEqual((result.returncode, json.loads(result.stdout), result.stderr),
                         (0, ["deduped", False], ""))

    def test_permissions_at_creation_even_with_permissive_umask(self):
        old = os.umask(0)
        try:
            with patch("os.chmod", side_effect=AssertionError("late chmod")), patch(
                "os.fchmod", side_effect=AssertionError("late chmod")
            ):
                self.store.record_sent(self.event, self.route, NOW)
        finally:
            os.umask(old)
        for file, expected in (
            (self.path.parent, 0o700), (self.path, 0o600),
            (self.path.with_name("state.json.lock"), 0o600),
        ):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), expected)
        self.path.chmod(0o644)
        status, out, err = self.invoke()
        self.assertEqual((status, out, json.loads(err)),
                         (2, "", {"error":
                          f"hookroute: state file {self.path} is corrupt or unreadable"}))
        with self.assertRaises(StateError):
            self.store.read()
        with self.assertRaises(StateError):
            self.store.record_sent(self.event, self.route, NOW)

    def test_two_concurrent_writers_lose_no_records(self):
        barrier = threading.Barrier(2)

        def write(branch):
            store = StateStore(self.path)
            barrier.wait(timeout=5)
            for number in range(20):
                store.record_sent(replace(self.event, branch=branch), self.route, NOW + number)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(write, branch) for branch in ("one", "two")]
            for future in futures:
                future.result(timeout=10)
        records = self.store.read()
        self.assertEqual(len(records), 40)
        for branch in ("one", "two"):
            self.assertEqual(sum(record["branch"] == branch for record in records), 20)

    def test_pruning_age_and_count_on_write_only(self):
        self.store.record_sent(self.event, self.route, NOW)
        original = self.store.read()[0]
        # Seed the bound directly to avoid 1000 redundant fsyncs in the test.
        records = [original | {"timestamp": NOW - 86400}]
        records.extend(original | {"timestamp": NOW - number} for number in range(1001))
        self.path.write_text(json.dumps(records), encoding="utf-8")
        before = self.path.read_bytes()
        self.decision()
        self.assertEqual(self.path.read_bytes(), before)
        self.store.record_sent(self.event, self.route, NOW + 1)
        kept = self.store.read()
        self.assertEqual(len(kept), 1000)
        self.assertEqual(min(record["timestamp"] for record in kept), NOW - 998)
        self.store.record_sent(self.event, self.route, NOW + 86401)
        self.assertEqual(len(self.store.read()), 1)

    def invoke(self, event=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(event or EVENT))),
            patch("hookroute.cli.time.time", return_value=NOW + 1),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            status = main(["event", "--dry-run", "--state", str(self.path)])
        return status, out.getvalue(), err.getvalue()

    def test_dry_run_reads_without_any_writes(self):
        self.assertEqual(self.invoke()[0], 0)
        self.assertFalse(self.path.parent.exists())
        public_route = parse_routes((ROOT / "routes.toml").read_text())[0]
        public_event = json.loads((ROOT / "examples/event.json").read_text())
        event = parse_event(json.dumps(public_event))
        self.store.record_sent(event, public_route, NOW)
        before = {file.name: (file.read_bytes(), file.stat().st_mtime_ns)
                  for file in self.path.parent.iterdir()}
        status, out, err = self.invoke(public_event)
        self.assertEqual((status, json.loads(out)["reason"], err), (0, "cooldown", ""))
        after = {file.name: (file.read_bytes(), file.stat().st_mtime_ns)
                 for file in self.path.parent.iterdir()}
        self.assertEqual(before, after)

    def test_persisted_fields_are_allowlisted(self):
        event = replace(self.event, workspace="private-marker", workspace_path="/private-marker",
                        git_remote="https://example.invalid/private-marker")
        self.store.record_sent(event, self.route, NOW)
        text = self.path.read_text()
        for forbidden in ("https://", "private-marker", "workspace_path", "url", "token", "secret"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(set(json.loads(text)[0]),
                         {"route", "repo", "branch", "head_sha", "state", "timestamp"})

    def test_corrupt_unreadable_and_unsafe_state_fail_closed(self):
        self.store.record_sent(self.event, self.route, NOW)
        record = self.store.read()[0]
        for text in (
            "{broken-marker", "null", "{}", "[NaN]", "[1]",
            '{"Authorization": "Bearer fake-token-marker", "token": "fake-secret-marker"}',
            json.dumps([record | {"timestamp": float("inf")}]),
            json.dumps([record | {"timestamp": True}]),
            json.dumps([record | {"url": "https://example.invalid"}]),
            json.dumps([record | {"head_sha": "bad"}]),
            '[{"route":"primary","route":"duplicate"}]',
        ):
            self.path.write_text(text)
            status, out, err = self.invoke()
            self.assertEqual((status, out, json.loads(err)),
                             (2, "", {"error":
                              f"hookroute: state file {self.path} is corrupt or unreadable"}))
            self.assertNotIn("marker", err)
            self.assertNotIn("Authorization", err)
            self.assertNotIn("Bearer", err)
            with self.assertRaises(StateError):
                self.store.record_sent(self.event, self.route, NOW)
            self.assertEqual(self.path.read_text(), text)
        with patch("hookroute.state.os.open", side_effect=PermissionError("private-error-marker")):
            status, out, err = self.invoke()
            self.assertEqual((status, out, json.loads(err)),
                             (2, "", {"error":
                              f"hookroute: state file {self.path} is corrupt or unreadable"}))
            self.assertNotIn("private-error-marker", err)
        self.path.unlink()
        self.path.symlink_to(self.path.parent / "absent")
        with self.assertRaises(StateError):
            self.store.read()

    def test_failed_atomic_replace_preserves_old_state_and_cleans_temp(self):
        self.store.record_sent(self.event, self.route, NOW)
        before = self.path.read_bytes()
        with patch("hookroute.state.os.replace", side_effect=OSError):
            with self.assertRaises(StateError):
                self.store.record_sent(self.event, self.route, NOW + 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(file.name for file in self.path.parent.iterdir()),
                         ["state.json", "state.json.lock"])

    def test_default_paths_and_secret_path_rejection(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": "/custom-state"}):
            self.assertEqual(default_state_path(), Path("/custom-state/hookroute/state.json"))
        with patch.dict(os.environ, {"XDG_STATE_HOME": ""}), patch(
            "pathlib.Path.home", return_value=Path("/home/demo")
        ):
            self.assertEqual(default_state_path(), Path("/home/demo/.local/state/hookroute/state.json"))
        for path in (".env.test", "auth.json", "service.json", "/home/demo/.ssh/state"):
            with self.assertRaises(StateError):
                StateStore(path)

    def test_route_limit_validation(self):
        self.assertEqual((self.route.cooldown_seconds, self.route.max_per_branch_hour), (300, 6))
        for field, invalid in (
            ("cooldown_seconds", (-1, True, 0.5, "5")),
            ("max_per_branch_hour", (0, -1, True, 0.5, "5")),
        ):
            for value in invalid:
                with self.subTest(field=field, value=value), self.assertRaises(InputError):
                    replace(self.route, **{field: value})
            for value in ("true", "-1", "0.5", '"5"'):
                with self.assertRaises(InputError):
                    parse_routes(route() + f"{field} = {value}\n")
        parsed = parse_routes(route() + "cooldown_seconds = 0\nmax_per_branch_hour = 1\n")[0]
        self.assertEqual((parsed.cooldown_seconds, parsed.max_per_branch_hour), (0, 1))
