"""Check the published examples and keep field references in sync with the code."""

import ast
import inspect
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hookroute.cli import main
from hookroute.parsing import parse_event, parse_routes
from hookroute.send import post


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
SAMPLE_ROUTES = ROOT / "routes.toml"
GENERIC_ROUTES = EXAMPLES / "routes.generic.toml"


def documented_fields(filename: str, heading: str) -> set[str]:
    markdown = (ROOT / "docs" / filename).read_text(encoding="utf-8")
    section = re.search(rf"^#{{1,6}} {re.escape(heading)}[ \t]*\n(.*?)(?=^#{{1,6}} |\Z)",
                        markdown, re.MULTILINE | re.DOTALL)
    if section is None:
        raise AssertionError(f"{filename} is missing the {heading!r} section")
    return set(re.findall(r"^[ \t]*\|[ \t]*`([^`\n]+)`[ \t]*\|",
                          section.group(1), re.MULTILINE))


class ExampleTests(unittest.TestCase):
    def test_example_route_files_parse(self):
        for path in (SAMPLE_ROUTES, *sorted(EXAMPLES.glob("*.toml"))):
            with self.subTest(routes=path.name):
                self.assertTrue(parse_routes(path.read_text(encoding="utf-8")))

    def test_event_fixtures_dry_run(self):
        cases = (
            (SAMPLE_ROUTES, "event.json", "demo-pr", "rule_matched", True),
            (SAMPLE_ROUTES, "no-match.json", None, "no_rule_matched", False),
            (GENERIC_ROUTES, "event-review-ready.json", None, "no_rule_matched", False),
            (GENERIC_ROUTES, "event-needs-attention.json", "needs-attention", "rule_matched", True),
            (GENERIC_ROUTES, "event-blocked.json", "needs-attention", "rule_matched", True),
            (GENERIC_ROUTES, "event-generic-no-match.json", None, "no_rule_matched", False),
        )
        for routes, filename, rule, reason, would_send in cases:
            with self.subTest(event=filename), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    patch("hookroute.cli.resolve_secret",
                          side_effect=AssertionError("secret resolution attempted")),
                    patch("socket.socket", side_effect=AssertionError("socket creation attempted")),
                    patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup attempted")),
                    patch("subprocess.Popen", side_effect=AssertionError("subprocess attempted")),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    code = main(["event", "--dry-run", "--routes", str(routes),
                                 "--file", str(EXAMPLES / filename),
                                 "--state", str(root / "hookroute" / "state.json")])
                self.assertEqual((code, stderr.getvalue()), (0, ""))
                self.assertEqual(json.loads(stdout.getvalue()), {
                    "rule": rule, "reason": reason, "would_send": would_send,
                    "sent": False, "http_status": None,
                })
                self.assertEqual(list(root.iterdir()), [])

    def test_generic_example_follows_attention_only_default(self):
        # Decision D1: the default routes example filters waiting,blocked; done is not in it.
        routes = parse_routes(GENERIC_ROUTES.read_text(encoding="utf-8"))
        self.assertTrue(routes)
        for route in routes:
            with self.subTest(route=route.name):
                self.assertNotIn("done", route.states)
                self.assertLessEqual(set(route.states), {"waiting", "blocked"})

    def test_documented_route_fields_match_parser(self):
        function = ast.parse(inspect.getsource(parse_routes)).body[0]
        groups = {}
        for statement in function.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name) and target.id in {"required", "optional"}:
                        groups[target.id] = ast.literal_eval(statement.value)
        self.assertSetEqual(documented_fields("ROUTES.md", "Route fields"),
                            groups["required"] | groups["optional"])

    def test_documented_body_fields_match_post(self):
        event = parse_event((EXAMPLES / "event-needs-attention.json").read_text(encoding="utf-8"))
        route = parse_routes(GENERIC_ROUTES.read_text(encoding="utf-8"))[0]
        with patch("hookroute.send.build_opener") as build_opener:
            transport = build_opener.return_value
            transport.open.return_value.__enter__.return_value.status = 204
            self.assertEqual(post(event, route, None), (True, 204))
        transport.open.assert_called_once()
        request = transport.open.call_args.args[0]
        self.assertSetEqual(documented_fields("PAYLOAD.md", "Body fields"),
                            set(json.loads(request.data)))
