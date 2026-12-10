"""The adapter's manifest and runtime packaging contract."""

import json
import re
import unittest
from pathlib import Path

from hookroute import __version__


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "adapters" / "orca"
MANIFEST = PLUGIN_ROOT / "orca-plugin.json"


class OrcaManifestTests(unittest.TestCase):
    def test_no_manifest_at_repository_root(self):
        old_manifest = ROOT / "orca-plugin.json"
        self.assertFalse(old_manifest.exists() or old_manifest.is_symlink())

    def test_identity_entry_and_capabilities(self):
        manifest = json.loads(MANIFEST.read_text())
        self.assertEqual(manifest["manifestVersion"], 2)
        self.assertEqual(manifest["execution"], "trusted-worker")
        self.assertEqual(manifest["id"], "hookroute")
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(manifest["pluginApi"], 1)
        self.assertEqual(manifest["engines"], {"orca": ">=1.4.260"})
        self.assertNotIn("publisher", manifest)
        self.assertEqual(manifest["capabilities"], [
            {"kind": "agent:read"}, {"kind": "workspace:read"},
            {"kind": "terminal:read"}, {"kind": "settings:own"},
        ])
        self.assertEqual(manifest["main"], "main.mjs")
        entry = PLUGIN_ROOT / manifest["main"]
        self.assertTrue(entry.is_file())
        self.assertIn("export default async function activate(orca)", entry.read_text())
        self.assertIn("export async function deactivate()", entry.read_text())
        contributes = manifest["contributes"]
        self.assertEqual(set(contributes), {"events", "skills", "settings"})
        self.assertEqual(contributes["events"], [{"on": "agent.status.changed"}])
        self.assertEqual(contributes["skills"], [])
        self.assertNotIn("hooks", contributes)

    def test_settings(self):
        manifest = json.loads(MANIFEST.read_text())
        settings = manifest["contributes"]["settings"]
        self.assertEqual([(s["key"], s["type"], s["default"]) for s in settings], [
            ("routes_path", "string", "~/.config/hookroute/routes.toml"),
            ("hookroute_bin", "string", "hookroute"),
            ("state_path", "string", ""),
            ("dry_run", "boolean", True),
            ("settle_ms", "integer", 3000),
        ])
        self.assertIs(settings[3]["default"], True)
        self.assertEqual(settings[4]["minimum"], 0)
        for setting in settings:
            for forbidden in ("secret", "token", "password"):
                self.assertNotIn(forbidden, setting["key"].lower())

    def test_runtime_has_no_repository_dependencies(self):
        # Check literal dependencies in the runtime, not in test fixtures that
        # intentionally reach into the repo. The CLI runs as an external process.
        runtime = ("main.mjs", "cli.mjs", "canonical.mjs")
        allowed = {"node:child_process", "node:os", "node:path"}
        allowed.update(f"./{name}" for name in runtime)
        imports = re.compile(
            r"""\b(?:from\s+|import\s*(?:\(\s*)?|require\s*\(\s*)['"`]([^'"`]+)['"`]"""
        )
        for name in runtime:
            with self.subTest(module=name):
                source = (PLUGIN_ROOT / name).read_text()
                self.assertNotIn("../", source)
                self.assertEqual(set(imports.findall(source)) - allowed, set())
