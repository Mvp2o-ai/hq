"""What ships: the plugins for Claude Code, Cursor and Codex, the installer, and the voice model download.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import ROOT  # noqa: E402

from hq import __version__  # noqa: E402
from hq.core import HQError  # noqa: E402
from hq.voice import part as voice  # noqa: E402

PLUGIN = ROOT / "plugins" / "hq"
MARKETPLACES = [ROOT / ".claude-plugin" / "marketplace.json", ROOT / ".cursor-plugin" / "marketplace.json",
                ROOT / ".agents" / "plugins" / "marketplace.json"]
MANIFESTS = [PLUGIN / d / "plugin.json" for d in (".claude-plugin", ".cursor-plugin", ".codex-plugin")]


def load(p: Path) -> dict:
    return json.loads(p.read_text())


class Plugins(unittest.TestCase):
    """One plugin folder serves all three CLIs; each finds it through its own marketplace file."""

    def test_every_manifest_is_named_hq_and_carries_hqs_version(self):
        for m in MANIFESTS:
            self.assertEqual((load(m)["name"], load(m)["version"]), ("hq", __version__),
                             f"{m}: bump it with hq/__init__.py, or the CLIs never update the plugin")

    def test_every_marketplace_offers_the_plugin_folder(self):
        for m in MARKETPLACES:
            entry = next(p for p in load(m)["plugins"] if p["name"] == "hq")
            source = entry["source"] if isinstance(entry["source"], str) else entry["source"]["path"]
            self.assertEqual((ROOT / source).resolve(), PLUGIN.resolve(), m)
            self.assertNotIn("version", entry, f"{m}: the version lives in the plugin's manifest only")

    def test_the_mcp_server_installs_hq_when_missing_then_runs_it(self):
        server = load(PLUGIN / ".mcp.json")["mcpServers"]["hq"]
        script = server["args"][-1]
        self.assertEqual(server["command"], "sh")
        self.assertIn("install.sh", script)
        self.assertIn("--config-only", script)
        self.assertTrue(script.rstrip().endswith("exec hq mcp"))

    def test_the_package_ships_the_plugins_skills(self):
        skills = ROOT / "hq" / "skills"
        self.assertTrue(skills.is_symlink() and skills.resolve() == (PLUGIN / "skills").resolve())
        for name in ("hq", "orchestrate", "join-orchestration"):
            self.assertTrue((PLUGIN / "skills" / name / "SKILL.md").is_file())


class Installer(unittest.TestCase):
    def test_it_is_valid_sh(self):
        subprocess.run(["sh", "-n", str(ROOT / "install.sh")], check=True)

    def test_unknown_options_are_refused(self):
        run = subprocess.run(["sh", str(ROOT / "install.sh"), "--nope"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)


class VoiceModel(unittest.TestCase):
    """The shared model is checked against its hash: a bad download changes nothing."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.src = Path(self.dir.name, "model.cact")
        self.src.write_bytes(b"weights")
        self.sha = hashlib.sha256(b"weights").hexdigest()
        self.target = Path(self.dir.name, "models", "cockpit.cact")

    def tearDown(self):
        self.dir.cleanup()

    def test_it_downloads_once(self):
        self.assertIn("downloaded", voice.fetch_model(self.target, self.src.as_uri(), self.sha))
        self.assertEqual(self.target.read_bytes(), b"weights")
        self.assertIn("already there", voice.fetch_model(self.target, self.src.as_uri(), self.sha))

    def test_a_mismatch_leaves_nothing_behind(self):
        with self.assertRaises(HQError):
            voice.fetch_model(self.target, self.src.as_uri(), "0" * 64)
        self.assertEqual(list(self.target.parent.iterdir()), [])
