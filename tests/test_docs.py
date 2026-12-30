"""Keep install docs aligned with the decision reasons the CLI emits."""

import ast
import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "docs" / "INSTALL.md"
PACKAGE = ROOT / "hookroute"


def documented_fields(filename: str, heading: str) -> set[str]:
    markdown = (ROOT / "docs" / filename).read_text(encoding="utf-8")
    section = re.search(rf"^#{{1,6}} {re.escape(heading)}[ \t]*\n(.*?)(?=^#{{1,6}} |\Z)",
                        markdown, re.MULTILINE | re.DOTALL)
    if section is None:
        raise AssertionError(f"{filename} is missing the {heading!r} section")
    return set(re.findall(r"^[ \t]*\|[ \t]*`([^`\n]+)`[ \t]*\|",
                          section.group(1), re.MULTILINE))


def _string_values(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _string_values(node.body) | _string_values(node.orelse)
    return set()


def emitted_reasons() -> set[str]:
    """Collect every decision reason string assigned or returned by the package."""
    reasons: set[str] = set()
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else None
                if name == "Decision" and len(node.args) >= 3:
                    reasons.update(_string_values(node.args[2]))
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "reason":
                        reasons.update(_string_values(node.value))
            if isinstance(node, ast.FunctionDef) and node.name == "reason":
                for child in ast.walk(node):
                    if isinstance(child, ast.Return) and child.value is not None:
                        reasons.update(_string_values(child.value))
    reasons.discard(None)
    return reasons


class DocsTests(unittest.TestCase):
    def test_troubleshooting_reasons_match_code(self):
        documented = documented_fields("INSTALL.md", "Troubleshooting")
        emitted = emitted_reasons()
        self.assertTrue(emitted, "no decision reasons found in hookroute/")
        self.assertSetEqual(documented, emitted)

    def test_routes_reference_lists_the_same_reasons(self):
        self.assertSetEqual(documented_fields("ROUTES.md", "Decision reasons"),
                            emitted_reasons())

    def test_install_opencode_options_match_worker_defaults(self):
        source = (ROOT / "adapters" / "opencode" / "worker.mjs").read_text(encoding="utf-8")
        block = re.search(r"export const DEFAULTS = Object\.freeze\(\{(.*?)\}\);",
                          source, re.DOTALL)
        self.assertIsNotNone(block)
        code_keys = set(re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:",
                                   block.group(1), re.MULTILINE))
        self.assertSetEqual(documented_fields("INSTALL.md", "OpenCode options"), code_keys)

    def test_install_orca_settings_match_manifest(self):
        manifest = json.loads((ROOT / "adapters" / "orca" / "orca-plugin.json")
                              .read_text(encoding="utf-8"))
        code_keys = {item["key"] for item in manifest["contributes"]["settings"]}
        self.assertSetEqual(documented_fields("INSTALL.md", "Orca settings"), code_keys)

    def test_install_opencode_mapping_lists_subscribed_and_interrupted_events(self):
        source = (ROOT / "adapters" / "opencode" / "worker.mjs").read_text(encoding="utf-8")
        block = re.search(r"export const EVENT_TYPES = Object\.freeze\(\[(.*?)\]\);",
                          source, re.DOTALL)
        self.assertIsNotNone(block)
        subscribed = set(re.findall(r"'([^']+)'", block.group(1)))
        markdown = INSTALL.read_text(encoding="utf-8")
        section = re.search(
            r"^#{1,6} OpenCode event mapping[ \t]*\n(.*?)(?=^#{1,6} |\Z)",
            markdown, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(section)
        documented = set(re.findall(r"`([a-z]+\.[a-z.]+)`", section.group(1)))
        self.assertTrue(subscribed <= documented)
        self.assertIn("session.execution.interrupted", documented)

    def test_install_doc_exists(self):
        self.assertTrue(INSTALL.is_file())
