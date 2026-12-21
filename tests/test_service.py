"""hq's background jobs (`hq service`) and the config they read. A fake launchd stands in for the
real one, so nothing is loaded on this Mac.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import json
import os
import plistlib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import HQTest  # noqa: E402

from hq import intake, launchd, service  # noqa: E402


class FakeLaunchd:
    def __init__(self, login_dir: Path):
        self.dir = login_dir
        self.loaded: dict[str, dict] = {}
        self.restarted: list[str] = []
        self.on_load = None

    def login_dir(self):
        return self.dir

    def load(self, job):
        Path(job["path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(job["path"]).write_bytes(plistlib.dumps(launchd.plist(job)))
        self.loaded[job["label"]] = job
        if self.on_load:
            self.on_load(job)

    def unload(self, label):
        self.loaded.pop(label, None)

    def restart(self, label):
        self.restarted.append(label)

    def info(self, label):
        return {"running": True, "pid": 4242, "last_exit": "(never exited)"} if label in self.loaded else None


class ServiceTest(HQTest):
    def setUp(self):
        super().setUp()
        self.agents_dir = tempfile.TemporaryDirectory()
        self.launchd = FakeLaunchd(Path(self.agents_dir.name))
        self.saved_backend = service.backend
        service.backend = self.launchd

    def tearDown(self):
        service.backend = self.saved_backend
        self.agents_dir.cleanup()
        super().tearDown()

    def config(self, text: str):
        Path(self.tmp.name, "config.toml").write_text(text)

    def installed(self) -> dict:
        path = Path(self.tmp.name, "installed.json")
        return json.loads(path.read_text())["files"] if path.exists() else {}


class DeskJob(ServiceTest):
    """Sam: the cockpit starts when I start it, and something real keeps it up."""

    def test_the_desk_is_kept_alive_but_never_loaded_at_login(self):
        self.hq("service", "start", "desk")
        job = self.launchd.loaded[service.label("desk")]
        plist = plistlib.loads(Path(job["path"]).read_bytes())
        self.assertTrue(plist["KeepAlive"])
        self.assertNotIn("StartInterval", plist)
        self.assertEqual(Path(job["path"]).parent, Path(self.tmp.name, "services"))
        self.assertEqual(plist["ProgramArguments"][-4:], ["desk", "--serve", "--port", "4700"])
        self.assertEqual(self.installed(), {}, "nothing placed outside ~/.hq")

    def test_a_job_does_not_inherit_the_identity_of_the_agent_that_started_it(self):
        with self.agent("hq", "agent-s"):
            os.environ["HQ_ADDRESS"] = "hq/o1"
            try:
                self.hq("service", "start", "desk")
            finally:
                os.environ.pop("HQ_ADDRESS")
        env = self.launchd.loaded[service.label("desk")]["env"]
        for name in ("HQ_ADDRESS", "HQ_PROJECT", "CLAUDE_CODE_SESSION_ID"):
            self.assertNotIn(name, env)
        self.assertEqual(env["HQ_HOME"], self.tmp.name)

    def test_the_port_comes_from_config(self):
        self.config("[desk]\nport = 4711\n")
        self.hq("service", "start", "desk")
        self.assertEqual(self.launchd.loaded[service.label("desk")]["argv"][-1], "4711")

    def test_stop_stays_stopped_and_removes_the_file(self):
        self.hq("service", "start", "desk")
        path = Path(self.launchd.loaded[service.label("desk")]["path"])
        self.assertIn("stays down", self.hq("service", "stop", "desk"))
        self.assertNotIn(service.label("desk"), self.launchd.loaded)
        self.assertFalse(path.exists())

    def test_restart_kicks_a_loaded_job_and_starts_one_that_is_not(self):
        self.hq("service", "restart", "desk")
        self.assertIn(service.label("desk"), self.launchd.loaded)
        self.assertEqual(self.launchd.restarted, [])
        self.hq("service", "restart", "desk")
        self.assertEqual(self.launchd.restarted, [service.label("desk")])

    def test_a_second_hq_home_has_its_own_jobs(self):
        self.assertTrue(service.label("desk").startswith("hq.desk."), "HQ_HOME is not the account's ~/.hq")
        self.assertNotEqual(service.label("desk"), "hq.desk")

    def test_a_desk_started_by_hand_is_not_doubled(self):
        Path(self.tmp.name, "desk.json").write_text(json.dumps({"pid": os.getpid(), "url": "u"}))
        out = self.hq("service", "start", "desk", code=1)
        self.assertIn(f"pid {os.getpid()}", out)
        self.assertNotIn(service.label("desk"), self.launchd.loaded)


class ListenJob(ServiceTest):
    """Sam: intake runs while I am not looking, and stays on until I turn it off."""

    def test_listen_runs_every_interval_and_comes_back_at_login(self):
        self.config('[intake]\nevery = "30m"\n')
        self.hq("service", "start", "listen")
        job = self.launchd.loaded[service.label("listen")]
        plist = plistlib.loads(Path(job["path"]).read_bytes())
        self.assertEqual(plist["StartInterval"], 1800)
        self.assertNotIn("KeepAlive", plist)
        self.assertEqual(plist["ProgramArguments"][-2:], ["listen", "--once"])
        self.assertEqual(Path(job["path"]).parent, self.launchd.dir)
        self.assertEqual(self.installed(), {job["path"].as_posix(): "hq service start listen"})

    def test_stop_removes_what_start_placed(self):
        self.hq("service", "start", "listen")
        path = Path(self.launchd.loaded[service.label("listen")]["path"])
        self.hq("service", "stop", "listen")
        self.assertFalse(path.exists())
        self.assertEqual(self.installed(), {})

    def test_status_says_which_jobs_are_on(self):
        self.hq("service", "start", "listen")
        rows = {r["job"]: r for r in self.as_json("service", "status")}
        self.assertFalse(rows["desk"]["on"])
        self.assertTrue(rows["listen"]["on"])
        self.assertEqual(rows["listen"]["every"], 900)
        self.assertIn("listen  running (pid 4242)", self.hq("service", "status"))

    def test_an_unknown_job_is_refused(self):
        self.hq("service", "start", "nope", code=2)
        self.assertIn("name the job", self.hq("service", "start", code=1))


class Sources(ServiceTest):
    """Sam: Linear only for now, and which sources run is config, not a flag on whoever starts it."""

    def setUp(self):
        super().setUp()
        self.ran: list = []
        self.saved_listen = intake.listen_once
        intake.listen_once = lambda names, mode, model="haiku": self.ran.append(names) or {}

    def tearDown(self):
        intake.listen_once = self.saved_listen
        super().tearDown()

    def test_listen_runs_the_sources_in_config(self):
        self.config('[intake]\nsources = ["linear"]\n')
        self.hq("listen", "--once")
        self.assertEqual(self.ran, [["linear"]])

    def test_a_source_flag_overrides_config(self):
        self.config('[intake]\nsources = ["linear"]\n')
        self.hq("listen", "--once", "--source", "github")
        self.assertEqual(self.ran, [["github"]])

    def test_no_config_runs_every_listener(self):
        self.hq("listen", "--once")
        self.assertEqual(self.ran, [None])

    def test_a_broken_config_says_where(self):
        self.config("[intake\n")
        self.assertIn("config.toml is not valid TOML", self.hq("listen", "--once", code=1))
