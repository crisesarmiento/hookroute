"""Bitbucket Cloud PR-lookup tests: mocked HTTP, synthetic tokens, no network."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
import uuid

from hookroute.cli import main
from hookroute.parsing import InputError, parse_event, parse_routes
from hookroute.pr_resolver import resolve_pr_open
from hookroute.http_utils import NoRedirect


ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feature/demo"
API_URL = (
    "https://api.bitbucket.org/2.0/repositories/example-workspace/example-repo"
    "/pullrequests?pagelen=100&q=state%3D%22OPEN%22%20AND%20"
    "source.branch.name%3D%22feature%2Fdemo%22"
)
NEXT_PAGE = "https://api.bitbucket.org/2.0/repositories/example-workspace/example-repo/pullrequests?pagelen=100&page=2"


def _pr_item(**overrides):
    item = {
        "state": "OPEN",
        "draft": False,
        "source": {
            "branch": {"name": BRANCH},
            "repository": {"full_name": "example-workspace/example-repo"},
        },
    }
    item.update(overrides)
    return item


def _body(*items, **page):
    return json.dumps({"values": list(items), **page}).encode()


class _FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self, amount=None):
        return self._body if amount is None else self._body[:amount]

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeHTTP:
    """Canned Bitbucket Cloud responses; records requests, never a network."""

    def __init__(self, *, status=200, body=b'{"values": []}', error=None):
        self.requests = []
        self.handlers = []
        self.status = status
        self.body = body
        self.error = error

    def opener(self, *handlers):
        self.handlers.append(handlers)
        fake = self

        class _Opener:
            def open(self, request, timeout=None):
                fake.requests.append({
                    "url": request.full_url,
                    "headers": dict(request.header_items()),
                    "method": request.get_method(),
                    "timeout": timeout,
                })
                if fake.error is not None:
                    raise fake.error
                return _FakeResponse(fake.status, fake.body)

        return _Opener()


class BitbucketPRResolverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.token_path = self.home / ".config/hookroute/bitbucket-token"
        self.token_path.parent.mkdir(parents=True)
        self.token = "synthetic-token-" + uuid.uuid4().hex
        self.token_path.write_text(self.token)
        self.token_path.chmod(0o600)
        self.calls = self.root / "gh-calls.json"
        self.state = self.root / "state.json"
        self.routes = self.root / "routes.toml"
        self.route_text = (
            '[[routes]]\nname = "demo-pr"\nrepo = "demo"\nstates = ["done"]\n'
            'pr_open = true\nurl = "https://example.invalid/hook"\n'
        )
        self.routes.write_text(self.route_text)
        self.event = json.loads((ROOT / "examples/event.json").read_text())
        self.event.pop("pr_open", None)
        self.event["workspace_path"] = str(self.workspace)
        self.event["head_sha"] = "a" * 40
        self.event["git_remote"] = "https://bitbucket.org/example-workspace/example-repo"
        environment = patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin)})
        environment.start()
        self.addCleanup(environment.stop)
        # The default fake gh records its invocation and fails; tests that
        # expect the gh path replace its body.
        self.fake_gh("sys.exit(1)")

    def fake_gh(self, body):
        executable = self.bin / "gh"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(self.calls)!r}, 'w') as file:\n"
            "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
            "               'prompt': os.environ.get('GH_PROMPT_DISABLED')}, file)\n"
            + body + "\n"
        )
        executable.chmod(0o700)

    def fake_http(self, **kwargs):
        fake = _FakeHTTP(**kwargs)
        patcher = patch("hookroute.pr_resolver.build_opener", side_effect=fake.opener)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def canonical(self, event=None):
        return parse_event(json.dumps(self.event if event is None else event))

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

    def _prepare_token(self, kind, content=None, mode=0o600):
        if self.token_path.is_symlink() or self.token_path.exists():
            if self.token_path.is_dir() and not self.token_path.is_symlink():
                self.token_path.rmdir()
            else:
                self.token_path.unlink()
        if kind == "missing":
            return
        if kind == "directory":
            self.token_path.mkdir(mode=0o700)
            return
        if kind == "symlink":
            target = self.root / "token-target"
            target.write_text(content or "synthetic-token")
            target.chmod(0o600)
            self.token_path.symlink_to(target)
            return
        self.token_path.write_text(content)
        self.token_path.chmod(mode)

    def test_bitbucket_remote_forms_detect_provider_and_build_url(self):
        remotes = (
            "https://bitbucket.org/example-workspace/example-repo",
            "https://bitbucket.org/example-workspace/example-repo.git",
            "https://bitbucket.org/example-workspace/example-repo/",
            "https://bitbucket.org/example-workspace/example-repo.git/",
            "https://synthetic-user@bitbucket.org/example-workspace/example-repo",
            "https://synthetic-user@bitbucket.org/example-workspace/example-repo.git",
            "https://synthetic-user:synthetic-password@bitbucket.org/example-workspace/example-repo",
            "ssh://git@bitbucket.org/example-workspace/example-repo",
            "ssh://git@bitbucket.org/example-workspace/example-repo.git",
            "ssh://git@bitbucket.org:22/example-workspace/example-repo",
            "git@bitbucket.org:example-workspace/example-repo",
            "git@bitbucket.org:example-workspace/example-repo.git",
            "git@bitbucket.org:example-workspace/example-repo/",
            "https://BITBUCKET.ORG/example-workspace/example-repo",
            "ssh://git@BitBucket.ORG/example-workspace/example-repo",
            "git@BitBucket.org:example-workspace/example-repo",
        )
        for remote in remotes:
            with self.subTest(remote=remote):
                fake = self.fake_http(body=_body(_pr_item()))
                self.assertIs(
                    resolve_pr_open(self.canonical(self.event | {"git_remote": remote})), True)
                self.assertEqual(len(fake.requests), 1)
                self.assertEqual(fake.requests[0]["url"], API_URL)
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")
        # Segment case is preserved into the URL, never normalized away.
        fake = self.fake_http(body=_body(_pr_item()))
        remote = "https://bitbucket.org/Example-Workspace/Example-Repo"
        self.assertIs(
            resolve_pr_open(self.canonical(self.event | {"git_remote": remote})), True)
        self.assertEqual(fake.requests[0]["url"], API_URL.replace(
            "example-workspace", "Example-Workspace").replace(
            "example-repo", "Example-Repo"))
        self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_bitbucket_remote_without_two_valid_segments_is_unknown(self):
        # The host is bitbucket.org, so gh is never tried as a fallback.
        remotes = (
            "https://bitbucket.org",
            "https://bitbucket.org/",
            "https://bitbucket.org/example-workspace",
            "https://bitbucket.org/example-workspace/example-repo/extra",
            "git@bitbucket.org:example-workspace",
            "git@bitbucket.org:example-workspace/example-repo/extra",
            "git@bitbucket.org:./example-repo",
            "git@bitbucket.org:../example-repo",
            "git@bitbucket.org:.git",
            "git@bitbucket.org:example-workspace/.git",
            "git@bitbucket.org:" + "a" * 101 + "/example-repo",
            "git@bitbucket.org:example%2Fworkspace/example-repo",
        )
        for remote in remotes:
            with self.subTest(remote=remote):
                fake = self.fake_http(body=_body(_pr_item()))
                self.assertIsNone(
                    resolve_pr_open(self.canonical(self.event | {"git_remote": remote})))
                self.assertEqual(fake.requests, [])
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_omitted_provider_with_other_hosts_keeps_the_gh_path(self):
        self.fake_gh("print('[{\"number\":1}]')")
        for remote in (
            None,
            "git@example.invalid:team/demo.git",
            "https://github.com/team/demo.git",
            "git@bb-alias:example-workspace/example-repo",
        ):
            with self.subTest(remote=remote):
                event = dict(self.event)
                if remote is None:
                    event.pop("git_remote")
                else:
                    event["git_remote"] = remote
                with (
                    patch("hookroute.pr_resolver.build_opener",
                          side_effect=AssertionError("unexpected HTTP")),
                    patch.object(subprocess.Popen, "communicate", autospec=True,
                                 side_effect=subprocess.Popen.communicate) as communicate,
                ):
                    status, out, err = self.invoke(event=event)
                self.assertEqual((status, err), (0, ""))
                decision = json.loads(out)
                self.assertEqual((decision["would_send"], decision["reason"]),
                                 (True, "rule_matched"))
                self.assertEqual(communicate.call_args.kwargs["timeout"], 10)
                self.assertEqual(json.loads(self.calls.read_text()), {
                    "argv": ["pr", "list", "--head", BRANCH, "--state", "open",
                             "--json", "number", "--limit", "1"],
                    "cwd": str(self.workspace), "prompt": "1",
                })
                self.calls.unlink()

    def test_forced_github_with_bitbucket_remote_runs_gh_without_http(self):
        self.routes.write_text(self.route_text + 'pr_provider = "github"\n')
        self.fake_gh("print('[{\"number\":1}]')")
        with patch("hookroute.pr_resolver.build_opener",
                   side_effect=AssertionError("unexpected HTTP")):
            status, out, err = self.invoke()
        self.assertEqual((status, err), (0, ""))
        decision = json.loads(out)
        self.assertEqual((decision["would_send"], decision["reason"]), (True, "rule_matched"))
        self.assertTrue(self.calls.exists(), "gh was not invoked")

    def test_forced_bitbucket_with_ssh_alias_remotes(self):
        self.routes.write_text(self.route_text + 'pr_provider = "bitbucket"\n')
        remotes = (
            "git@bb-alias:example-workspace/example-repo",
            "git@bb-alias:example-workspace/example-repo.git",
            "ssh://git@bb-alias:7999/example-workspace/example-repo",
            "ssh://git@bb-alias/example-workspace/example-repo",
            "https://bb-alias.example/example-workspace/example-repo.git",
            "https://synthetic-user:synthetic-password@alias.example/example-workspace/example-repo",
        )
        for remote in remotes:
            with self.subTest(remote=remote):
                fake = self.fake_http(body=_body(_pr_item()))
                status, out, err = self.invoke(event=self.event | {"git_remote": remote})
                self.assertEqual((status, err), (0, ""))
                decision = json.loads(out)
                self.assertEqual((decision["would_send"], decision["reason"]),
                                 (True, "rule_matched"))
                self.assertEqual(fake.requests[0]["url"], API_URL)
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_forced_bitbucket_without_usable_segments_is_unknown_without_http(self):
        self.routes.write_text(self.route_text + 'pr_provider = "bitbucket"\n')
        cases = [dict(self.event)] + [
            self.event | {"git_remote": remote} for remote in (
                "git@bb-alias:example-workspace",
                "git@bb-alias:example-workspace/example-repo/extra",
                "git@bb-alias:",
                "https://alias.example/",
                "https://alias.example/ws/repo/x",
            )
        ]
        cases[0].pop("git_remote")  # a missing remote has no path to extract
        for event in cases:
            with self.subTest(remote=event.get("git_remote", "<missing>")), patch(
                "hookroute.pr_resolver._read_bitbucket_token",
                side_effect=AssertionError("token read attempted"),
            ):
                fake = self.fake_http(body=_body(_pr_item()))
                status, out, err = self.invoke(event=event)
                self.assertEqual((status, err), (0, ""))
                decision = json.loads(out)
                self.assertEqual((decision["would_send"], decision["reason"]),
                                 (False, "pr_open_unknown"))
                self.assertEqual(fake.requests, [])
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_first_pr_open_route_picks_the_provider_with_one_lookup(self):
        header = '[[routes]]\nname = "%s"\nrepo = "demo"\nstates = ["done"]\n'
        tail = 'url = "https://example.invalid/hook"\n'
        alias_event = self.event | {"git_remote": "git@bb-alias:example-workspace/example-repo"}

        self.routes.write_text(
            (header % "bb-first") + 'pr_open = true\npr_provider = "bitbucket"\n' + tail
            + (header % "gh-second") + 'pr_open = true\npr_provider = "github"\n' + tail
        )
        fake = self.fake_http(body=_body(_pr_item()))
        status, out, err = self.invoke(event=alias_event)
        decision = json.loads(out)
        self.assertEqual((status, err), (0, ""))
        self.assertEqual((decision["rule"], decision["would_send"], decision["reason"]),
                         ("bb-first", True, "rule_matched"))
        self.assertEqual(len(fake.requests), 1, "more than one lookup ran")
        self.assertFalse(self.calls.exists(), "unexpected gh invocation")

        self.routes.write_text(
            (header % "gh-first") + 'pr_open = true\npr_provider = "github"\n' + tail
            + (header % "bb-second") + 'pr_open = true\npr_provider = "bitbucket"\n' + tail
        )
        self.fake_gh("print('[{\"number\":1}]')")
        with patch("hookroute.pr_resolver.build_opener",
                   side_effect=AssertionError("unexpected HTTP")):
            status, out, err = self.invoke(event=alias_event)
        decision = json.loads(out)
        self.assertEqual((status, err), (0, ""))
        self.assertEqual((decision["rule"], decision["would_send"], decision["reason"]),
                         ("gh-first", True, "rule_matched"))
        self.assertTrue(self.calls.exists(), "gh was not invoked")
        self.calls.unlink()

        # A later pr_open route reuses the first lookup's result, even when
        # its own pr_provider differs; no second lookup runs.
        self.routes.write_text(
            (header % "bb-true") + 'pr_open = true\npr_provider = "bitbucket"\n' + tail
            + (header % "gh-false") + 'pr_open = false\npr_provider = "github"\n' + tail
        )
        fake = self.fake_http(body=_body())
        status, out, err = self.invoke(event=alias_event)
        decision = json.loads(out)
        self.assertEqual((status, err), (0, ""))
        self.assertEqual((decision["rule"], decision["would_send"], decision["reason"]),
                         ("gh-false", True, "rule_matched"))
        self.assertEqual(len(fake.requests), 1, "more than one lookup ran")
        self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_response_values_decide_open_closed_unknown(self):
        same_repo = _pr_item()
        fork = _pr_item(source={"branch": {"name": BRANCH},
                                "repository": {"full_name": "fork-owner/fork-repo"}})
        undetermined = _pr_item(source={"branch": {"name": BRANCH}})
        cases = [
            (_body(), False),
            (_body(same_repo), True),
            (_body(_pr_item(draft=True)), True),
            (_body(fork), False),
            (_body(fork, same_repo), True),
            (_body(_pr_item(source=None)), False),
            (_body(_pr_item(source={"branch": {"name": "other-branch"}})), False),
            (_body(_pr_item(source={"branch": {"name": "Feature/Demo"}})), False),
            (_body(_pr_item(state="DECLINED")), False),
            (_body(_pr_item(state="DECLINED"), _pr_item(state="MERGED"),
                   _pr_item(state="SUPERSEDED")), False),
            (_body(_pr_item(source={"branch": {"name": BRANCH},
                                    "repository": {"full_name": "Example-Workspace/Example-Repo"}})),
             True),
            (_body(1, "x", None), False),
            (_body({"state": "OPEN"}), False),
            (_body(undetermined), None),
            (_body(_pr_item(source={"branch": {"name": BRANCH}, "repository": {}})), None),
            (_body(_pr_item(source={"branch": {"name": BRANCH},
                                    "repository": {"full_name": 7}})), None),
            (_body(undetermined, same_repo), True),
            (_body(next=NEXT_PAGE), None),
            (_body(fork, next=NEXT_PAGE), None),
            (_body(undetermined, next=NEXT_PAGE), None),
            (_body(next=""), False),
            (_body(next=None), False),
            (_body(same_repo, next=NEXT_PAGE), True),
        ]
        for body, expected in cases:
            with self.subTest(body=body[:80], expected=expected):
                fake = self.fake_http(body=body)
                self.assertIs(resolve_pr_open(self.canonical()), expected)
                self.assertEqual(len(fake.requests), 1, "next page was requested")

    def test_non_200_statuses_are_unknown(self):
        for status in (401, 403, 404, 429, 500, 201, 204):
            with self.subTest(status=status):
                fake = self.fake_http(status=status, body=_body(_pr_item()))
                self.assertIsNone(resolve_pr_open(self.canonical()))
                self.assertEqual(len(fake.requests), 1)

    def test_redirects_are_not_followed(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                fake = self.fake_http(
                    error=HTTPError(API_URL, code, "Redirect", None, None))
                self.assertIsNone(resolve_pr_open(self.canonical()))
                self.assertEqual(len(fake.requests), 1, "redirect target was requested")
                self.assertIsInstance(fake.handlers[0][0], NoRedirect)
        # A 3xx that somehow surfaces as a response is still not a success.
        fake = self.fake_http(status=302, body=_body(_pr_item()))
        self.assertIsNone(resolve_pr_open(self.canonical()))
        self.assertEqual(len(fake.requests), 1)

    def test_transport_failures_are_unknown(self):
        for error in (URLError("connection refused"), TimeoutError("timed out"),
                      OSError("network down"), ConnectionError("reset")):
            with self.subTest(error=type(error).__name__):
                fake = self.fake_http(error=error)
                self.assertIsNone(resolve_pr_open(self.canonical()))
                self.assertEqual(len(fake.requests), 1)

    def test_ten_second_timeout_is_passed_to_the_request(self):
        fake = self.fake_http(body=_body(_pr_item()))
        self.assertIs(resolve_pr_open(self.canonical()), True)
        self.assertEqual(fake.requests[0]["timeout"], 10)
        fake = self.fake_http(body=_body(_pr_item()))
        self.assertIs(resolve_pr_open(self.canonical(), timeout=0.2), True)
        self.assertEqual(fake.requests[0]["timeout"], 0.2)

    def test_invalid_json_values_shape_and_oversized_bodies_are_unknown(self):
        oversize = b'{"values": []} ' + b" " * (2 * 1024 * 1024)
        for body in (b"not json", b"", b"[]", b'{"values": {}}', b'{"values": null}',
                     b'{"other": true}', oversize):
            with self.subTest(body=body[:40]):
                fake = self.fake_http(body=body)
                self.assertIsNone(resolve_pr_open(self.canonical()))
                self.assertEqual(len(fake.requests), 1)
        # A body of exactly the 2 MiB bound is still read and parsed.
        fake = self.fake_http(body=b'{"values":[]}' + b" " * (2 * 1024 * 1024 - 13))
        self.assertIs(resolve_pr_open(self.canonical()), False)

    def test_request_shape_bearer_accept_pagelen_and_q(self):
        fake = self.fake_http(body=_body(_pr_item()))
        self.assertIs(resolve_pr_open(self.canonical()), True)
        request = fake.requests[0]
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {self.token}")
        self.assertEqual(request["headers"]["Accept"], "application/json")
        self.assertEqual(request["url"], API_URL)
        query = parse_qs(urlsplit(request["url"]).query)
        self.assertEqual(query["pagelen"], ["100"])
        self.assertEqual(query["q"], [f'state="OPEN" AND source.branch.name="{BRANCH}"'])
        self.assertNotIn("state", query)

    def test_unusable_token_files_degrade_to_unknown_without_requests(self):
        token = "synthetic-token-" + uuid.uuid4().hex
        cases = (
            ("missing", "missing", token, 0o600),
            ("symlink", "symlink", token, 0o600),
            ("directory", "directory", None, 0o700),
            ("group-readable", "file", token, 0o644),
            ("other-writable", "file", token, 0o602),
            ("empty", "file", "", 0o600),
            ("newline-only", "file", "\n", 0o600),
            ("two-trailing-newlines", "file", token + "\n\n", 0o600),
            ("space-inside", "file", "has space", 0o600),
            ("non-ascii", "file", "\u00e9", 0o600),
            ("control-character", "file", "control-\x7f", 0o600),
            ("too-large", "file", "x" * 4097, 0o600),
        )
        for label, kind, content, mode in cases:
            with self.subTest(label=label):
                self._prepare_token(kind, content, mode)
                fake = self.fake_http(body=_body(_pr_item()))
                status, out, err = self.invoke()
                self.assertEqual((status, err), (0, ""))
                decision = json.loads(out)
                self.assertEqual((decision["would_send"], decision["reason"]),
                                 (False, "pr_open_unknown"))
                self.assertEqual(fake.requests, [])
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_token_owned_by_another_user_is_unknown(self):
        with patch("hookroute.pr_resolver.os.getuid", return_value=os.getuid() + 1):
            fake = self.fake_http(body=_body(_pr_item()))
            self.assertIsNone(resolve_pr_open(self.canonical()))
        self.assertEqual(fake.requests, [])

    def test_token_file_boundaries(self):
        # 4096 bytes exactly, and one tolerated trailing newline, both work.
        for content in ("x" * 4096, self.token + "\n"):
            with self.subTest(length=len(content)):
                self.token_path.write_text(content)
                self.token_path.chmod(0o600)
                fake = self.fake_http(body=_body(_pr_item()))
                status, out, err = self.invoke()
                decision = json.loads(out)
                self.assertEqual((status, err, decision["would_send"], decision["reason"]),
                                 (0, "", True, "rule_matched"))
                self.assertEqual(len(fake.requests), 1)

    def test_token_is_read_only_for_a_bitbucket_cloud_lookup(self):
        with patch("hookroute.pr_resolver._read_bitbucket_token",
                   side_effect=AssertionError("token read attempted")):
            # --check-pr absent: no resolver, no read.
            status, out, err = self.invoke(check=False)
            self.assertEqual((status, err, json.loads(out)["reason"]),
                             (0, "", "pr_open_unknown"))
            # A route that does not ask for pr_open never triggers a lookup.
            self.routes.write_text(self.route_text.replace("pr_open = true\n", ""))
            status, out, err = self.invoke()
            self.assertEqual((status, err, json.loads(out)["reason"]),
                             (0, "", "rule_matched"))
            # An explicit event boolean wins over any lookup.
            self.routes.write_text(self.route_text)
            for value in (True, False):
                status, out, err = self.invoke(event=self.event | {"pr_open": value})
                self.assertEqual((status, err, json.loads(out)["reason"]), (
                    0, "", "rule_matched" if value else "no_rule_matched"))
            # A github-provider lookup goes through gh instead.
            self.routes.write_text(self.route_text + 'pr_provider = "github"\n')
            self.fake_gh("print('[]')")
            status, out, err = self.invoke()
            self.assertEqual((status, err, json.loads(out)["reason"]),
                             (0, "", "no_rule_matched"))
            self.assertTrue(self.calls.exists(), "gh was not invoked")
            # A missing remote keeps the gh path (the fake gh above returned
            # an empty list, so the route requiring pr_open does not match).
            self.routes.write_text(self.route_text)
            status, out, err = self.invoke(event={
                key: value for key, value in self.event.items() if key != "git_remote"})
            self.assertEqual((status, err, json.loads(out)["reason"]),
                             (0, "", "no_rule_matched"))
            self.assertTrue(self.calls.exists(), "gh was not invoked")

    def test_invalid_branch_is_unknown_before_token_or_request(self):
        for branch in ("--foo", "-foo", "has space", "owner:branch", 'quote"branch', "back\\slash"):
            with self.subTest(branch=branch), patch(
                "hookroute.pr_resolver._read_bitbucket_token",
                side_effect=AssertionError("token read attempted"),
            ), patch("hookroute.pr_resolver.build_opener",
                     side_effect=AssertionError("unexpected HTTP")):
                status, out, err = self.invoke(event=self.event | {"branch": branch})
                self.assertEqual(status, 0)
                self.assertEqual(json.loads(out)["reason"], "pr_open_unknown")
                self.assertNotIn("Traceback", out + err)
                self.assertFalse(self.calls.exists(), "unexpected gh invocation")

    def test_bitbucket_lookup_does_not_need_the_workspace_directory(self):
        fake = self.fake_http(body=_body(_pr_item()))
        status, out, err = self.invoke(
            event=self.event | {"workspace_path": str(self.root / "missing-workspace")})
        self.assertEqual((status, err), (0, ""))
        decision = json.loads(out)
        self.assertEqual((decision["would_send"], decision["reason"]),
                         (True, "rule_matched"))
        self.assertEqual(len(fake.requests), 1)

    def test_bitbucket_lookup_failure_never_changes_the_exit_code(self):
        self.token_path.unlink()
        for mode in ("--dry-run", "--send"):
            with self.subTest(mode=mode):
                fake = self.fake_http(body=_body(_pr_item()))
                status, out, err = self.invoke(mode=mode)
                self.assertEqual((status, err), (0, ""))
                decision = json.loads(out)
                self.assertEqual((decision["sent"], decision["reason"]),
                                 (False, "pr_open_unknown"))
                self.assertEqual(fake.requests, [])
                self.assertFalse(self.state.exists(), "state was written")

    def test_bitbucket_remote_routes_through_the_cloud_api(self):
        fake = self.fake_http(body=_body(_pr_item()))
        status, out, err = self.invoke()
        self.assertEqual((status, err), (0, ""))
        decision = json.loads(out)
        self.assertEqual((decision["rule"], decision["would_send"], decision["reason"]),
                         ("demo-pr", True, "rule_matched"))
        self.assertEqual(len(fake.requests), 1)
        self.assertFalse(self.calls.exists(), "unexpected gh invocation")
        fake = self.fake_http(body=_body())
        status, out, err = self.invoke()
        decision = json.loads(out)
        self.assertEqual((decision["would_send"], decision["reason"]),
                         (False, "no_rule_matched"))
        self.assertEqual(len(fake.requests), 1)

    def test_output_never_discloses_token_url_remote_or_body(self):
        password = "synthetic-password-" + uuid.uuid4().hex
        body_marker = "synthetic-body-" + uuid.uuid4().hex
        remote = f"https://synthetic-user:{password}@bitbucket.org/example-workspace/example-repo"
        fork_with_marker = _pr_item(
            source={"branch": {"name": BRANCH},
                    "repository": {"full_name": "fork-owner/fork-repo"}},
            summary={"raw": body_marker})
        for label, body in (
            ("values", _body(fork_with_marker)),
            ("invalid-json", b"not json " + body_marker.encode()),
        ):
            with self.subTest(case=label):
                self.fake_http(body=body)
                status, out, err = self.invoke(event=self.event | {"git_remote": remote})
                self.assertEqual(status, 0)
                for marker in (self.token, "Bearer", password, remote, body_marker, API_URL):
                    # Boolean assertions keep markers out of failure messages.
                    self.assertTrue(marker not in out and marker not in err,
                                    "sensitive marker disclosed")
                for file in (self.state, Path(str(self.state) + ".breaker")):
                    if file.exists():
                        self.assertTrue(marker not in file.read_text(), "state disclosure")

    def test_help_names_both_providers(self):
        stdout = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            self.assertRaises(SystemExit) as exit_state,
        ):
            main(["event", "--help"])
        self.assertEqual(exit_state.exception.code, 0)
        text = stdout.getvalue()
        self.assertIn("gh", text)
        self.assertIn("Bitbucket", text)


class RouteFieldParsingTests(unittest.TestCase):
    BASE = ('[[routes]]\nname = "demo"\nstates = ["done"]\n'
            'url = "https://example.invalid/hook"\nrepo = "demo"\n')

    def test_pr_provider_values(self):
        self.assertIsNone(parse_routes(self.BASE)[0].pr_provider)
        self.assertEqual(parse_routes(self.BASE + 'pr_provider = "bitbucket"\n')[0]
                         .pr_provider, "bitbucket")
        self.assertEqual(parse_routes(self.BASE + 'pr_provider = "github"\n')[0]
                         .pr_provider, "github")
        for value in ('"gitlab"', '""', "1", "true", '["bitbucket"]', "0.5"):
            with self.subTest(value=value), self.assertRaises(InputError):
                parse_routes(self.BASE + f"pr_provider = {value}\n")

    def test_pr_provider_is_not_an_event_field(self):
        event = json.loads((ROOT / "examples/event.json").read_text())
        with self.assertRaises(InputError):
            parse_event(json.dumps(event | {"pr_provider": "bitbucket"}))
