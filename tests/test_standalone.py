"""Executable README examples and the public version/packaging contract."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from importlib.metadata import PackageNotFoundError
from unittest.mock import patch

from hookroute import __version__
from hookroute.cli import main


ROOT = Path(__file__).resolve().parents[1]


class StandaloneTests(unittest.TestCase):
    def test_top_level_version_metadata_and_checkout_fallback(self):
        for metadata, expected in (("9.8.7", "9.8.7"), (PackageNotFoundError(), __version__)):
            with self.subTest(installed=isinstance(metadata, str)):
                out, err = io.StringIO(), io.StringIO()
                kwargs = ({"return_value": metadata} if isinstance(metadata, str)
                          else {"side_effect": metadata})
                with (patch("hookroute.cli.version", **kwargs) as lookup,
                      contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                      patch("hookroute.cli._read", side_effect=AssertionError("read attempted"))):
                    with self.assertRaises(SystemExit) as exit:
                        main(["--version"])
                lookup.assert_called_once_with("hookroute")
                self.assertEqual((exit.exception.code, out.getvalue(), err.getvalue()),
                                 (0, expected + "\n", ""))

    def test_packaging_has_one_version_source_and_no_runtime_dependencies(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())
        project = config["project"]
        self.assertEqual(project["name"], "hookroute")
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project["license"], "MIT")
        self.assertEqual(project["dependencies"], [])
        self.assertNotIn("version", project)
        self.assertIn("version", project["dynamic"])
        self.assertEqual(config["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "hookroute.__version__"})
        self.assertEqual(project["scripts"], {"hookroute": "hookroute.cli:main"})

    def test_readme_standalone_examples(self):
        readme = (ROOT / "README.md").read_text()
        section = readme.split("## Standalone usage\n", 1)[1].split("### Explicit delivery", 1)[0]
        examples = re.findall(r"```sh\n(.*?)\n```", section, re.DOTALL)
        self.assertEqual(len(examples), 3)
        with tempfile.TemporaryDirectory() as directory:
            for command, reason in zip(examples, ("rule_matched", "no_rule_matched", "rule_matched")):
                with self.subTest(command=command):
                    self.assertIn("--dry-run", command)
                    self.assertNotIn("--send", command)
                    result = subprocess.run(
                        command, shell=True, cwd=ROOT, capture_output=True, text=True, timeout=10,
                        env={**os.environ, "XDG_STATE_HOME": directory},
                    )
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    decision = json.loads(result.stdout)
                    self.assertEqual(decision["reason"], reason)
                    self.assertFalse(decision["sent"])
                    self.assertEqual(list(Path(directory).iterdir()), [])

    def test_checkout_version_entry_points(self):
        for command in ([str(ROOT / "bin/hookroute")], [sys.executable, "-m", "hookroute"]):
            result = subprocess.run([*command, "--version"], cwd=ROOT, text=True,
                                    capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, __version__ + "\n", ""))
