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
        self.assertIn('handle = "sam"', self.config())
        self.assertIn('enabled = ["cli"]', self.config(), "the agent CLIs found on PATH")
        central = Path(self.tmp.name, "skills", "hq")
        self.assertTrue(central.is_dir() and not central.is_symlink(), "~/.hq/skills holds the one copy")
        self.assertTrue((self.skills / "hq").is_symlink())
        self.assertEqual((self.skills / "hq").resolve(), central.resolve())
        self.assertTrue((self.skills / "hq" / "SKILL.md").is_file())
        self.assertIn(str(self.skills / "orchestrate"), core.installed())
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


    def test_setup_asks_where_the_repos_live(self):
        answers = iter(["sam", "Sam", "~/work"])
        import builtins
        saved, builtins.input = builtins.input, lambda prompt="": next(answers)
        try:
            self.hq("setup")
        finally:
            builtins.input = saved
        self.assertIn('root = "~/work"', self.config())

    def test_the_repos_guess_is_a_usual_folder_with_a_git_repo_in_it(self):
        from hq import setup
        home = Path(self.out.name, "home")
        (home / "code" / "web" / ".git").mkdir(parents=True)
        (home / "dev" / "notes").mkdir(parents=True)                  # a folder, but no repo in it
        saved = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            self.assertEqual(setup.guess_repos(), "~/code")
        finally:
            os.environ["HOME"] = saved

    def test_an_agent_cli_that_is_not_installed_gets_nothing_and_a_note(self):
        Path(self.tmp.name, "harnesses", "ghost.toml").write_text(
            f'name = "ghost"\nbinary = "no-such-cli-here"\nskills_dir = {json.dumps(str(self.skills))}\n'
            'can = ["list", "mcp"]\n[commands]\nmcp_add = ["x"]\nmcp_get = ["x"]\n')
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["ghost"]\n')
        self.assertIn("ghost: not installed, so nothing placed for it", self.hq("setup", "--yes"))
        self.assertFalse(self.skills.exists())

    def test_the_defaults_come_from_the_accounts_full_name(self):
        from hq import setup
        saved_env, saved_pwd = os.environ.pop("HQ_HUMAN", None), setup.pwd.getpwuid
        setup.pwd.getpwuid = lambda uid: type("P", (), {"pw_gecos": "Ana María López"})()
        try:
            self.assertEqual(setup.guess_person(), ("ana", "Ana"))
        finally:
            setup.pwd.getpwuid = saved_pwd
            if saved_env is not None:
                os.environ["HQ_HUMAN"] = saved_env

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
    """Sam: install hq as a Claude Code, Cursor or Codex plugin. A CLI with the plugin gets skills and MCP
    from it, so setup leaves both to the plugin and takes back its own copies there: one of each."""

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
        self.assertIn("cli: skills and MCP come from the hq plugin", out)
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

    def test_a_turned_off_plugin_does_not_count(self):
        self.plugin(enabled=False)
        self.hq("setup", "--yes")
        self.assertTrue((self.skills / "hq" / "SKILL.md").is_file())


class McpRegistration(SetupTest):
    """Sam: both the CLI and the MCP. Setup registers `hq mcp` in each CLI that takes MCP servers."""

    STUB = ("import json,os,sys; p=os.environ['MCP_STATE']; s=json.load(open(p)) if os.path.exists(p) else {}; "
            "verb,name=sys.argv[1],sys.argv[2]; "
            "(s.__setitem__(name,sys.argv[3:]) if verb=='add' else s.pop(name,None) if verb=='remove' else None); "
            "json.dump(s,open(p,'w')); sys.exit(0 if verb!='get' or name in s else 1)")

    def setUp(self):
        super().setUp()
        self.state = Path(self.out.name, "mcp.json")
        os.environ["MCP_STATE"] = str(self.state)
        profile = Path(self.tmp.name, "harnesses", "cli.toml")
        profile.write_text(profile.read_text().replace('can = ["list"]', 'can = ["list", "mcp"]').replace(
            "[commands]\n", "[commands]\n" + "".join(
                f"mcp_{verb} = {json.dumps(['-c', self.STUB, verb, '{name}', *(['{server...}'] if verb == 'add' else [])])}\n"
                for verb in ("add", "remove", "get"))))

    def tearDown(self):
        os.environ.pop("MCP_STATE", None)
        super().tearDown()

    def registered(self) -> dict:
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def test_setup_registers_hq_mcp_and_remove_takes_it_back(self):
        out = self.hq("setup", "--yes")
        self.assertIn("registered MCP server 'hq'", out)
        self.assertEqual(self.registered()["hq"][-1], "mcp")
        self.assertIn("up to date", self.hq("setup", "--yes"))
        doctor = {r["check"]: r for r in json.loads(self.hq("doctor", "--json"))}
        self.assertEqual(doctor["mcp (cli)"]["status"], "ok")
        self.assertIn("unregistered MCP server 'hq' from cli", self.hq("setup", "--remove"))
        self.assertEqual(self.registered(), {})

    def test_an_hq_server_someone_else_registered_is_left_alone_unless_forced(self):
        self.state.write_text(json.dumps({"hq": ["their", "server"]}))
        self.assertIn("not by hq; left as it is", self.hq("setup", "--yes"))
        self.assertEqual(self.registered()["hq"], ["their", "server"])
        self.hq("setup", "--yes", "--force")
        self.assertEqual(self.registered()["hq"][-1], "mcp")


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
