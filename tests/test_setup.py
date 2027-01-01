"""`hq setup` and `hq doctor`. A test harness profile points its skills folder into a temporary
folder, and the shipped profiles are hidden, so nothing outside the test's folders is touched.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import HQTest  # noqa: E402
from test_service import FakeLaunchd  # noqa: E402

from hq import core, harness, service, setup  # noqa: E402


class SetupTest(HQTest):
    def setUp(self):
        super().setUp()
        self.out = tempfile.TemporaryDirectory()
        self.skills = Path(self.out.name, "skills")
        profiles = Path(self.tmp.name, "harnesses")
        profiles.mkdir()
        (profiles / "cli.toml").write_text(f'name = "cli"\nbinary = {json.dumps(sys.executable)}\n'
                                           f'skills_dir = {json.dumps(str(self.skills))}\ncan = ["list"]\n'
                                           '[commands]\nlist = ["-c", "print(\'[]\')"]\n[list]\nsession = "id"\n')
        self.saved_dirs = harness.profile_dirs
        harness.profile_dirs = lambda: [profiles]        # the shipped claude.toml is not seen
        self.saved_backend = service.backend
        service.backend = FakeLaunchd(Path(self.out.name, "agents"))
        self.saved_readers = setup.SKILL_READERS
        setup.SKILL_READERS = {}                         # the agent CLIs on this machine are not seen

    def tearDown(self):
        setup.SKILL_READERS = self.saved_readers
        harness.profile_dirs = self.saved_dirs
        service.backend = self.saved_backend
        self.out.cleanup()
        super().tearDown()

    def config(self) -> str:
        return Path(self.tmp.name, "config.toml").read_text()


class Setup(SetupTest):
    """Sam: anyone installs hq with one command and one setup step; nothing is placed by hand."""

    def test_setup_writes_a_starter_config_and_links_the_skills_to_one_copy(self):
        out = self.hq("setup", "--yes")
        self.assertNotIn('\nhandle', self.config(), "setup asks and writes nothing about the person")
        self.assertIn('enabled = ["cli"]', self.config(), "the agent CLIs found on PATH")
        central = Path(self.tmp.name, "skills", "hq")
        self.assertTrue(central.is_dir() and not central.is_symlink(), "~/.hq/skills holds the one copy")
        self.assertTrue((self.skills / "hq").is_symlink())
        self.assertEqual((self.skills / "hq").resolve(), central.resolve())
        self.assertTrue((self.skills / "hq" / "SKILL.md").is_file())
        self.assertIn(str(self.skills / "orchestrate"), core.installed())
        self.assertIn(str(self.skills / "worker-selection"), core.installed())
        self.assertIn("linked", out)
        self.assertIn("up to date", self.hq("setup", "--yes"), "running it again changes nothing")

    def test_a_new_version_reaches_every_cli_through_the_one_copy(self):
        self.hq("setup", "--yes")
        central = Path(self.tmp.name, "skills", "hq", "SKILL.md")
        central.write_text("an older version")
        self.hq("setup", "--yes")
        self.assertNotEqual((self.skills / "hq" / "SKILL.md").read_text(), "an older version")

    def test_a_skill_folder_hq_did_not_place_is_left_alone_unless_forced(self):
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["cli"]\n')
        (self.skills / "hq").mkdir(parents=True)
        (self.skills / "hq" / "SKILL.md").write_text("someone else's")
        self.assertIn("was not placed by hq; left alone", self.hq("setup", "--yes"))
        self.assertEqual((self.skills / "hq" / "SKILL.md").read_text(), "someone else's")
        self.hq("setup", "--yes", "--force")
        self.assertNotEqual((self.skills / "hq" / "SKILL.md").read_text(), "someone else's")

    def test_link_points_the_one_copy_at_the_checkout(self):
        self.hq("setup", "--yes", "--link")
        central = Path(self.tmp.name, "skills", "hq")
        self.assertTrue(central.is_symlink())
        self.assertEqual((self.skills / "hq").resolve(), setup.SKILLS.joinpath("hq").resolve())

    def test_remove_stops_jobs_and_takes_back_everything_placed(self):
        self.hq("setup", "--yes")
        self.hq("service", "start", "listen")
        out = self.hq("setup", "--remove")
        self.assertIn("stopped the listen job", out)
        self.assertFalse((self.skills / "hq").exists())
        self.assertFalse(Path(self.tmp.name, "skills", "hq").exists())
        self.assertEqual(core.installed(), {})
        self.assertTrue(Path(self.tmp.name, "config.toml").exists(), "~/.hq stays")


    def test_setup_asks_nothing(self):
        import builtins
        saved, builtins.input = builtins.input, lambda prompt="": self.fail(f"setup asked: {prompt}")
        try:
            self.hq("setup")
        finally:
            builtins.input = saved
        self.assertNotIn("\nroot", self.config())

    def test_an_agent_cli_that_is_not_installed_gets_nothing_and_a_note(self):
        Path(self.tmp.name, "harnesses", "ghost.toml").write_text(
            f'name = "ghost"\nbinary = "no-such-cli-here"\nskills_dir = {json.dumps(str(self.skills))}\n'
            'can = ["list", "mcp"]\n[commands]\nmcp_add = ["x"]\nmcp_get = ["x"]\n')
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["ghost"]\n')
        self.assertIn("ghost: not installed, so nothing placed for it", self.hq("setup", "--yes"))
        self.assertFalse(self.skills.exists())

    def test_config_only_writes_the_config_and_places_nothing(self):
        out = self.hq("setup", "--yes", "--config-only")
        self.assertIn("wrote", out)
        self.assertFalse(self.skills.exists())
        self.assertEqual(core.installed(), {})


class SkillReaders(SetupTest):
    """Sam: the skills reach every agent CLI installed here, in the folder each one reads (Codex:
    ~/.agents/skills), not only the CLIs hq runs sessions for."""

    def reader(self, name, also_reads=()):
        folder = Path(self.out.name, f"{name}-skills")
        setup.SKILL_READERS = {name: {"binaries": [sys.executable], "skills_dir": str(folder),
                                      "also_reads": list(also_reads)}}
        return folder

    def test_an_installed_cli_that_reads_skills_gets_them(self):
        folder = self.reader("codex")
        self.hq("setup", "--yes")
        self.assertTrue((folder / "hq" / "SKILL.md").is_file())
        doctor = {r["check"]: r for r in json.loads(self.hq("doctor", "--json"))}
        self.assertEqual(doctor["skill hq (codex)"]["status"], "ok")
        self.hq("setup", "--remove")
        self.assertFalse((folder / "hq").exists())

    def test_no_second_copy_where_a_cli_also_reads_a_folder_that_has_them(self):
        folder = self.reader("cursor", also_reads=[str(self.skills)])
        self.hq("setup", "--yes")
        self.assertTrue((self.skills / "hq").is_dir())
        self.assertFalse(folder.exists())

    def test_a_cli_that_is_not_installed_gets_nothing(self):
        folder = self.reader("codex")
        setup.SKILL_READERS["codex"]["binaries"] = ["no-such-cli-here"]
        self.hq("setup", "--yes")
        self.assertFalse(folder.exists())


class Plugin(SetupTest):
    """Sam: install hq as a Claude Code, Cursor or Codex plugin. A CLI with the plugin gets the skills
    from it, so setup leaves them to the plugin and takes back its own copies there: one of each."""

    def setUp(self):
        super().setUp()
        self.state = Path(self.out.name, "plugins.json")
        os.environ["PLUGINS_STATE"] = str(self.state)
        profile = Path(self.tmp.name, "harnesses", "cli.toml")
        stub = "import os,sys; p=os.environ['PLUGINS_STATE']; sys.stdout.write(open(p).read() if os.path.exists(p) else '[]')"
        profile.write_text(profile.read_text().replace('can = ["list"]', 'can = ["list", "plugins"]').replace(
            "[commands]\n", f"[commands]\nplugins = {json.dumps(['-c', stub])}\n"))

    def tearDown(self):
        os.environ.pop("PLUGINS_STATE", None)
        super().tearDown()

    def plugin(self, enabled=True):
        self.state.write_text(json.dumps([{"id": "other@x", "enabled": True}, {"id": "hq@hq", "enabled": enabled}]))

    def test_with_the_plugin_setup_places_no_skills(self):
        self.plugin()
        out = self.hq("setup", "--yes")
        self.assertIn("cli: skills come from the hq plugin", out)
        self.assertFalse(self.skills.exists())
        doctor = {r["check"]: r for r in json.loads(self.hq("doctor", "--json"))}
        self.assertEqual(doctor["plugin (cli)"]["status"], "ok")
        self.assertNotIn("skill hq (cli)", doctor)

    def test_once_the_plugin_is_there_setup_takes_back_its_own_copies(self):
        self.hq("setup", "--yes")
        self.assertTrue((self.skills / "hq").exists())
        self.plugin()
        self.assertIn("removed hq's copy", self.hq("setup", "--yes"))
        self.assertFalse((self.skills / "hq").exists())
        self.assertEqual(core.installed(), {})

    def test_an_installed_cli_with_a_profile_but_not_enabled_still_gets_the_skills(self):
        # An install from before Codex had a profile says enabled = ["claude"]: Codex is still a reader.
        profiles = Path(self.tmp.name, "harnesses")
        (profiles / "reader.toml").write_text(f'name = "reader"\nbinary = {json.dumps(sys.executable)}\n'
                                              'can = ["list"]\n')
        folder = Path(self.out.name, "reader-skills")
        setup.SKILL_READERS = {"reader": {"binaries": [sys.executable], "skills_dir": str(folder), "also_reads": []}}
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["cli"]\n')
        self.plugin()
        self.hq("setup", "--yes")
        self.assertFalse(self.skills.exists())
        self.assertTrue((folder / "hq" / "SKILL.md").is_file())
        self.assertTrue(Path(self.tmp.name, "skills", "hq").is_dir(), "~/.hq/skills is kept")

    def test_a_turned_off_plugin_does_not_count(self):
        self.plugin(enabled=False)
        self.hq("setup", "--yes")
        self.assertTrue((self.skills / "hq" / "SKILL.md").is_file())


class NoMcpSeeded(SetupTest):
    """Sam: agents use hq's MCP server, and I (or my agent, from AGENT_README) connect it: setup connects
    nothing, takes back what an older setup registered, never one I added, and doctor says if it is missing."""

    STUB = ("import json,os,sys; p=os.environ['MCP_STATE']; s=json.load(open(p)) if os.path.exists(p) else {}; "
            "verb,name=sys.argv[1],sys.argv[2]; s.pop(name,None) if verb=='remove' else None; "
            "json.dump(s,open(p,'w')); sys.exit(0 if verb!='get' or name in s else 1)")

    def setUp(self):
        super().setUp()
        self.state = Path(self.out.name, "mcp.json")
        os.environ["MCP_STATE"] = str(self.state)
        profile = Path(self.tmp.name, "harnesses", "cli.toml")
        profile.write_text(profile.read_text().replace('can = ["list"]', 'can = ["list", "mcp"]').replace(
            "[commands]\n", "[commands]\n" + "".join(f"mcp_{verb} = {json.dumps(['-c', self.STUB, verb, '{name}'])}\n"
                                     for verb in ("remove", "get"))))

    def tearDown(self):
        os.environ.pop("MCP_STATE", None)
        super().tearDown()

    def test_setup_connects_nothing_and_leaves_one_the_person_added(self):
        self.state.write_text(json.dumps({"hq": ["hq", "mcp"]}))
        out = self.hq("setup", "--yes")
        self.assertNotIn("MCP", out)
        self.assertEqual(json.loads(self.state.read_text()), {"hq": ["hq", "mcp"]})
        self.assertEqual(self.doctor()["mcp (cli)"]["status"], "ok")

    def test_doctor_warns_when_it_is_not_connected_and_says_how(self):
        self.hq("setup", "--yes")
        row = self.doctor()["mcp (cli)"]
        self.assertEqual(row["status"], "warn")
        self.assertIn("AGENT_README.md", row["fix"])

    def doctor(self) -> dict:
        return {r["check"]: r for r in json.loads(self.hq("doctor", "--json"))}

    def test_setup_takes_back_a_registration_an_older_setup_made(self):
        self.state.write_text(json.dumps({"hq": ["hq", "mcp"]}))
        core.record_installed("mcp:cli:hq", "hq setup")
        self.assertIn("unregistered the MCP server 'hq' an older hq setup registered", self.hq("setup", "--yes"))
        self.assertEqual(json.loads(self.state.read_text()), {})
        self.assertNotIn("mcp:cli:hq", core.installed())


class Doctor(SetupTest):
    def checks(self, code=0) -> dict:
        return {r["check"]: r for r in json.loads(self.hq("doctor", "--json", code=code))}

    def test_a_missing_skill_fails_with_its_fix(self):
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["cli"]\n')
        row = self.checks(code=1)["skill hq (cli)"]
        self.assertEqual((row["status"], row["fix"]), ("fail", "hq setup, or install the hq plugin"))

    def test_after_setup_the_skills_and_harness_are_ok(self):
        self.hq("setup", "--yes")
        rows = self.checks()
        self.assertEqual(rows["skill hq (cli)"]["status"], "ok")
        self.assertEqual(rows["harness cli"]["status"], "ok")

    def test_an_enabled_harness_that_does_not_answer_fails(self):
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["nope"]\n')
        self.assertEqual(self.checks(code=1)["harness nope"]["status"], "fail")

    def test_a_listener_missing_a_setting_fails_and_says_where_to_set_it(self):
        self.hq("setup", "--yes")
        Path(self.tmp.name, "config.toml").write_text(self.config() + '\n[intake]\nsources = ["slack"]\n')
        row = self.checks(code=1)["listener slack"]
        self.assertIn("channel", row["detail"])
        self.assertIn("[listeners.slack]", row["fix"])

    def test_a_job_that_is_on_but_not_running_fails(self):
        self.hq("setup", "--yes")
        self.hq("service", "start", "desk")
        service.backend.info = lambda label: {"running": False, "pid": None, "last_exit": "1"}
        row = self.checks(code=1)["job desk"]
        self.assertEqual((row["status"], row["fix"]), ("fail", "hq service restart desk"))
