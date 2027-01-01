"""hq core tests. Each runs against a temporary HQ_HOME with a fake harness, so no real session
is listed, launched or resumed.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# The tests' person is sam, read before hq loads: never from the real ~/.hq/config.toml.
REAL_HOME = Path(os.environ.get("HQ_HOME") or Path.home() / ".hq")     # read-only: the voice model test
os.environ["HQ_HUMAN"] = "sam"
os.environ["HQ_HOME"] = tempfile.mkdtemp(prefix="hq-tests-")

from hq import address as addr, awake, cli, core, harness, intake, mac, projects, review, seat, state  # noqa: E402
from hq import orch as orch_mod  # noqa: E402
from unittest import mock  # noqa: E402
from hq.core import HQError  # noqa: E402
from hq.harness import Session  # noqa: E402

IDENTITY_ENV = ("HQ_ADDRESS", "HQ_PROJECT", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "HQ_CURSOR_SESSION_ID",
                "HQ_SESSION_ID", "HQ_NO_RING", "HQ_BATTERY", "HQ_NOW")   # the suite also runs inside any harness's session


class FakeHarness:
    name = "claude"
    can = {"list", "launch", "resume", "stop", "remove", "ring", "attach"}
    p: dict = {}                             # no profile: no transcript for seat.resume to check

    def __init__(self):
        self.live: dict[str, str] = {}       # session -> raw state
        self.kinds: dict[str, str] = {}      # session -> interactive, for one open in a Terminal tab
        self.stopped: list[str] = []
        self.resumed: list[tuple[str, str]] = []
        self.rung: list[tuple[str, str]] = []
        self.queues = False                  # True: its own queue takes mail into a running session
        self.queued: list[tuple[str, str]] = []
        self.queue_fails = False
        self.restart_ring = False            # True: ringing a running session restarts it
        self.restarted: list[tuple[str, str]] = []
        self.transcripts: dict[str, Path] = {}
        self.launched: list[dict] = []

    def sessions(self):
        return [Session("claude", s, s[:8], "/tmp", s, self.kinds.get(s, "background"), st)
                for s, st in self.live.items()]

    def launch(self, cwd, name, env, prompt, worktree=None, permission_mode=None, model=None):
        session = f"launched-{len(self.launched) + 1}"
        self.launched.append({"cwd": cwd, "name": name, "env": env, "prompt": prompt,
                              "worktree": worktree, "permission_mode": permission_mode, "model": model})
        self.live[session] = "busy"
        return Session("claude", session, session[:8], f"{cwd}/.claude/worktrees/{worktree}" if worktree else cwd,
                       name, "background", "busy")

    def remove(self, session):
        self.live.pop(session.session, None)

    def resume(self, session, prompt, cwd):
        self.resumed.append((session, prompt))
        self.live[session] = "busy"

    def stop(self, session):
        self.stopped.append(session.session)
        self.live.pop(session.session, None)

    def delivers(self, session):
        return self.queues

    def transcript(self, session):
        return self.transcripts.get(session)

    def last_reply(self, session):
        path = self.transcripts.get(session)
        return harness.transcripts.reader("claude-jsonl").last_reply(path) if path else None

    def restarts(self, session):
        return self.restart_ring and not self.queues and session.process != ""

    def restart(self, session, prompt):
        self.restarted.append((session.session, prompt))
        self.live[session.session] = "busy"

    def ring(self, session, prompt):
        if session.kind == "interactive":
            return None                      # as Claude Code's profile: a person is at its keyboard
        if self.queues and self.queue_fails:
            raise HQError("the queue did not take it")
        if self.queues:
            self.queued.append((session.session, prompt))
            return "queued"
        if session.state != "idle":
            return None
        if self.restarts(session):
            self.restart(session, prompt)
            return "restarted"
        self.rung.append((session.session, prompt))
        self.live[session.session] = "busy"
        return "rang"


class FakeMac:
    """Stands in for pmset and ioreg."""

    def __init__(self):
        self.lid = False
        self.disabled = False
        self.scheduled: list[float] = []
        self.cancelled: list[float] = []
        self.granted = True
        self.fingerprint = True
        self.asked = 0

    def _need_grant(self):
        if not self.granted:
            raise HQError(mac.GRANT_HINT)

    def lid_closed(self):
        return self.lid

    def can_turn_lid_mode_off(self):
        return self.granted

    def set_sleep_disabled(self, on, reason=""):
        if on:
            self.asked += 1                  # the macOS admin dialog: Sam's fingerprint
            if not self.fingerprint:
                raise HQError("lid mode not turned on: you cancelled.")
        else:
            self._need_grant()
        self.disabled = on

    def schedule_wake(self, ts):
        self._need_grant()
        self.scheduled.append(ts)

    def cancel_wake(self, ts):
        self.cancelled.append(ts)


class HQTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in IDENTITY_ENV + ("HQ_HOME", "HQ_NO_HOLDER")}
        for k in IDENTITY_ENV:
            os.environ.pop(k, None)
        os.environ["HQ_HOME"] = self.tmp.name
        os.environ["HQ_NO_HOLDER"] = "1"
        os.environ["HQ_BATTERY"] = "ac:100"
        self.fake = FakeHarness()
        self.saved_adapters = dict(harness.ADAPTERS)
        harness.ADAPTERS.clear()
        harness.ADAPTERS["claude"] = self.fake
        self.mac = FakeMac()
        self.saved_mac = {}
        for name in ("lid_closed", "can_turn_lid_mode_off", "set_sleep_disabled", "schedule_wake",
                     "cancel_wake"):
            self.saved_mac[name] = getattr(mac, name)
            setattr(mac, name, getattr(self.mac, name))
        self.saved_terminal = cli.typed_at_a_terminal
        projects._SEEN = (float("inf"), [])      # no folders from this machine's own transcripts
        projects._REPOS = (0.0, {})
        self.saved_cwd = os.getcwd()
        os.chdir(self.tmp.name)                  # agents run here, not in whatever checkout runs the tests

    def tearDown(self):
        os.chdir(self.saved_cwd)
        for name, fn in self.saved_mac.items():
            setattr(mac, name, fn)
        cli.typed_at_a_terminal = self.saved_terminal
        harness.ADAPTERS.clear()
        harness.ADAPTERS.update(self.saved_adapters)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    @contextmanager
    def agent(self, project: str, session: str):
        """Act as one agent: its project and its Claude session id."""
        os.environ["HQ_PROJECT"] = project
        os.environ["CLAUDE_CODE_SESSION_ID"] = session
        self.fake.live.setdefault(session, "busy")
        try:
            yield
        finally:
            os.environ.pop("HQ_PROJECT", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

    def hq(self, *argv: str, code: int = 0) -> str:
        stdout, stderr = io.StringIO(), io.StringIO()
        exit_code = 0
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                cli.main(list(argv))
            except SystemExit as exc:
                exit_code = exc.code or 0
        self.assertEqual(exit_code, code, f"hq {' '.join(argv)}\n{stdout.getvalue()}{stderr.getvalue()}")
        return stdout.getvalue() + stderr.getvalue()

    def as_json(self, *argv: str):
        return json.loads(self.hq(*argv, "--json"))

    def unread_seqs(self) -> list[int]:
        return [e["seq"] for e in self.as_json("msg", "inbox")]

    def start_orch(self, project="hub", session="lead-s", title="Add New button") -> str:
        with self.agent(project, session):
            return self.as_json("orch", "start", "--title", title, "--description", "Ship it")["id"]


class Addressing(HQTest):
    """Sam: the project is always right but the wrong agent picks the message up."""

    def test_message_to_a_task_is_unread_only_for_that_agent(self):
        with self.agent("hub", "a"):
            self.hq("bind", "sms-draft")
        with self.agent("hub", "b"):
            self.hq("bind", "auth-plan")
        with self.agent("studio", "c"):
            self.hq("msg", "send", "hub/sms-draft", "ready", "the draft is in")
        with self.agent("hub", "b"):
            self.assertEqual(self.unread_seqs(), [])
            self.assertIn("No unread", self.hq("msg", "read"))
        with self.agent("hub", "a"):
            self.assertEqual(len(self.unread_seqs()), 1)
            self.assertIn("the draft is in", self.hq("msg", "read"))
            self.assertEqual(self.unread_seqs(), [])

    def test_reading_never_marks_another_agents_mail_read(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("hub", "b"):
            self.hq("bind", "y")
        with self.agent("studio", "c"):
            self.hq("msg", "send", "hub/x", "for x", "body")
            self.hq("msg", "send", "hub/y", "for y", "body")
        with self.agent("hub", "b"):
            self.hq("msg", "read")
        with self.agent("hub", "a"):
            self.assertEqual(len(self.unread_seqs()), 1)

    def test_new_work_to_a_bare_project_is_claimed_exactly_once(self):
        with self.agent("hub", "busy"):
            self.hq("bind", "other-work")
        with self.agent("studio", "sender"):
            seq = int(self.hq("msg", "send", "hub", "Fix the upload page", "details").split()[1])
        with self.agent("hub", "busy"):
            self.assertEqual(self.unread_seqs(), [], "an agent on another task must not see new work")
        with self.agent("hub", "free-1"):
            self.assertEqual(self.unread_seqs(), [seq])
            claimed = self.hq("msg", "claim", str(seq))
            self.assertIn("you are now hub/", claimed)
        with self.agent("hub", "free-2"):
            self.assertEqual(self.unread_seqs(), [], "claimed work is no longer new")
            err = self.hq("msg", "claim", str(seq), code=1)
            self.assertIn("already claimed by hub/", err)

    def test_concurrent_claims_have_one_winner(self):
        with self.agent("studio", "sender"):
            seq = self.hq("msg", "send", "hub", "race", "body").split()[1]
        procs = []
        for i in range(6):
            env = {**os.environ, "HQ_PROJECT": "hub", "CLAUDE_CODE_SESSION_ID": f"racer-{i}",
                   "PYTHONPATH": str(ROOT), "HQ_NO_RING": "1"}
            procs.append(subprocess.Popen([sys.executable, "-m", "hq", "msg", "claim", seq], env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        codes = []
        for p in procs:
            p.communicate()
            codes.append(p.returncode)
        self.assertEqual(codes.count(0), 1, codes)
        claims = [e for e in core.events() if e["kind"] == "claim"]
        self.assertEqual(len(claims), 1)

    def test_a_busy_agent_cannot_claim_new_work(self):
        with self.agent("studio", "sender"):
            seq = self.hq("msg", "send", "hub", "new", "body").split()[1]
        with self.agent("hub", "a"):
            self.hq("bind", "mine")
            self.assertIn("you are working on hub/mine", self.hq("msg", "claim", seq, code=1))

    def test_reply_goes_to_the_senders_full_address(self):
        with self.agent("studio", "cf"):
            self.hq("bind", "samples")
        with self.agent("hub", "a"):
            self.hq("bind", "samples")
        with self.agent("studio", "cf"):
            seq = self.hq("msg", "send", "hub/samples", "question", "which bucket?").split()[1]
        with self.agent("hub", "a"):
            self.hq("msg", "read")
            self.assertIn("→ studio/samples", self.hq("msg", "reply", seq, "answer", "the shared one"))
        with self.agent("studio", "cf"):
            self.assertIn("the shared one", self.hq("msg", "read"))

    def test_replying_to_another_tasks_message_is_refused(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            seq = self.hq("msg", "send", "hub/x", "for x", "body").split()[1]
        with self.agent("hub", "b"):
            self.hq("bind", "y")
            self.hq("msg", "read", seq)
            err = self.hq("msg", "reply", seq, "hijack", "mine now", code=1)
            self.assertIn("was for hub/x, and you are hub/y", err)

    def test_reply_requires_reading_first(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            seq = self.hq("msg", "send", "hub/x", "for x", "body").split()[1]
        with self.agent("hub", "a"):
            self.assertIn(f"have not read {seq}", self.hq("msg", "reply", seq, "re", "ok", code=1))
            self.hq("msg", "read", seq)
            self.hq("msg", "reply", seq, "re", "ok")

    def test_sending_never_changes_the_senders_address(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            seq = self.hq("msg", "send", "hub/x", "hello", "body").split()[1]
            self.hq("msg", "send", "hub", "new work", "body")
            self.hq("msg", "send", "@nowhere", "t", "b", code=1)
            self.assertEqual(self.as_json("whoami")["address"], "studio")
        with self.agent("hub", "a"):
            self.hq("msg", "read", seq)
            self.assertIn("→ studio", self.hq("msg", "reply", seq, "re", "hi back"))
        with self.agent("studio", "d"):                # the reply is new work for any studio agent
            (reply,) = self.unread_seqs()
            self.assertIn("you are now studio/", self.hq("msg", "claim", str(reply)))

    def test_broadcast_reaches_everyone_and_binds_nobody(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            self.hq("msg", "send", "all", "deploy at 3", "expect 503s")
            self.assertEqual(self.as_json("whoami")["address"], "studio")
        with self.agent("hub", "a"):
            self.assertEqual(len(self.unread_seqs()), 1)
        with self.agent("mobile", "m"):
            self.assertEqual(len(self.unread_seqs()), 1)

    def test_hq_address_at_launch_wins_and_cannot_be_rebound(self):
        os.environ["HQ_ADDRESS"] = "hub/launched"
        try:
            self.assertEqual(self.as_json("whoami")["address"], "hub/launched")
            self.assertIn("fixed by HQ_ADDRESS", self.hq("bind", "other", code=1))
        finally:
            os.environ.pop("HQ_ADDRESS")


class Orchestrations(HQTest):
    def test_group_address_reaches_every_member_and_nobody_else(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
            self.hq("orch", "add", "mobile", "--session", "mob-s")
            self.hq("msg", "send", f"@{oid}", "standup", "status please")
        for project, session in (("studio", "cf-s"), ("mobile", "mob-s")):
            with self.agent(project, session):
                self.assertEqual(self.as_json("whoami")["address"], f"{project}/{oid}")
                self.assertEqual(len(self.unread_seqs()), 1)
        with self.agent("studio", "outsider"):
            self.assertEqual(self.unread_seqs(), [])

    def test_brief_on_add_is_the_members_first_message(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s", "--brief", "Build the button.")
        with self.agent("studio", "cf-s"):
            self.assertIn("Build the button.", self.hq("msg", "read"))

    def test_launch_hands_the_member_its_address_and_kickoff(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--cwd", self.tmp.name, "--launch", "--role", "builder")
        launch = self.fake.launched[0]
        self.assertEqual(launch["env"]["HQ_ADDRESS"], f"studio/{oid}")
        self.assertIsNone(launch["worktree"], "a folder outside git has no worktree to make")
        self.assertIn(f"You are studio/{oid}", launch["prompt"])
        member = self.as_json("orch", "show", oid)["members"][1]
        self.assertEqual((member["session"], member["state"]), ("launched-1", "working"))

    def test_a_member_launched_in_a_repo_gets_its_own_worktree(self):
        oid = self.start_orch()
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--cwd", str(repo), "--launch")
        self.assertEqual(self.fake.launched[0]["worktree"], f"hq-{oid}")
        member = self.as_json("orch", "show", oid)["members"][1]
        self.assertIn("/.claude/worktrees/hq-", member["cwd"], "resume needs the worktree, not the main checkout")

    def test_an_ended_orchestrations_worktrees_go_only_when_nothing_would_be_lost(self):
        from unittest import mock
        from hq import launch
        from hq import orch as orch_mod
        repo = Path(os.path.realpath(self.tmp.name)) / "repo"
        git = lambda *a, cwd=repo: subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
        repo.mkdir()
        git("init", "-q", "-b", "main")
        (repo / ".gitignore").write_text("plans/\nnode_modules/\n.env.local\n.claude/\n")
        (repo / ".env.local").write_text("KEY=1")
        git("add", ".gitignore")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
        trees = {}
        for name in ("clean", "dirty", "unmerged", "busy", "notes"):
            trees[name] = repo / ".claude/worktrees" / f"hq-{name}"
            git("worktree", "add", "-q", "-b", f"worktree-hq-{name}", str(trees[name]))
        (trees["dirty"] / "notes.txt").write_text("unsaved")
        (trees["clean"] / "node_modules/pkg").mkdir(parents=True)          # rebuilt by an install
        (trees["clean"] / "node_modules/pkg/index.js").write_text("x")
        (trees["clean"] / ".env.local").write_text("KEY=1")                  # the same as the main checkout's
        (trees["notes"] / "plans").mkdir()                                    # ignored, but someone's work
        (trees["notes"] / "plans/ledger.md").write_text("what we made")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "work", cwd=trees["unmerged"])
        oid = self.start_orch()
        for name, tree in trees.items():
            core.append(orch_mod._member_event(oid, "hub/" + oid, f"studio{name}/{oid}", "member", "claude",
                                               f"s-{name}", str(tree)))
        live = [harness.Session("claude", "s-busy", "s-busy", str(trees["busy"]), "", "background", "idle",
                                process="idle")]
        with mock.patch.object(harness, "all_sessions", return_value=(live, {})):
            self.assertEqual(launch.sweep_worktrees(), [], "nothing goes while the orchestration runs")
            with self.agent("hub", "lead-s"):
                self.hq("orch", "end", "shipped")
            self.assertEqual(launch.sweep_worktrees(), [str(trees["clean"])])
        self.assertFalse(trees["clean"].exists())
        self.assertTrue(all(trees[n].exists() for n in ("dirty", "unmerged", "busy", "notes")),
                        "kept: work (ignored notes too) or a session in it")
        with mock.patch.object(harness, "all_sessions", return_value=([], {"claude": "no answer"})):
            self.assertEqual(launch.sweep_worktrees(), [], "a harness that can't answer may have one running")

    def test_a_worktree_an_active_orchestration_works_in_is_never_swept(self):
        from hq import launch
        repo = Path(os.path.realpath(self.tmp.name)) / "repo"
        git = lambda *a, cwd=repo: subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
        repo.mkdir()
        git("init", "-q", "-b", "main")
        (repo / ".gitignore").write_text(".claude/\n")
        git("add", ".gitignore")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
        old, loose = repo / ".claude/worktrees/hq-old", repo / ".claude/worktrees/hq-loose"
        for tree in (old, loose):
            git("worktree", "add", "-q", "-b", f"worktree-{tree.name}", str(tree))
        first = self.start_orch()
        core.append(orch_mod._member_event(first, "hub/" + first, f"studio/{first}", "member", "claude", "s-1", str(old)))
        core.append(orch_mod._member_event(first, "hub/" + first, f"other/{first}", "member", "claude", "s-2", str(loose)))
        with self.agent("hub", "lead-s"):
            self.hq("orch", "end", "shipped")
        second = self.start_orch("roadtrip", "amr-s", "Other work")       # s-1 carried its folder into this one
        core.append(orch_mod._member_event(second, "roadtrip/" + second, f"studio/{second}", "member", "claude",
                                           "s-1", str(old / "sub")))
        stopped = [harness.Session("claude", "s-1", "s-1", str(old), "", "background", "idle", process=""),
                   harness.Session("claude", "s-9", "s-9", str(loose), "", "background", "idle", process="")]
        with mock.patch.object(harness, "all_sessions", return_value=(stopped, {})):
            self.assertEqual(launch.sweep_worktrees(), [], "a stopped member of an active one resumes there; "
                                                           "another stopped session may be resumed there")
            self.assertTrue(old.exists() and loose.exists())
            with self.agent("roadtrip", "amr-s"):
                self.hq("orch", "end", "shipped")
            self.assertEqual(launch.sweep_worktrees(), [str(old)], "its own stopped session listed holds nothing")

    def test_a_member_already_done_is_not_marked_done_again(self):
        from hq import actions
        with mock.patch.object(review, "_spawn", lambda argv: None):
            oid = self.start_orch()
            with self.agent("hub", "lead-s"):
                self.hq("orch", "add", "studio", "--session", "cf-s")
            actions.run("member.done", {"orch": oid, "member": f"studio/{oid}"})
            with self.assertRaises(HQError):
                actions.run("member.done", {"orch": oid, "member": f"studio/{oid}"})
        done = [e for e in core.events() if e.get("kind") == "done" and e.get("for") == f"studio/{oid}"]
        self.assertEqual(len(done), 1, "a second Done appends nothing and fires no second review")

    def test_a_ring_whose_resume_cannot_start_is_not_delivered(self):
        from hq import doorbell
        with mock.patch.object(harness, "all_sessions", return_value=([], {})), \
                mock.patch.object(seat, "resume", side_effect=FileNotFoundError("gone")):
            self.assertIsNone(doorbell.ring_session("claude", "s-gone", "/nowhere", "hq: clean up"))

    def test_a_member_standing_down_is_told_to_clean_up_its_worktree_by_every_done(self):
        from unittest import mock
        from hq import actions, review
        from hq import orch as orch_mod
        spawned = mock.patch.object(review, "_spawn", lambda argv: None)     # its commit would start a reviewer
        spawned.start()
        self.addCleanup(spawned.stop)
        repo = Path(os.path.realpath(self.tmp.name)) / "repo"
        git = lambda *a, cwd=repo: subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)
        repo.mkdir()
        git("init", "-q", "-b", "main")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
        oid = self.start_orch()
        trees = {}
        for name in ("clean", "self", "marked", "open"):
            trees[name] = repo / ".claude/worktrees" / f"hq-{name}"
            git("worktree", "add", "-q", "-b", f"worktree-hq-{name}", str(trees[name]))
            core.append(orch_mod._member_event(oid, "hub/" + oid, f"studio{name}/{oid}", "member", "claude",
                                               f"s-{name}", str(trees[name])))
            addr.bind_session(f"s-{name}", f"studio{name}/{oid}")
            if name != "clean":
                (trees[name] / "notes.txt").write_text("unsaved")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "work", cwd=trees["self"])
        self.fake.live.update({"s-marked": "idle", "s-open": "idle"})
        with self.agent("studioclean", "s-clean"):
            self.assertNotIn("Clean up", self.hq("done", "shipped"), "nothing to clean: nothing said")
        with self.agent("studioself", "s-self"):
            said = self.hq("done", "shipped")
        self.assertIn(f"Clean up after yourself: your worktree {trees['self']} holds work nothing else has: "
                      "1 uncommitted file; commits on no other branch", said)
        self.assertIn("Do not remove the worktree yourself", said, "hq removes it, once nothing would be lost")
        self.assertEqual(self.fake.rung, [], "its own done tells it; nothing is rung")

        got = actions.run("member.done", {"orch": oid, "member": f"studiomarked/{oid}"})
        self.assertEqual(self.fake.rung[-1][0], "s-marked", "the person's Done rings the member it marked done")
        self.assertIn("Sam marked you", self.fake.rung[-1][1])
        self.assertIn("Clean up after yourself", self.fake.rung[-1][1])
        self.assertIn("told studiomarked", got["notes"][0])
        kept = [e for e in core.events() if e.get("kind") == "message" and e["to"] == f"studiomarked/{oid}"]
        self.assertEqual((kept[0]["from"], kept[0]["title"]), ("hq", "Clean up your worktree"))

        with self.agent("hub", "lead-s"):
            self.assertIn("told studioopen", self.hq("orch", "end", "shipped"))
        self.assertEqual(self.fake.rung[-1][0], "s-open", "ending the orchestration rings a member still on")
        self.assertIn("ended the orchestration you are in", self.fake.rung[-1][1])
        self.assertTrue(all(t.exists() for t in trees.values()), "standing down removes nothing")

    def test_second_agent_from_the_same_project_gets_a_name_and_hq_makes_its_address(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.assertIn("--name", self.hq("orch", "add", "hub", "--session", "x", code=1))
            self.assertIn("looks like an address",
                          self.hq("orch", "add", "hub", "--session", "x", "--name", f"{oid}.review", code=1))
            self.assertIn("looks like an address",
                          self.hq("orch", "add", "hub", "--session", "x", "--name", "hq/desk", code=1))
            self.hq("orch", "add", "hub", "--session", "x", "--name", "Review")
        with self.agent("hub", "x"):
            self.assertEqual(self.as_json("whoami")["address"], f"hub/{oid}.review")

    def test_an_agent_is_in_one_active_orchestration_at_a_time(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        other = self.start_orch("roadtrip", "amr-s", "Other work")
        with self.agent("roadtrip", "amr-s"):
            err = self.hq("orch", "add", "studio", "--session", "cf-s", code=1)
        self.assertIn(f"already studio/{oid}", err)
        with self.agent("x", "someone"):
            err = self.hq("orch", "adopt", "--title", "T", "--description", "D", "--member", "studio=cf-s", code=1)
            self.assertIn(oid, err)
            self.hq("orch", "end", "finished", "--orch", oid)
            self.hq("orch", "adopt", "--title", "T", "--description", "D", "--member", "studio=cf-s")
        with self.agent("roadtrip", "amr-s"):
            self.hq("orch", "add", "studio", "--session", "cf-2")
        self.assertIn(f"studio/{other}", [m["address"] for m in self.as_json("orch", "show", other)["members"]])

    def test_gauge_is_the_members_average_and_may_go_down(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        with self.agent("studio", "cf-s"):
            self.assertIn(f"{oid}: 50%", self.hq("progress", "100", "my part is done"))
        o = self.as_json("orch", "show", oid)
        self.assertEqual((o["progress"], o["note"], o["note_from"]), (50, "my part is done", f"studio/{oid}"))
        with self.agent("hub", "lead-s"):
            self.hq("progress", "60", "lead")
            self.hq("progress", "40", "found a bug")
        o = self.as_json("orch", "show", oid)
        self.assertEqual((o["progress"], o["note"]), (70, "found a bug"))
        self.assertEqual([m["progress"] for m in o["members"]], [40, 100])
        self.assertEqual([h["pct"] for h in o["history"]], [50, 80, 70])

    def test_single_agent_orchestration_reports_itself(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("status", "writing tests")
            self.hq("progress", "50", "half")
            self.hq("done", "shipped")
        o = self.as_json("orchs", "--all")
        self.assertEqual(o["orchestrations"], [])
        self.assertEqual(o["finished"][0]["id"], oid)
        events = [e for e in core.events() if e.get("orch") == oid and e["kind"] == "progress"]
        self.assertEqual(events[-1]["pct"], 100)

    def test_lead_stands_down_last(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
            self.assertIn("still working: studio/", self.hq("done", "early", code=1))
        with self.agent("studio", "cf-s"):
            self.hq("done", "my part shipped")
        with self.agent("hub", "lead-s"):
            self.assertIn("finished at 100%", self.hq("done", "all shipped"))

    def test_verbs_outside_an_orchestration_say_how_to_start_one(self):
        with self.agent("hub", "a"):
            self.assertIn("hq orch start", self.hq("progress", "10", "x", code=1))

    def test_adopt_records_existing_sessions_without_launching(self):
        self.fake.live.update({"s-one": "idle", "s-cf": "busy"})
        with self.agent("hub", "someone-else"):
            data = self.as_json("orch", "adopt", "--title", "Relay drafts a text", "--description", "SMS",
                                "--member", "studio=s-cf", "--member", "hub=s-one:lead")
        oid = data["id"]
        self.assertEqual(self.fake.launched, [])
        o = self.as_json("orch", "show", oid)
        self.assertEqual(o["lead"], f"hub/{oid}")
        with self.agent("studio", "s-cf"):
            self.assertEqual(self.as_json("whoami")["address"], f"studio/{oid}")
        # the adopted lead never had a lead's kickoff: the entry point reaches it by mail, not the caller
        [brief] = [e for e in core.events() if e.get("kind") == "message" and e.get("seq") == data["lead_brief"]]
        self.assertEqual(brief["to"], f"hub/{oid}")
        for words in ("Create an orchestration", "worker-selection skill", "orch_verify"):
            self.assertIn(words, brief["body"])

    def test_a_stopped_session_is_adopted_with_its_project_folder_so_a_wake_resumes_it(self):
        dev = Path(self.tmp.name, "dev")
        (dev / "hub").mkdir(parents=True)
        os.environ["HQ_DEV_DIR"] = str(dev)
        try:
            with self.agent("hq", "someone-else"):
                oid = self.as_json("orch", "adopt", "--title", "t", "--description", "d",
                                   "--member", "hub=s-stopped:lead")["id"]
            self.assertEqual(self.as_json("orch", "show", oid)["members"][0]["cwd"], str(dev / "hub"))
            self.hq("wake", oid)
            self.assertEqual(self.fake.resumed[0][0], "s-stopped")
        finally:
            os.environ.pop("HQ_DEV_DIR")

    def test_adopt_names_a_second_agent_and_never_the_lead(self):
        with self.agent("hq", "someone"):
            self.assertIn("takes no name", self.hq("orch", "adopt", "--title", "T", "--description", "D",
                                                   "--member", "hq=s1:lead:boss", code=1))
            self.assertIn("share one address", self.hq("orch", "adopt", "--title", "T", "--description", "D",
                                                       "--member", "hq=s1:lead", "--member", "hq=s2", code=1))
            oid = self.as_json("orch", "adopt", "--title", "T", "--description", "D",
                               "--member", "hq=s1:lead", "--member", "hq=s2:member:desk")["id"]
        self.assertEqual([m["address"] for m in self.as_json("orch", "show", oid)["members"]],
                         [f"hq/{oid}", f"hq/{oid}.desk"])


class StoppingAMember(HQTest):
    """Sam: the lead (or I, from the cockpit) halts an agent and it stays halted: its session is stopped
    through Claude Code, and nothing in hq wakes it again until someone resumes it."""

    def setUp(self):
        super().setUp()
        self.oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "dup-s", "--name", "r2")
        self.dup = f"studio/{self.oid}.r2"

    def test_the_lead_stops_a_member_and_mail_no_longer_wakes_it(self):
        self.fake.live["dup-s"] = "busy"
        with self.agent("hub", "lead-s"):
            out = self.hq("orch", "stop", self.dup, "--summary", "a duplicate")
            self.assertIn("stopped", out)
            self.assertEqual(self.fake.stopped, ["dup-s"], "stopped through the harness, not killed")
            self.hq("msg", "send", self.dup, "one more thing", "read this")
            self.hq("msg", "send", f"@{self.oid}", "everyone", "standup")
            self.assertIn("nobody to wake", self.hq("wake", self.dup))
        self.assertEqual(self.fake.resumed, [], "no message or wake resumes a stopped member")
        member = next(m for m in self.as_json("orch", "show", self.oid)["members"] if m["address"] == self.dup)
        self.assertEqual((member["state"], member["done"]["summary"]), ("done", "a duplicate"))

    def test_only_the_lead_stops_a_member_and_not_itself(self):
        with self.agent("studio", "dup-s"):
            self.assertIn("only the lead", self.hq("orch", "stop", f"hub/{self.oid}", code=1))
        with self.agent("hub", "lead-s"):
            self.assertIn("end the orchestration", self.hq("orch", "stop", f"hub/{self.oid}", code=1))

    def test_a_stopped_members_wait_ends(self):
        with self.agent("hub", "lead-s"):
            self.hq("orch", "stop", self.dup)
        with self.agent("studio", "dup-s"):
            self.assertIn("stood down", self.hq("wait", "--max", "30s", "--interval", "0.1"))

    def test_one_open_in_a_terminal_tab_is_stood_down_and_its_window_left_to_the_person(self):
        self.fake.live["dup-s"], self.fake.kinds["dup-s"] = "idle", "interactive"
        with self.agent("hub", "lead-s"):
            self.assertIn("/exit", self.hq("orch", "stop", self.dup))
            self.hq("msg", "send", self.dup, "hello", "x")
        self.assertEqual((self.fake.stopped, self.fake.rung), ([], []))


class RemovingAMember(HQTest):
    """Sam: an agent that should not be in the orchestration comes off it, not only stood down: its session is
    stopped, its card and its share of the gauge go, @orch mail no longer reaches it, and its address is free to
    add again. The lead or I do it; the timeline keeps what it did."""

    def setUp(self):
        super().setUp()
        self.oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "dup-s", "--name", "r2")
        self.dup = f"studio/{self.oid}.r2"

    def members(self):
        return [m["address"] for m in self.as_json("orch", "show", self.oid)["members"]]

    def test_the_lead_removes_a_member_and_it_leaves_the_list_the_gauge_and_orch_mail(self):
        self.fake.live["dup-s"] = "busy"
        with self.agent("hub", "lead-s"):
            self.hq("progress", "60", "halfway")
            out = self.hq("orch", "remove", self.dup, "--summary", "a duplicate")
            self.assertIn(f"removed {self.dup}", out)
            self.assertEqual(self.fake.stopped, ["dup-s"], "stopped through the harness, not killed")
            self.hq("msg", "send", f"@{self.oid}", "everyone", "standup")
            shown = self.as_json("orch", "show", self.oid)
            self.assertIn("orch.remove: " + self.dup, self.hq("orch", "show", self.oid))
        self.assertEqual(self.members(), [f"hub/{self.oid}"])
        self.assertEqual(shown["progress"], 60, "the gauge is the members left")
        self.assertEqual(self.fake.resumed, [], "@orch mail no longer reaches it")
        with self.agent("studio", "dup-s"):
            self.assertNotEqual(self.hq("whoami").split()[0], self.dup, "its session gave the address back")

    def test_a_stood_down_member_can_be_removed_and_added_again(self):
        with self.agent("hub", "lead-s"):
            self.hq("orch", "stop", self.dup)
            self.hq("orch", "remove", self.dup)
            self.assertNotIn(self.dup, self.members())
            self.hq("orch", "add", "studio", "--session", "dup-s", "--name", "r2")
        added = next(m for m in self.as_json("orch", "show", self.oid)["members"] if m["address"] == self.dup)
        self.assertIsNone(added["done"], "added again, it starts fresh")

    def test_only_the_lead_removes_a_member_and_not_itself(self):
        with self.agent("studio", "dup-s"):
            self.assertIn("only the lead", self.hq("orch", "remove", f"hub/{self.oid}", code=1))
        with self.agent("hub", "lead-s"):
            self.assertIn("end the orchestration", self.hq("orch", "remove", f"hub/{self.oid}", code=1))
        self.assertEqual(len(self.members()), 2)

    def test_it_is_an_mcp_tool(self):
        from hq import cli, mcp
        self.assertIn("orch_remove", {t["name"] for t in mcp.tools(cli.build_parser())})


class MessageEveryLead(HQTest):
    """Sam, by voice or the palette: one message to the lead of every orchestration still going, delivered the way
    any message is (inbox, then a ring or a resume). A lead that has stood down, or an ended orchestration, gets
    nothing."""

    def test_every_working_lead_gets_it_and_no_one_else(self):
        from hq import actions, human
        from hq import address as addr
        idle = self.start_orch("hub", "lead-a", "Idle one")
        gone = self.start_orch("web", "lead-b", "Stopped one")
        busy = self.start_orch("api", "lead-c", "Busy one")
        ended = self.start_orch("docs", "lead-d", "Ended one")
        down = self.start_orch("ops", "lead-e", "Lead stood down")
        with self.agent("hub", "lead-a"):
            self.hq("orch", "add", "studio", "--session", "member-s")
        with self.agent("docs", "lead-d"):
            self.hq("done", "finished")
        human.member_done(down, f"ops/{down}")
        self.fake.live.update({"lead-a": "done", "member-s": "done"})
        self.fake.live.pop("lead-b")
        got = actions.run("leads.message", {"message": "Wrap up and report where you are."})
        self.assertEqual(sorted(got["sent"]), sorted([f"hub/{idle}", f"web/{gone}", f"api/{busy}"]))
        self.assertEqual([s for s, _ in self.fake.rung], ["lead-a"], "the idle lead is rung; its member is not")
        self.assertEqual([s for s, _ in self.fake.resumed], ["lead-b"], "the stopped lead is resumed")
        for _, prompt in self.fake.rung + self.fake.resumed:
            self.assertIn(core.REPORT, prompt, "every wake asks for progress and status")
        events = [e for e in core.events() if e.get("kind") == "message"]
        self.assertEqual({e["to"] for e in events}, set(got["sent"]))
        for e in events:
            self.assertEqual((e["from"], e["body"]), (addr.HUMAN, "Wrap up and report where you are."))
            self.assertEqual(e["orch"], e["to"].split("/")[1], "each lands in its own orchestration's timeline")
        with self.agent("api", "lead-c"):
            self.assertEqual(len(self.as_json("msg", "inbox")), 1, "a busy lead reads it with its own wait")

    def test_nothing_to_say_or_nobody_to_tell(self):
        from hq import actions
        with self.assertRaises(HQError):
            actions.run("leads.message", {"message": "  "})
        self.assertEqual(actions.run("leads.message", {"message": "hello"})["sent"], [])

    def test_it_is_the_persons_alone(self):
        """No CLI twin, so no MCP tool: an agent cannot reach every other orchestration's lead."""
        from hq import actions
        self.assertIsNone(actions.BY_NAME["leads.message"].cli)
        self.assertEqual(actions.BY_NAME["leads.message"].voice.name, "message_all")


class StateAndQuestions(HQTest):
    def member(self, oid, project):
        return next(m for m in self.as_json("orch", "show", oid)["members"] if m["project"] == project)

    def test_blocking_question_marks_needs_you_and_answer_clears_it(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        with self.agent("studio", "cf-s"):
            ask = self.hq("ask", "Which bucket?", "--blocking", "--choice", "shared", "--choice", "new").split()[1]
        self.assertEqual(self.as_json("orch", "show", oid)["health"], "needs you")
        self.assertEqual(self.member(oid, "studio")["state"], "working", "still running after asking: working")
        self.fake.live["cf-s"] = "idle"
        self.assertEqual(self.member(oid, "studio")["state"], "blocked")
        blocking = self.as_json("asks", "--blocking")
        self.assertEqual([a["id"] for a in blocking], [int(ask)])
        # Sam answers from any terminal; the answer is from him and reaches the asker's address.
        with self.agent("mobile", "unrelated-terminal"):
            self.assertIn("as sam → studio/", self.hq("answer", ask, "shared"))
            self.assertIn("already answered", self.hq("answer", ask, "again", code=1))
        with self.agent("studio", "cf-s"):
            self.assertIn("shared", self.hq("msg", "read"))
        self.assertEqual(self.as_json("orch", "show", oid)["health"], "active")

    def test_dismissing_a_question_closes_it_and_wakes_the_asker_to_go_on(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            ask = self.hq("ask", "Prune Docker?", "--blocking").split()[1]
        self.fake.live["lead-s"] = "idle"
        out = self.hq("dismiss", ask, "--note", "I'll free space myself")
        self.assertIn("go on without an answer", out)
        self.assertEqual(self.as_json("asks"), [])
        self.assertEqual(self.as_json("orch", "show", oid)["health"], "active")
        self.assertEqual(self.fake.rung[-1][0], "lead-s", "the asker is woken")
        with self.agent("hub", "lead-s"):
            mail = self.hq("msg", "read")
        self.assertIn("Sam dismissed your question", mail)
        self.assertIn("I'll free space myself", mail)
        self.assertIn("already answered", self.hq("dismiss", ask, code=1))

    def test_a_superseded_ask_is_withdrawn_without_waking_anyone(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            first = self.hq("ask", "Prune Docker?", "--blocking")
            self.assertIn("Check that ask", first, "every filed ask carries the check")
            self.assertIn("Your other open asks: none.", first)
            old = first.split()[1]
            second = self.hq("ask", "Prune Docker images only?", "--blocking")
            new = second.split()[1]
            self.assertIn(f"[{old}] → sam: Prune Docker?", second, "the confirmation lists the open ask to check")
            self.assertIn(f"withdraw <id> --by {new}", second)
            rung = len(self.fake.rung)
            self.assertIn(f"withdrew {old}: superseded by {new}", self.hq("withdraw", old, "--by", new))
            self.assertEqual(len(self.fake.rung), rung, "nobody is rung")
            self.assertEqual([a["id"] for a in self.as_json("asks")], [int(new)])
            self.assertIn("already closed", self.hq("withdraw", old, code=1))
            third = self.hq("ask", "Prune all Docker images?", "--supersedes", new)
            self.assertIn(f"withdrew {new}: superseded by", third)
            self.assertIn("Your other open asks: none.", third)
            self.assertEqual(self.hq("msg", "read").count("Prune"), 0, "the asker gets no message")
        self.assertEqual([a["question"] for a in self.as_json("asks")], ["Prune all Docker images?"])
        with self.agent("mobile", "other-s"):
            mine = str(self.as_json("asks")[0]["id"])
            self.assertIn("you withdraw only your own", self.hq("withdraw", mine, code=1))
            self.assertIn("you withdraw only your own", self.hq("ask", "Mine?", "--supersedes", mine, code=1))
        self.assertEqual(len(self.as_json("asks")), 1, "a refused supersede files nothing")

    def test_question_to_an_agent_is_answered_by_that_agent_only(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        with self.agent("studio", "cf-s"):
            ask = self.hq("ask", "API shape?", "--to", f"hub/{oid}").split()[1]
        with self.agent("mobile", "m"):
            self.assertIn(f"was for hub/{oid}", self.hq("answer", ask, "x", code=1))
        with self.agent("hub", "lead-s"):
            self.assertIn(f"as hub/{oid}", self.hq("answer", ask, "JSON"))

    def test_session_gone_without_done_is_stalled(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live.pop("cf-s", None)
        self.assertEqual(self.member(oid, "studio")["state"], "stopped")
        self.assertEqual(self.as_json("orch", "show", oid)["health"], "stalled")

    def test_skills_say_human_for_the_person(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("pause", "waiting on the person", "--on", "human")
            self.assertEqual(self.as_json("orch", "show")["members"][0]["paused"]["on"], "sam")

    def test_everyone_paused_is_paused_not_stalled(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
            self.hq("pause", "waiting on Sam", "--on", "sam")
        with self.agent("studio", "cf-s"):
            self.hq("pause", "no reply from hub in 1h")
        self.fake.live.clear()
        o = self.as_json("orch", "show", oid)
        self.assertEqual(o["health"], "paused")
        self.assertEqual(o["members"][0]["paused"]["on"], "sam")

    def test_harness_that_cannot_answer_reads_unknown_not_stalled(self):
        oid = self.start_orch()

        def broken():
            raise core.HQError("claude not found")
        self.fake.sessions = broken
        o = self.as_json("orch", "show", oid)
        self.assertEqual(o["members"][0]["state"], "unknown")
        self.assertEqual(o["health"], "active")

    def test_sessions_outside_orchestrations_show_on_the_wall(self):
        self.start_orch()
        self.fake.live["loose"] = "blocked"
        loose = self.as_json("orchs")["sessions"]
        self.assertEqual([(s["session"], s["state"]) for s in loose], [("loose", "blocked")])


class LeftHanging(HQTest):
    """A member whose turn ended waiting on the person, with no ask, gets one filed from its last message."""

    def setUp(self):
        super().setUp()
        self.oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["lead-s"] = "busy"

    def said(self, session: str, *texts: str):
        path = Path(os.environ["HQ_HOME"]) / f"{session}.jsonl"
        rows = [{"type": "user", "message": {"role": "user", "content": "go"}}]
        rows += [{"type": "assistant", "uuid": f"u{n}", "message": {"role": "assistant",
                  "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": t}]}}
                 for n, t in enumerate(texts)]
        rows.append({"type": "assistant", "uuid": "tool", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.fake.transcripts[session] = path

    def asks(self):
        return self.as_json("asks")

    def test_a_blocked_member_with_no_ask_gets_one_from_its_last_message(self):
        self.said("cf-s", "Working on it.", "Should I deploy to prod or wait for review?")
        self.fake.live["cf-s"] = "blocked"
        [a] = self.asks()
        self.assertEqual((a["from"], a["question"], a["blocking"], a["auto"], a["orch"]),
                         (f"studio/{self.oid}", "Should I deploy to prod or wait for review?", True, True, self.oid))
        self.assertIn("filed by hq from its last message", self.hq("asks"))
        self.assertEqual(len(self.asks()), 1, "filed once")
        self.assertEqual(self.fake.rung + self.fake.resumed, [], "nobody is rung by the sweep")
        # The answer reaches the member and wakes it, like any answer.
        self.fake.live["cf-s"] = "done"
        self.assertIn(f"→ studio/{self.oid}", self.hq("answer", str(a["id"]), "wait for review"))
        self.assertEqual([s for s, _ in self.fake.rung], ["cf-s"])
        # Still blocked on the same message (say the ring did not start a turn): never filed again.
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual(self.asks(), [])
        # Its next turn ends hanging on a new message: that one is filed.
        self.said("cf-s", "Review is in. Merge now?")
        self.assertEqual([a["question"] for a in self.asks()], ["Review is in. Merge now?"])

    def test_members_that_asked_paused_stood_down_or_are_working_are_left_alone(self):
        self.said("cf-s", "Which bucket?")
        self.fake.live["cf-s"] = "busy"
        self.assertEqual(self.asks(), [], "working")
        self.fake.live["cf-s"] = "done"
        self.assertEqual(self.asks(), [], "idle, not waiting on the person")
        self.fake.live["cf-s"] = "blocked"
        with self.agent("studio", "cf-s"):
            self.hq("ask", "Which bucket, shared or new?")
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual([a["question"] for a in self.asks()], ["Which bucket, shared or new?"], "it asked itself")
        self.hq("answer", str(self.asks()[0]["id"]), "shared")
        with self.agent("studio", "cf-s"):
            self.hq("pause", "waiting on the lead", "--on", f"hub/{self.oid}")
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual(self.asks(), [], "paused")
        with self.agent("studio", "cf-s"):
            self.hq("done", "shipped")
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual(self.asks(), [], "stood down")

    def test_no_transcript_files_nothing(self):
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual(self.asks(), [])


class Stalled(HQTest):
    """An orchestration gone quiet with nothing working or waiting on the person: its lead alone is reminded,
    once per stall."""

    def setUp(self):
        super().setUp()
        self.t0 = time.time()
        self.oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live.update({"lead-s": "idle", "cf-s": "idle"})

    def later(self, minutes: float) -> None:
        os.environ["HQ_NOW"] = str(self.t0 + minutes * 60)

    def ping(self, minutes: float) -> list[str]:
        from hq import stall
        self.later(minutes)
        return stall.ping()

    def pings(self) -> list[dict]:
        return [e for e in core.events() if e.get("kind") == "stall"]

    def test_the_lead_alone_is_reminded_once_per_stall(self):
        self.assertEqual(self.ping(10), [], "not quiet for 15 minutes yet")
        notes = self.ping(16)
        self.assertEqual(len(notes), 1, notes)
        self.assertEqual([s for s, _ in self.fake.rung], ["lead-s"], "the lead only, never a member")
        self.assertIn(f"hub/{self.oid}", self.fake.rung[0][1])
        self.assertIn("ended its turn properly", self.fake.rung[0][1])
        [p] = self.pings()
        self.assertEqual((p["orch"], p["to"]), (self.oid, f"hub/{self.oid}"))
        self.fake.live["lead-s"] = "idle"            # its turn ended without a word
        self.assertEqual(self.ping(40), [], "once per stall")
        self.assertEqual(self.ping(120), [], "still the same stall")
        # New activity, then quiet again: a new stall.
        with self.agent("studio", "cf-s"):
            self.hq("status", "waiting for review")
        self.fake.live["cf-s"] = "idle"
        self.assertEqual(self.ping(125), [], "active again")
        self.assertEqual(len(self.ping(140)), 1)
        self.assertEqual(len(self.pings()), 2)
        self.assertIn(f"hq/stall  stall: hub/{self.oid}: quiet", self.hq("orch", "show", self.oid))

    def test_a_lead_the_ring_cannot_reach_is_asked_about_instead(self):
        """A lead in an open Terminal tab is never rung: the person is asked to reach it, once."""
        self.fake.kinds["lead-s"] = "interactive"
        notes = self.ping(16)
        self.assertEqual(self.fake.rung, [], "an interactive session is not rung")
        [a] = self.as_json("asks")
        self.assertEqual(a["from"], f"hub/{self.oid}")
        self.assertIn("could not wake its lead", a["question"])
        self.assertIn("hq bring lead-s", a["question"])
        self.assertTrue(any("asked" in n for n in notes), notes)
        self.assertEqual(self.ping(40), [], "the open ask holds it: not asked again")
        self.assertEqual(len(self.as_json("asks")), 1)

    def test_a_lead_with_no_session_is_asked_about(self):
        core.append({"kind": "orch.start", "orch": "rev-1", "title": "Review: x", "description": "",
                     "accent": "#5cc8ff", "lead": "api/rev-1"})
        core.append({"kind": "orch.member", "orch": "rev-1", "address": "api/rev-1", "role": "lead",
                     "harness": None, "session": None})
        self.fake.live["lead-s"] = "busy"            # the other orchestration is at work
        self.ping(16)
        [a] = [a for a in self.as_json("asks") if a["from"] == "api/rev-1"]
        self.assertIn("it has no session", a["question"])
        self.assertEqual(self.fake.resumed, [])

    def test_the_once_per_stall_rule_is_in_the_log(self):
        """A restarted cockpit reads the same log: the ping it already sent stays sent."""
        self.ping(16)
        self.fake.live["lead-s"] = "idle"
        from importlib import reload
        from hq import stall
        reload(stall)
        self.later(60)
        self.assertEqual(stall.ping(), [])

    def test_nothing_is_pinged_while_something_works_or_waits_on_the_person(self):
        self.fake.live["cf-s"] = "busy"
        self.assertEqual(self.ping(16), [], "a member at work")
        self.fake.live["cf-s"] = "blocked"
        self.assertEqual(self.ping(16), [], "a member's turn ended needing the person")
        self.fake.live["cf-s"] = "idle"
        self.fake.live["lead-s"] = "busy"
        self.assertEqual(self.ping(16), [], "the lead at work")
        self.fake.live["lead-s"] = "idle"
        with self.agent("studio", "cf-s"):
            self.hq("ask", "Ship to prod?")
        self.fake.live["cf-s"] = "idle"
        self.assertEqual(self.ping(40), [], "an open question to the person")
        self.hq("answer", str(self.as_json("asks")[0]["id"]), "yes")
        with self.agent("studio", "cf-s"):
            self.hq("pause", "waiting for Sam's sign-off", "--on", "sam")
        self.fake.live.update({"lead-s": "idle", "cf-s": "idle"})
        self.assertEqual(self.ping(80), [], "a member paused on the person")
        self.assertEqual(self.pings(), [])

    def test_a_harness_that_cannot_be_listed_counts_as_working(self):
        def broken():
            raise core.HQError("claude not found")
        self.fake.sessions = broken
        self.assertEqual(self.ping(16), [])
        self.assertEqual(self.pings(), [])

    def test_ended_queued_and_leads_that_stood_down_are_never_pinged(self):
        # A lead's done ends the orchestration; a done record alone (an older log) is skipped too.
        core.append({"kind": "done", "orch": self.oid, "from": f"hub/{self.oid}", "summary": "shipped"})
        self.assertEqual(self.ping(16), [], "the lead stood down")
        core.append({"kind": "orch.start", "orch": "queued-1", "title": "From Linear", "description": "",
                     "accent": "#5cc8ff", "lead": "api/queued-1", "received": True})
        core.append({"kind": "orch.member", "orch": "queued-1", "address": "api/queued-1", "role": "lead",
                     "harness": "claude", "session": "api-s"})
        self.fake.live["api-s"] = "idle"
        self.assertEqual(self.ping(40), [], "waiting for the person's Start")
        self.hq("orch", "end", "--orch", self.oid, "done")
        self.assertEqual(self.ping(80), [])
        self.assertEqual(self.pings(), [])

    def test_a_harness_with_its_own_words_is_read_through_hq_state_only(self):
        """Not Claude: a profile whose list says running / waiting / idle (and words hq does not know)."""
        fake = self.fake

        class Other(FakeHarness):
            name = "codex"

            def sessions(self):
                return [Session("codex", s, s[:8], "/tmp", s, "background", st, process=proc)
                        for s, (st, proc) in self.rows.items()]

            def ring(self, session, prompt):
                if session.state != "idle":
                    return None
                self.rung.append((session.session, prompt))
                return "rang"

        other = Other()
        harness.ADAPTERS["codex"] = other
        core.append({"kind": "orch.member", "orch": self.oid, "from": f"hub/{self.oid}",
                     "address": f"engine/{self.oid}", "role": "engine", "harness": "codex", "session": "cx-s"})
        with mock.patch.object(harness, "enabled", return_value=["claude", "codex"]):
            for words, expect in (((("running", "running")), 0), (("waiting", "idle"), 0),
                                  (("thinking", None), 0), (("idle", "running"), 0), (("idle", None), 1)):
                other.rows = {"cx-s": words}
                fake.live.update({"lead-s": "idle", "cf-s": "idle"})
                self.assertEqual(len(self.ping(16)), expect, words)
        self.assertEqual([s for s, _ in fake.rung], ["lead-s"], "the lead, through its own adapter")
        self.assertEqual(other.rung, [], "a member on the other harness is never pinged")


class Housekeeping(HQTest):
    """Hourly: one tool-less headless turn reads every active orchestration and its concerns reach the leads."""

    def setUp(self):
        super().setUp()
        self.turns: list[dict] = []
        self.answer = "[]"

        def run_turn(prompt, cwd, model, tools, env):
            self.turns.append({"prompt": prompt, "model": model, "tools": tools})
            return self.answer
        self.fake.run_turn = run_turn
        self.a = self.start_orch("hub", "lead-s", "Add New button")

    def run_it(self, *flags: str) -> str:
        return self.hq("housekeep", *flags)

    def messages(self):
        return [e for e in core.events() if e.get("kind") == "message" and e["from"] == "hq/housekeeping"]

    def test_fewer_than_two_orchestrations_spend_nothing(self):
        self.assertIn("skipped: 1 active orchestration", self.run_it())
        self.assertEqual(self.turns, [])

    def test_a_concern_reaches_both_leads_once(self):
        b = self.start_orch("web", "lead-w", "Redo the New button")
        self.answer = f'Here: [{{"orchs": ["{self.a}", "{b}"], "concern": "Both change the New button."}}]'
        out = self.run_it()
        [turn] = self.turns
        self.assertEqual((turn["tools"], turn["model"]), ([], None), "no tools; the profile's model")
        self.assertIn("Redo the New button", turn["prompt"])
        self.assertEqual(sorted(m["to"] for m in self.messages()), sorted([f"hub/{self.a}", f"web/{b}"]))
        self.assertIn(f"Possible overlap with {b}", out)
        self.assertNotIn("studio", out)
        self.assertEqual(self.run_it().count("skipped: nothing changed"), 1)
        self.assertEqual(len(self.turns), 1, "nothing changed: no turn")
        # Something changed and the turn says the same again: it is not sent twice.
        with self.agent("web", "lead-w"):
            self.hq("status", "restyling the button")
        self.run_it()
        self.assertEqual(len(self.turns), 2)
        self.assertIn(f"- {min(self.a, b)} and {max(self.a, b)}", self.turns[1]["prompt"], "told what it raised")
        self.assertEqual(len(self.messages()), 2, "never re-flagged")

    def test_members_are_never_written_to(self):
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        b = self.start_orch("web", "lead-w", "Redo the New button")
        self.answer = f'[{{"orchs": ["{self.a}", "{b}", "nope"], "concern": "Same button."}}, ' \
                      f'{{"orchs": ["{b}"], "concern": "alone"}}]'
        self.run_it()
        self.assertEqual(sorted(m["to"] for m in self.messages()), sorted([f"hub/{self.a}", f"web/{b}"]))

    def test_a_concern_names_one_pair_and_a_pair_is_raised_once(self):
        b = self.start_orch("web", "lead-w", "Redo the New button")
        c = self.start_orch("ops", "lead-o", "Button analytics")
        self.answer = (f'[{{"orchs": ["{self.a}", "{b}", "{c}"], "concern": "All three touch the button."}}, '
                       f'{{"orchs": ["{self.a}", "{b}"], "concern": "Both change the New button."}}, '
                       f'{{"orchs": ["{b}", "{self.a}"], "concern": "The same pair again."}}]')
        self.run_it()
        self.assertEqual(sorted(m["to"] for m in self.messages()), sorted([f"hub/{self.a}", f"web/{b}"]),
                         "three at once and the repeated pair are dropped")
        self.assertEqual({m["title"] for m in self.messages()}, {f"Possible overlap with {b}",
                                                                 f"Possible overlap with {self.a}"})

    def test_the_cockpit_runs_it_once_an_hour(self):
        from hq import housekeep
        housekeep._tried = 0.0
        self.start_orch("web", "lead-w", "Redo the New button")
        housekeep.tick()
        self.assertEqual(len(self.turns), 1)
        with self.agent("web", "lead-w"):
            self.hq("status", "something changed")
        housekeep.tick()
        self.assertEqual(len(self.turns), 1, "within the hour")
        os.environ["HQ_NOW"] = str(time.time() + 3700)
        housekeep._tried = 0.0                  # a restarted cockpit: the hour is read from the log
        housekeep.tick()
        self.assertEqual(len(self.turns), 2)

    def test_a_dry_run_sends_and_records_nothing(self):
        b = self.start_orch("web", "lead-w", "Redo the New button")
        self.answer = f'[{{"orchs": ["{self.a}", "{b}"], "concern": "Both change the New button."}}]'
        out = self.run_it("--dry-run")
        self.assertIn(f"would send to hub/{self.a}", out)
        self.assertEqual(self.messages(), [])
        self.assertFalse(any(e.get("kind") == "housekeep" for e in core.events()))
        self.run_it("--dry-run")
        self.assertEqual(len(self.turns), 2, "a dry run never counts as the last run")

    def test_the_turn_runs_through_the_profile_with_no_tools(self):
        """Any harness: the profile's headless command, its no-tools option and its model; never a hardcoded CLI."""
        profile = harness.profiles()["claude"]
        managed = harness.Managed(profile)
        seen = []
        managed._run_argv = lambda verb, argv, cwd, timeout, env=None: seen.append(argv) or "[]"
        managed.run_turn("look", "/tmp", None, [], {})
        managed.run_turn("listen", "/tmp", "sonnet", ["mcp__linear__list"], {})
        self.assertEqual(seen[0], ["claude", "-p", "look", "--model", "haiku", "--tools", "", "--strict-mcp-config",
                                   "--no-session-persistence"])
        self.assertEqual(seen[1], ["claude", "-p", "listen", "--model", "sonnet", "--allowedTools",
                                   "mcp__linear__list", "--no-session-persistence"])
        bare = harness.Managed({**profile, "name": "other", "binary": "other", "options": {}, "headless": {}})
        with self.assertRaises(HQError):
            bare.run_turn("look", "/tmp", None, [], {})


class Doorbell(HQTest):
    def setup_member(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["cf-s"] = "busy"
        return oid

    def test_mail_to_a_stopped_member_resumes_it(self):
        oid = self.setup_member()
        self.fake.live.pop("cf-s")
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "next step", "go")
        self.assertIn(f"woke studio/{oid}", out)
        seq = out.split()[1]
        self.assertEqual(self.fake.resumed[0][0], "cf-s")
        self.assertIn(f"hq msg read {seq}", self.fake.resumed[0][1])

    def test_mail_to_an_idle_member_rings_it(self):
        oid = self.setup_member()
        self.fake.live["cf-s"] = "done"          # Claude: the turn finished, the session is open
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "next step", "go")
        self.assertIn("rang session", out)
        self.assertEqual([s for s, _ in self.fake.rung], ["cf-s"])
        self.assertEqual(self.fake.resumed, [])

    def quiet(self, session, seconds_ago):
        """Its transcript last written, and its window last typed in, this long ago."""
        from hq import doorbell
        path = Path(self.tmp.name, f"{session}.jsonl")
        path.touch()
        self.fake.transcripts[session] = path
        then = time.time() - seconds_ago
        os.utime(path, (then, then))
        doorbell.typed(session)
        marks = json.loads(Path(self.tmp.name, "typed.json").read_text())
        marks[session] = then
        Path(self.tmp.name, "typed.json").write_text(json.dumps(marks))

    def test_a_ring_that_restarts_a_session_waits_until_it_is_quiet(self):
        """A restart drops the cockpit window: never while the transcript moves or someone types there."""
        from hq import doorbell
        oid = self.setup_member()
        self.fake.restart_ring = True
        self.fake.live["cf-s"] = "done"
        self.quiet("cf-s", 60)                                      # Sam typed a minute ago
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "next step", "go")
            second = self.hq("msg", "send", f"studio/{oid}", "and this", "too").split()[1]
        self.assertIn("rung once its session has been quiet for 5m", out)
        self.assertEqual(doorbell.ring_quiet(), [])
        self.assertEqual(self.fake.restarted, [], "not restarted while in use")
        self.quiet("cf-s", 301)
        self.assertIn(f"woke studio/{oid}", " ".join(doorbell.ring_quiet()))
        self.assertEqual([x for x, _ in self.fake.restarted], ["cf-s"], "rung once for both messages")
        self.assertIn(f"hq msg read {second}", self.fake.restarted[0][1], "with the newest")
        self.fake.live["cf-s"] = "done"
        self.assertEqual(doorbell.ring_quiet(), [], "once per message")
        with self.agent("hub", "lead-s"):                           # quiet now: the next message rings at once
            self.assertIn("restarted quiet session", self.hq("msg", "send", f"studio/{oid}", "c", "d"))
        self.assertEqual(len(self.fake.restarted), 2)

    def test_a_queue_that_fails_falls_back_to_a_restart_once_quiet(self):
        from hq import doorbell
        oid = self.setup_member()
        self.fake.queues = self.fake.queue_fails = True
        self.quiet("cf-s", 10)
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "next step", "go")
        self.assertIn("could not queue the notice", out)
        self.assertEqual(doorbell.ring_quiet(), [])
        self.quiet("cf-s", 301)
        self.assertIn(f"woke studio/{oid}", " ".join(doorbell.ring_quiet()))
        self.assertEqual([x for x, _ in self.fake.restarted], ["cf-s"])
        self.assertEqual(doorbell.ring_quiet(), [], "once")

    def test_unread_mail_never_restarts_a_session_whose_queue_took_it_or_was_never_asked(self):
        """Mail from before queues existed, or mail a queue took, is no reason to restart anyone."""
        from hq import doorbell
        oid = self.setup_member()
        self.fake.queues = True
        self.fake.live["cf-s"] = "done"
        self.quiet("cf-s", 3600)
        os.environ["HQ_NO_RING"] = "1"
        with self.agent("hub", "lead-s"):
            self.hq("msg", "send", f"studio/{oid}", "old", "never rung")
        os.environ.pop("HQ_NO_RING")
        with self.agent("hub", "lead-s"):
            self.hq("msg", "send", f"studio/{oid}", "new", "queued")
        self.assertEqual(doorbell.ring_quiet(), [])
        self.assertEqual(self.fake.restarted, [])

    def test_a_harness_with_a_queue_gets_the_notice_while_working_or_typed_in(self):
        """Nothing restarts, so neither a turn in progress nor the person typing in its window holds it."""
        from hq import doorbell
        oid = self.setup_member()
        self.fake.queues = True
        doorbell.typed("cf-s")
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "next step", "go")
        self.assertIn(f"queued the notice for studio/{oid}", out)
        self.assertEqual([s for s, _ in self.fake.queued], ["cf-s"])
        self.assertIn("msg_read", self.fake.queued[0][1])
        self.assertEqual((self.fake.stopped, self.fake.resumed, self.fake.rung), ([], [], []))

    def test_a_member_continues_in_a_new_session_that_catches_up_from_the_old_transcript(self):
        """Sam's member is out of context: one click gives it a fresh session with the same address."""
        from hq import actions, orch as orch_mod
        oid = self.setup_member()
        old = Path(self.tmp.name, "cf-s.jsonl")
        old.write_text('{"type":"user"}\n')
        self.fake.transcripts["cf-s"] = old
        out = actions.BY_NAME["member.continue"].run({"orch": oid, "member": f"studio/{oid}"})
        new = out["session"]
        launched = self.fake.launched[-1]
        self.assertEqual((launched["cwd"], launched["worktree"]), (os.path.realpath("/tmp"), None), "its own folder")
        self.assertEqual(launched["env"]["HQ_ADDRESS"], f"studio/{oid}")
        self.assertIn(f"catch up on the previous thread, session cf-s (its transcript: {old.resolve()})", launched["prompt"])
        self.assertEqual(orch_mod.get(oid).members[f"studio/{oid}"].session, new, "same address, new session")
        self.assertEqual(self.fake.stopped, ["cf-s"], "the old session is stopped")
        with self.agent("studio", new):
            self.assertIn(f"studio/{oid}", self.hq("whoami"), "the new session is the member")
        with self.agent("studio", "cf-s"):
            self.assertNotIn(f"studio/{oid}", self.hq("whoami"), "the old one gave up the address")

    def test_mail_to_a_running_member_does_not_resume_it(self):
        oid = self.setup_member()
        with self.agent("hub", "lead-s"):
            self.hq("msg", "send", f"studio/{oid}", "next step", "go")
        self.assertEqual(self.fake.resumed, [])

    def test_paused_in_a_session_that_cannot_be_rung_is_left_to_its_next_turn(self):
        oid = self.setup_member()
        with self.agent("studio", "cf-s"):
            self.hq("pause", "waiting")
        self.fake.live["cf-s"] = "blocked"
        with self.agent("hub", "lead-s"):
            out = self.hq("msg", "send", f"studio/{oid}", "here", "go")
        self.assertEqual((self.fake.resumed, self.fake.rung), ([], []))
        self.assertIn("reads the mail on its next turn", out)

    def test_paused_and_stopped_member_is_resumed_by_an_answer(self):
        self.setup_member()
        with self.agent("studio", "cf-s"):
            ask = self.hq("ask", "ok to deploy?", "--blocking").split()[1]
            self.hq("pause", "waiting on Sam", "--on", "sam")
        self.fake.live.pop("cf-s")
        self.hq("answer", ask, "yes")
        self.assertEqual([s for s, _ in self.fake.resumed], ["cf-s"])

    def test_wake_resumes_every_stopped_member(self):
        oid = self.setup_member()
        self.fake.live.clear()
        with self.agent("mobile", "sam-terminal"):
            self.fake.live.pop("sam-terminal", None)
            out = self.hq("wake", oid)
        self.assertEqual(sorted(s for s, _ in self.fake.resumed), ["cf-s", "lead-s"])
        self.assertIn("woke", out)

    def test_claude_queues_into_a_running_background_session_and_resumes_a_stopped_one(self):
        """Claude lists a stopped background session with no status and state blocked (a member that
        ended its turn after `hq pause`). That one is resumed. One whose process runs, idle, busy or
        waiting on a permission prompt, takes the notice in its own queue: nothing is stopped. A session
        open in a Terminal tab is left to the person there."""
        calls, delivered = [], []

        class Recorded(harness.Managed):
            def _run(self, verb, cwd=None, timeout=30, env=None, **values):
                calls.append((verb, values.get("session") or values.get("handle")))
                return ""

            def deliver(self, session, text, timeout=30):
                delivered.append(session.session)

        claude = Recorded(harness.profiles()["claude"])
        rows = [{"sessionId": "stopped", "kind": "background", "state": "blocked"},
                {"sessionId": "idle", "kind": "background", "status": "idle", "state": "blocked", "id": "idle"},
                {"sessionId": "busy", "kind": "background", "status": "busy", "state": "working"},
                {"sessionId": "asking", "kind": "background", "status": "waiting", "state": "blocked"},
                {"sessionId": "terminal", "kind": "interactive", "status": "idle"}]
        claude.sessions = lambda: harness.Managed.sessions(type("R", (harness.Managed,), {
            "_run": lambda self, *a, **k: json.dumps(rows)})(claude.p))
        rung = {s.session: claude.ring(s, "mail") for s in claude.sessions()}
        self.assertEqual(rung, {"stopped": "resumed", "idle": "queued", "busy": "queued", "asking": "queued",
                                "terminal": None})
        self.assertEqual(calls, [("resume", "stopped")], "nothing stopped")
        self.assertEqual(delivered, ["idle", "busy", "asking"])

    def test_a_restart_resumes_only_once_the_list_shows_the_process_gone(self):
        """Claude's stop returns before its process ends; a resume then would start a copy."""
        calls, listed = [], [["busy"], ["busy"], []]

        class Recorded(harness.Managed):
            def _run(self, verb, cwd=None, timeout=30, env=None, **values):
                calls.append(verb)
                return ""

            def sessions(self):
                calls.append("list")
                rows = listed.pop(0) if listed else []
                return [Session("claude", "s", "s", "/tmp", "s", "background", "busy", process=p) for p in rows]

        claude = Recorded(harness.profiles()["claude"])
        claude.restart(Session("claude", "s", "s", "/tmp", "s", "background", "idle", process="idle"), "mail")
        self.assertEqual(calls, ["stop", "list", "list", "list", "resume"])

    def test_wake_reaches_a_blocked_member(self):
        oid = self.setup_member()
        with self.agent("studio", "cf-s"):
            self.hq("ask", "which bucket?", "--blocking")
        self.fake.live["cf-s"] = "idle"
        self.assertIn(f"woke studio/{oid}", self.hq("wake", oid))

    def test_sessions_outside_active_orchestrations_are_never_rung(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        self.fake.live.pop("a")
        with self.agent("studio", "c"):
            self.hq("msg", "send", "hub/x", "hi", "body")
        self.assertEqual(self.fake.resumed, [])


class WaitAndAwake(HQTest):
    def test_wait_returns_mail(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            self.hq("msg", "send", "hub/x", "hi", "the body")
        with self.agent("hub", "a"):
            self.assertIn("the body", self.hq("wait", "--max", "1s", "--interval", "0.1"))
            self.assertEqual(self.unread_seqs(), [])

    def test_wait_reports_max_wait_with_exit_2(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
            self.assertIn("max wait reached", self.hq("wait", "--max", "1s", "--interval", "0.2", code=2))

    def test_awake_is_capped_at_an_hour_and_released_on_done(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.assertIn("capped at 60m", self.hq("awake", "2h", "deploy wait"))
            status = self.as_json("awake", "--status")
            self.assertEqual(status["leases"][0]["reason"], "deploy wait")
            self.hq("done", "shipped")
        self.assertFalse(self.as_json("awake", "--status")["awake"])

    def test_awake_refused_on_low_battery(self):
        os.environ["HQ_BATTERY"] = "battery:15"
        with self.agent("hub", "a"):
            self.assertIn("refused: on battery at 15%", self.hq("awake", "30m", "deploy", code=1))

    def test_durations_need_a_unit(self):
        with self.agent("hub", "a"):
            self.assertIn("not a duration", self.hq("awake", "30", "deploy", code=1))


class TimedWakesAndLidMode(HQTest):
    """Sam: agents set a time to wake; lid mode is his toggle; lid closed + toggle off = no wake."""

    NOW = 1_800_000_000.0

    def at(self, offset):
        os.environ["HQ_NOW"] = str(self.NOW + offset)

    def schedule(self, session="sched-s"):
        self.at(0)
        with self.agent("hub", session):
            self.hq("bind", "deploy")
            return self.hq("awake", "30m", "check the deploy", "--at", "+2h")

    def test_wake_is_scheduled_with_the_mac(self):
        self.assertIn("this session is rung then", self.schedule())
        self.assertEqual(self.mac.scheduled, [self.NOW + 7200])
        self.assertEqual(self.as_json("awake", "--status")["wakes"][0]["reason"], "check the deploy")

    def test_due_wake_with_the_lid_open_holds_the_mac_and_rings_the_agent(self):
        self.schedule()
        self.fake.live["sched-s"] = "idle"
        self.at(7200 + 3)
        self.assertTrue(awake.tick())
        status = self.as_json("awake", "--status")
        self.assertEqual(status["leases"][0]["address"], "hub/deploy")
        self.assertEqual(status["wakes"], [])
        self.assertEqual(self.fake.rung[0][0], "sched-s")
        self.assertIn("check the deploy", self.fake.rung[0][1])

    def test_lid_closed_and_lid_mode_off_the_wake_does_not_fire(self):
        self.schedule()
        self.mac.lid = True
        self.at(7200 + 3)
        self.assertFalse(awake.tick())
        self.assertFalse(self.as_json("awake", "--status")["awake"])
        self.assertEqual(self.fake.rung + self.fake.resumed, [])
        skipped = [e for e in core.events() if e["kind"] == "awake.skipped"]
        self.assertEqual(skipped[0]["why"], "lid closed and lid mode off")

    def test_lid_closed_with_lid_mode_on_the_work_keeps_going(self):
        self.schedule()
        cli.typed_at_a_terminal = lambda: True
        self.hq("lid", "on")
        self.assertTrue(self.mac.disabled)
        self.mac.lid = True
        self.at(7200 + 3)
        awake.tick()
        status = self.as_json("awake", "--status")
        self.assertTrue(status["lid_mode"])
        self.assertEqual(status["leases"][0]["reason"], "check the deploy")

    def test_lid_mode_on_takes_kens_fingerprint_every_time(self):
        cli.typed_at_a_terminal = lambda: True
        self.hq("lid", "on")
        self.hq("lid", "off")
        self.hq("lid", "on")
        self.assertEqual(self.mac.asked, 2)

    def test_cancelling_the_fingerprint_leaves_lid_mode_off(self):
        cli.typed_at_a_terminal = lambda: True
        self.mac.fingerprint = False
        self.assertIn("you cancelled", self.hq("lid", "on", code=1))
        self.assertFalse(self.mac.disabled)
        self.assertFalse(self.as_json("awake", "--status")["lid_mode"])

    def test_lid_mode_turns_itself_off_after_ten_idle_minutes(self):
        cli.typed_at_a_terminal = lambda: True
        self.at(0)
        self.hq("lid", "on")
        with self.agent("hub", "a"):
            self.hq("awake", "30m", "long build")
        self.at(25 * 60)
        self.assertTrue(awake.tick())
        self.assertTrue(self.mac.disabled, "held 25 minutes ago is within the hold itself")
        self.at(30 * 60 + 5)
        awake.tick()
        self.assertTrue(self.mac.disabled, "the hold just ended: the 10 minutes start now")
        self.at(40 * 60 + 10)
        self.assertFalse(awake.tick())
        self.assertFalse(self.mac.disabled)
        self.assertIn("10 minutes", self.as_json("awake", "--status")["lid_off_why"])

    def test_turning_lid_mode_off_releases_the_lid_at_once(self):
        cli.typed_at_a_terminal = lambda: True
        self.hq("lid", "on")
        with self.agent("hub", "a"):
            self.hq("awake", "30m", "long build")
            cli.typed_at_a_terminal = lambda: False
            self.hq("lid", "off")              # anyone, agents included, may turn it off
        self.assertFalse(self.mac.disabled)
        self.assertTrue(self.as_json("awake", "--status")["awake"], "the hold itself stays")

    def test_an_agent_cannot_turn_lid_mode_on(self):
        cli.typed_at_a_terminal = lambda: False
        with self.agent("hub", "a"):
            self.assertIn("lid mode is Sam's switch", self.hq("lid", "on", code=1))
        self.assertEqual(self.mac.asked, 0, "no dialog is raised on Sam's screen for an agent")
        self.assertFalse(self.as_json("awake", "--status")["lid_mode"])

    def test_battery_floor_drops_the_hold_and_the_lid(self):
        cli.typed_at_a_terminal = lambda: True
        self.hq("lid", "on")
        with self.agent("hub", "a"):
            self.hq("awake", "30m", "long build")
        os.environ["HQ_BATTERY"] = "battery:12"
        self.assertFalse(awake.tick())
        self.assertFalse(self.mac.disabled)
        self.assertFalse(self.as_json("awake", "--status")["awake"])

    def test_lid_mode_is_not_turned_on_until_hq_can_turn_it_off(self):
        cli.typed_at_a_terminal = lambda: True
        self.mac.granted = False
        self.assertIn("hq admin-grant", self.hq("lid", "on", code=1))
        self.assertEqual(self.mac.asked, 0)

    def test_the_grant_never_includes_turning_lid_mode_on(self):
        grant = mac.grant_text("sam")
        self.assertIn("disablesleep 0", grant)
        self.assertNotIn("disablesleep 1", grant)

    def test_a_wake_the_mac_slept_through_is_reported_missed(self):
        self.schedule()
        self.at(7200 + 3600)
        awake.tick()
        self.assertFalse(self.as_json("awake", "--status")["awake"])
        self.assertTrue(any(e["kind"] == "awake.missed" for e in core.events()))

    def test_release_cancels_pending_wakes(self):
        self.schedule()
        with self.agent("hub", "sched-s"):
            self.hq("awake", "--release")
        self.assertEqual(self.mac.cancelled, [self.NOW + 7200])
        self.assertEqual(self.as_json("awake", "--status")["wakes"], [])

    def test_without_the_admin_grant_the_agent_is_told_how_to_get_it(self):
        self.mac.granted = False
        self.at(0)
        with self.agent("hub", "a"):
            self.assertIn("hq admin-grant", self.hq("awake", "30m", "x", "--at", "+1h", code=1))

    def test_times_parse_as_local_clock_times(self):
        self.at(0)
        when = awake.parse_at("+90m")
        self.assertEqual(when, self.NOW + 5400)
        self.assertGreater(awake.parse_at("07:00"), self.NOW)
        with self.assertRaises(HQError):
            awake.parse_at("tomorrowish")


class Intake(HQTest):
    """Sam: tickets, PRs and channel posts become orchestrations that are received, planned and asked,
    and wait for his Start. Listeners are agnostic; any agent can receive, even the wrong one."""

    def setUp(self):
        super().setUp()
        self.saved_dev = os.environ.get("HQ_DEV_DIR")
        self.dev = Path(self.tmp.name) / "dev"
        for repo in ("hub", "roadtrip", "mobile-app"):
            (self.dev / repo).mkdir(parents=True)
        os.environ["HQ_DEV_DIR"] = str(self.dev)
        Path(self.tmp.name, "config.toml").write_text('[intake]\nreceiver = "hub"\n')

    def tearDown(self):
        if self.saved_dev is None:
            os.environ.pop("HQ_DEV_DIR", None)
        else:
            os.environ["HQ_DEV_DIR"] = self.saved_dev
        super().tearDown()

    def add(self, *flags, code=0, **item):
        item = {"source": "linear", "kind": "ticket", "ref": "MVP-412", "url": "https://linear.app/x/MVP-412",
                "title": "Place card shows week hours", "body": "As a driver …", "meta": {"project": "Road Trip"},
                **item}
        path = Path(self.tmp.name) / "item.json"
        path.write_text(json.dumps(item))
        return self.hq("intake", "add", "--file", str(path), *flags, code=code)

    def test_a_new_item_goes_to_the_named_repo_with_the_guidance_and_launches_a_receiver(self):
        out = self.add(project="roadtrip")
        self.assertIn("linear:MVP-412: received", out)
        message = [e for e in core.events() if e.get("kind") == "message"][-1]
        self.assertEqual((message["to"], message["from"]), ("roadtrip", "hq/intake"))
        self.assertIn("`orch_receive` (intake linear:MVP-412", message["body"])
        self.assertIn("Do not change code", message["body"])
        launched = self.fake.launched[-1]
        self.assertEqual(launched["cwd"], str(self.dev / "roadtrip"))
        self.assertNotIn("HQ_ADDRESS", launched["env"])        # unbound, so it can claim the work
        self.assertIn(f"hq msg claim {message['seq']}", launched["prompt"])
        self.assertIn("linear:MVP-412: unchanged", self.add(project="roadtrip"))
        self.assertEqual(len(self.fake.launched), 1)

    def test_a_source_name_that_is_not_a_repo_goes_to_one_mcp(self):
        self.add(project="Road Trip")
        self.assertEqual([e for e in core.events() if e.get("kind") == "message"][-1]["to"], "hub")

    def test_seed_records_the_backlog_and_launches_nothing_until_received_by_hand(self):
        self.assertIn("seeded", self.add("--seed"))
        self.assertEqual(self.fake.launched, [])
        self.assertIn("unchanged", self.add())
        self.assertIn("Nothing received yet", self.hq("intake", "list"))
        self.assertIn("received", self.hq("intake", "receive", "linear:MVP-412"))
        self.assertEqual(len(self.fake.launched), 1)
        self.assertIn("already received", self.hq("intake", "receive", "linear:MVP-412", code=1))

    def test_dry_run_records_nothing(self):
        self.assertIn("would-receive", self.add("--dry-run"))
        self.assertEqual([e for e in core.events() if e.get("kind", "").startswith("intake")], [])

    def test_bot_prs_and_hq_branches_are_not_reviewed(self):
        pr = dict(source="github", kind="pr", ref="example-org/studio#88", project="studio")
        self.assertIn("skipped", self.add(**pr, meta={"author": "dependabot[bot]", "branch": "deps/x"}))
        self.assertIn("skipped", self.add(**pr, meta={"author": "tester", "branch": "worktree-hq-nav-07b4"}))
        self.assertIn("received", self.add(**pr, meta={"author": "tester", "branch": "feature/x"}))

    def test_received_orchestration_plans_queues_and_starts_on_the_person(self):
        self.add(project="hub")
        seq = [e for e in core.events() if e.get("kind") == "message"][-1]["seq"]
        with self.agent("hub", "recv-s"):                  # the receiver: the wrong project, as it happens
            self.hq("msg", "claim", str(seq))
            data = self.as_json("orch", "receive", "--intake", "linear:MVP-412", "--title", "Week hours",
                                "--description", "Show week hours on the place card", "--lead", "roadtrip",
                                "--member", "mobile-app")
            self.hq("unbind")
        oid = data["id"]
        o = self.as_json("orch", "show", oid)
        self.assertEqual((o["health"], o["received"], o["intake"]["ref"]), ("received", True, "MVP-412"))
        self.assertEqual([m["address"] for m in o["members"]], [f"roadtrip/{oid}"])   # the receiver is not in it
        lead_prompt = self.fake.launched[-1]["prompt"]
        self.assertEqual(self.fake.launched[-1]["model"], "opus")
        self.assertIn("worker-selection", lead_prompt)
        self.assertIn("RECEIVED, not started", lead_prompt)
        self.assertIn("`intake_show` (key linear:MVP-412)", lead_prompt)
        self.assertIn("mobile-app", lead_prompt)
        lead_session = [s for s in self.fake.live if s.startswith("launched-")][-1]
        with self.agent("roadtrip", lead_session):
            self.hq("orch", "add", "mobile-app", "--cwd", str(self.dev / "mobile-app"), "--launch")
            self.hq("ask", "Week starts Monday or Sunday?")
            self.hq("pause", "planned; waiting for Sam to start", "--on", "sam")
        self.assertIn("RECEIVED, not started", self.fake.launched[-1]["prompt"])
        self.assertIn("received", self.add(project="hub", ref="MVP-413"))   # another item meanwhile
        self.assertIn("updated", self.add(project="hub", body="As a driver, with holidays"))
        update = [e for e in core.events() if e.get("kind") == "message"][-1]
        self.assertEqual(update["to"], f"@{oid}")
        self.fake.live[lead_session] = "idle"
        self.assertIn(f"woke roadtrip/{oid}", self.hq("orch", "go", oid))
        o = self.as_json("orch", "show", oid)
        self.assertNotEqual(o["health"], "received")
        self.assertIsNotNone(o["go"])
        self.assertIn("not waiting to start", self.hq("orch", "go", oid, code=1))


class StartedForOthers(HQTest):
    """Sam: any agent can kick off an orchestration I ask for, led by a new session in the project I name,
    whether or not that agent takes part. It is not intake: nothing waits for my Start."""

    def setUp(self):
        super().setUp()
        self.saved_dev = os.environ.get("HQ_DEV_DIR")
        self.dev = Path(self.tmp.name) / "dev"
        for repo in ("hub", "studio", "mobile"):
            (self.dev / repo).mkdir(parents=True)
        os.environ["HQ_DEV_DIR"] = str(self.dev)

    def tearDown(self):
        if self.saved_dev is None:
            os.environ.pop("HQ_DEV_DIR", None)
        else:
            os.environ["HQ_DEV_DIR"] = self.saved_dev
        super().tearDown()

    def test_any_agent_starts_one_led_by_a_new_session_and_stays_out(self):
        oid = self.start_orch("hub", "busy-s", "Something else")      # the starter is busy in its own
        with self.agent("hub", "busy-s"):
            data = self.as_json("orch", "start", "--title", "Share for discussion", "--description", "Share a cut",
                                "--lead", "studio", "--member", "mobile", "--brief", "Sam wants a share link.")
            self.assertEqual(self.as_json("whoami")["address"], f"hub/{oid}", "the starter stays where it was")
        o = self.as_json("orch", "show", data["id"])
        self.assertEqual([m["address"] for m in o["members"]], [f"studio/{data['id']}"])
        self.assertFalse(o["received"])
        launched = self.fake.launched[-1]
        self.assertEqual(launched["env"]["HQ_ADDRESS"], f"studio/{data['id']}")
        self.assertIn(f"started by hub/{oid}", launched["prompt"])
        self.assertIn("mobile", launched["prompt"])
        self.assertIn("hq msg read", launched["prompt"])
        with self.agent("studio", data["session"]):
            self.assertIn("Sam wants a share link.", self.hq("msg", "read"))

    def test_an_agent_in_no_orchestration_can_start_one_for_its_own_project(self):
        with self.agent("studio", "terminal-s"):
            data = self.as_json("orch", "start", "--title", "T", "--description", "D", "--lead", "studio")
            self.assertEqual(self.as_json("whoami")["address"], "studio")
        self.assertNotEqual(data["session"], "terminal-s", "the lead is a new session, not the caller")

    def test_lead_flags_need_lead_and_an_unknown_lead_says_so(self):
        with self.agent("hub", "s"):
            self.assertIn("goes with --lead",
                          self.hq("orch", "start", "--title", "T", "--description", "D", "--member", "x", code=1))
            self.assertIn("no folder found",
                          self.hq("orch", "start", "--title", "T", "--description", "D", "--lead", "nowhere", code=1))

    def test_receive_says_it_is_for_intake_only(self):
        self.assertIn("intake items only", self.hq("orch", "receive", "--help"))


class ProfileOnlyHarness(HQTest):
    """Sam: another agent CLI is a config step. A CLI hq has no code for, described only by a profile in
    ~/.hq/harnesses, is launched, listed, rung and stopped like Claude Code."""

    PROFILE = """
name = "fake"
binary = [{python}, {script}]
style = "managed"
session_env = "FAKECLI_SESSION"
can = ["list", "launch", "resume", "stop", "ring"]

[commands]
list     = ["ls"]
launch   = ["new", "{{name}}", "{{env_json}}", "{{prompt}}"]
resume   = ["continue", "{{session}}", "{{prompt?}}"]
stop     = ["kill", "{{handle}}"]
ring     = ["say", "{{handle}}", "{{prompt}}"]

[launch]
handle_regex = "started ([0-9a-f]{{6}})"

[list]
session = "chat"
handle = ["short"]
cwd = "dir"
name = "title"
kind = "mode"
state = ["activity"]
"""

    def setUp(self):
        super().setUp()
        folder = Path(self.tmp.name, "harnesses")
        folder.mkdir()
        script = ROOT / "tests" / "fixtures" / "fakecli.py"
        (folder / "fake.toml").write_text(self.PROFILE.format(python=json.dumps(sys.executable),
                                                              script=json.dumps(str(script))))
        Path(self.tmp.name, "config.toml").write_text('[harnesses]\nenabled = ["claude", "fake"]\n')
        self.state_file = Path(self.tmp.name, "fakecli.json")
        os.environ["FAKECLI_STATE"] = str(self.state_file)
        self.work = Path(self.tmp.name, "cf")
        self.work.mkdir()

    def tearDown(self):
        os.environ.pop("FAKECLI_STATE", None)
        os.environ.pop("FAKECLI_SESSION", None)
        super().tearDown()

    def chats(self) -> dict:
        return json.loads(self.state_file.read_text())

    def test_launch_list_ring_and_stop_with_no_code_of_its_own(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            out = self.hq("orch", "add", "studio", "--harness", "fake", "--launch", "--cwd", str(self.work))
        self.assertIn("launched fake session", out)
        (chat,) = self.chats().values()
        self.assertEqual(chat["env"]["HQ_ADDRESS"], f"studio/{oid}", "the member's address reaches it")
        self.assertIn("hq msg read", chat["heard"][0], "its kickoff")

        live = [s for s in harness.all_sessions()[0] if s.harness == "fake"]
        self.assertEqual([(s.session, s.cwd, s.state) for s in live],
                         [(chat["chat"], os.path.realpath(self.work), "idle")])
        member = self.as_json("orch", "show", oid)["members"][1]
        self.assertEqual((member["harness"], member["state"]), ("fake", "idle"))

        os.environ["FAKECLI_SESSION"] = chat["chat"]       # inside its session, hq knows who it is
        self.assertIn(f"studio/{oid}", self.hq("whoami"))
        os.environ.pop("FAKECLI_SESSION")

        with self.agent("hub", "lead-s"):
            self.assertIn("woke studio", self.hq("msg", "send", f"studio/{oid}", "API", "use v2"))
        self.assertIn("hq msg read", self.chats()[chat["chat"]]["heard"][-1], "rung through its own command")

        harness.adapter("fake").stop(live[0])
        self.assertEqual(self.chats(), {})

    def test_what_a_harness_cannot_do_is_refused_plainly(self):
        fake = harness.adapter("fake")
        with self.assertRaises(HQError) as caught:
            fake.command("attach", handle="x")
        self.assertIn("fake cannot attach", str(caught.exception))
        with self.assertRaises(HQError) as caught:
            fake.launch(str(self.work), "n", {}, "p", worktree="tree")
        self.assertIn("cannot take a worktree", str(caught.exception))


class QueueDelivery(HQTest):
    """A harness with its own queue (Claude Code: `claude --resume <id> "<text>"` against a running session)
    takes the notice into the session without restarting it. Its CLI refuses a pipe, so hq runs it in a
    pseudo-terminal and hangs up once the transcript shows the queue took the text."""

    PROFILE = """
name = "queue"
binary = [{python}, {script}]
style = "managed"
transcript = {transcripts}
can = ["ring", "deliver"]

[ring]
kinds = ["background"]

[deliver]
running = ["resume", "{{session}}", "{{text}}"]
pty     = true
taken   = {{ type = "queue-operation", operation = "enqueue", content = "{{text}}" }}
"""

    def setUp(self):
        super().setUp()
        folder = Path(self.tmp.name, "harnesses")
        folder.mkdir()
        self.dir = Path(self.tmp.name, "transcripts")
        self.dir.mkdir()
        (folder / "queue.toml").write_text(self.PROFILE.format(
            python=json.dumps(sys.executable), script=json.dumps(str(ROOT / "tests" / "fixtures" / "queuecli.py")),
            transcripts=json.dumps(str(self.dir / "{session}.jsonl"))))
        os.environ["QUEUECLI_DIR"] = str(self.dir)
        (self.dir / "s1.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")

    def tearDown(self):
        os.environ.pop("QUEUECLI_DIR", None)
        os.environ.pop("QUEUECLI_DROP", None)
        super().tearDown()

    def session(self, process):
        return Session("queue", "s1", "s1", str(self.dir), "s1", "background", "idle", process=process)

    def gone(self) -> bool:
        """Its process has ended (a child of Python's launcher is reaped a moment after the hang-up)."""
        pid = int((self.dir / "pid").read_text())
        for _ in range(30):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
            if not state.strip() or state.startswith("Z"):
                return True
            time.sleep(0.1)
        return False

    def test_a_running_session_takes_the_notice_in_its_queue_and_hq_hangs_up(self):
        queue = harness.adapter("queue")
        for process in ("idle", "busy", "waiting"):
            self.assertTrue(queue.delivers(self.session(process)), process)
        self.assertEqual(queue.ring(self.session("busy"), "hq: read 7"), "queued")
        rows = [json.loads(line) for line in (self.dir / "s1.jsonl").read_text().splitlines()]
        self.assertEqual(rows[-1], {"type": "queue-operation", "operation": "enqueue", "content": "hq: read 7"})
        self.assertTrue(self.gone(), "detached once taken, not left attached")

    def test_a_queue_that_never_takes_the_text_is_a_failure(self):
        os.environ["QUEUECLI_DROP"] = "1"
        with self.assertRaises(HQError) as caught:
            harness.adapter("queue").deliver(self.session("idle"), "hq: read 8", timeout=1.5)
        self.assertIn("did not take the message", str(caught.exception))
        self.assertTrue(self.gone())

    def test_context_tokens_are_the_latest_turns_prompt_tokens(self):
        """input + cache written + cache read of the newest turn that recorded usage; output is not context."""
        profile = harness.profiles()["claude"]
        claude = harness.Managed({**profile, "transcript": str(self.dir / "{session}.jsonl")})
        turn = lambda i, cw, cr, out: json.dumps({"type": "assistant", "message": {"usage": {
            "input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr, "output_tokens": out}}})
        (self.dir / "c1.jsonl").write_text("\n".join([
            turn(5, 100, 1000, 50), turn(2, 47, 48242, 8),
            json.dumps({"type": "user", "message": {"content": "what does usage mean?"}})]) + "\n")
        self.assertEqual(claude.context_tokens("c1"), 2 + 47 + 48242)
        (self.dir / "c2.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
        self.assertIsNone(claude.context_tokens("c2"), "no turn yet")

    def test_a_stopped_or_interactive_session_is_not_queued_into(self):
        queue = harness.adapter("queue")
        self.assertFalse(queue.delivers(self.session("")), "no process: resumed instead")
        terminal = self.session("idle")
        terminal.kind = "interactive"
        self.assertFalse(queue.delivers(terminal), "a person is at its keyboard")


class PersonalSettings(HQTest):
    """Sam: nothing of mine is written into hq; my org, channels and repos are settings."""

    def config(self, text: str):
        Path(self.tmp.name, "config.toml").write_text(text)

    def test_intake_without_a_receiver_says_what_to_set(self):
        path = Path(self.tmp.name) / "item.json"
        path.write_text(json.dumps({"source": "linear", "kind": "ticket", "ref": "X-1", "url": "u",
                                    "title": "t", "body": "b"}))
        self.assertIn("set intake.receiver", self.hq("intake", "add", "--file", str(path), code=1))

    def test_a_listener_takes_its_settings_from_config(self):
        self.config('[listeners.github]\norg = "Acme"\n')
        found = intake.listeners()
        self.assertIn("`Acme` organization", found["github"]["prompt"])
        self.assertIn("`agent-candidate`", found["linear"]["prompt"], "a shipped default")
        self.assertEqual(found["slack"]["missing"], ["channel"])

    def test_a_listener_with_a_setting_missing_is_not_run(self):
        ran = []
        self.fake.run_turn = lambda *a: ran.append(a) or "ok"
        said = intake.listen_once(["slack"], "dry")
        self.assertEqual(ran, [])
        self.assertIn("set listeners.slack.channel", said["slack"])

    def test_a_listener_in_hq_home_adds_or_replaces_a_shipped_one(self):
        folder = Path(self.tmp.name, "listeners")
        folder.mkdir()
        (folder / "jira.md").write_text("---\ntools: jira\nproject: OPS\n---\nRead {{project}}.")
        (folder / "linear.md").write_text("Mine.")
        found = intake.listeners()
        self.assertEqual(found["jira"]["prompt"], "Read OPS.")
        self.assertEqual(found["linear"]["prompt"], "Mine.")
        self.assertIn("github", found)

    def test_project_colors_and_folder_come_from_config(self):
        os.environ.pop("HQ_DEV_DIR", None)
        os.environ["HQ_ZSHRC"] = str(Path(self.tmp.name, "no-zshrc"))
        try:
            self.config('[projects]\nroot = "~/code"\n[projects.colors]\nacme = { bg = "#101010", fg = "#fafafa" }\n')
            self.assertEqual(projects.roots(), [Path.home() / "code"])
            self.assertEqual(projects.colors()["acme"]["bg"], "#101010")
            self.assertEqual(projects.colors()["acme"]["cursor"], "#fafafa")
        finally:
            os.environ.pop("HQ_ZSHRC")


class RepoFolders(HQTest):
    """Sam: my repos are all over the place; hq finds each by name where my agents have worked."""

    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name, "anywhere", "web")
        (self.repo / ".git").mkdir(parents=True)
        transcripts = Path(self.tmp.name, "transcripts", "one")
        transcripts.mkdir(parents=True)
        (transcripts / "s1.jsonl").write_text(
            json.dumps({"type": "start"}) + "\n" +
            json.dumps({"cwd": str(self.repo / ".claude" / "worktrees" / "fix")}) + "\n")
        folder = Path(self.tmp.name, "harnesses")
        folder.mkdir()
        (folder / "claude.toml").write_text(
            f'name = "claude"\nbinary = "claude"\ntranscript = {json.dumps(str(transcripts.parent / "*" / "{session}.jsonl"))}\n'
            'can = []\n[commands]\n')
        self.saved_history = projects.HISTORY
        projects.HISTORY = []
        projects._SEEN = (0.0, [])

    def tearDown(self):
        projects.HISTORY = self.saved_history
        super().tearDown()

    def make_repo(self, *parts: str) -> Path:
        path = Path(self.tmp.name, *parts)
        (path / ".git").mkdir(parents=True)
        return path

    def test_a_repo_is_found_where_an_agent_worked_even_from_a_worktree_in_it(self):
        self.assertEqual(self.hq("where", "web").strip(), str(self.repo))
        self.assertIn("no folder found for nope", self.hq("where", "nope", code=1))

    def test_codex_sessions_count(self):
        api = self.make_repo("elsewhere", "api")
        day = Path(self.tmp.name, "codex", "sessions", "2026", "12", "21")
        day.mkdir(parents=True)
        (day / "rollout-1.jsonl").write_text(json.dumps(
            {"type": "session_meta", "payload": {"id": "x", "cwd": str(api / "src")}}) + "\n")
        projects.HISTORY = [(projects._codex, str(Path(self.tmp.name, "codex")))]
        self.assertEqual(projects.where("api"), api)

    def test_cursor_projects_and_windows_count(self):
        tts = self.make_repo("deep", "agent_tts")
        mobile = self.make_repo("other", "mobile")
        named = Path(self.tmp.name, "cursor-projects")
        (named / re.sub(r"[^A-Za-z0-9]", "-", str(tts).lstrip("/"))).mkdir(parents=True)
        windows = Path(self.tmp.name, "workspaceStorage", "abc")
        windows.mkdir(parents=True)
        (windows / "workspace.json").write_text(json.dumps({"folder": mobile.as_uri()}))
        projects.HISTORY = [(projects._cursor_projects, str(named)),
                            (projects._cursor_windows, str(windows.parent))]
        self.assertEqual(os.path.realpath(projects.where("agent_tts")), os.path.realpath(tts))
        self.assertEqual(projects.where("mobile"), mobile)

    def test_a_worktree_outside_its_repo_counts_as_the_repo(self):
        app = self.make_repo("code", "app")
        wt = Path(self.tmp.name, "worktrees", "app", "fix")
        (app / ".git" / "worktrees" / "fix").mkdir(parents=True)
        wt.mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {app / '.git' / 'worktrees' / 'fix'}\n")
        windows = Path(self.tmp.name, "ws", "w1")
        windows.mkdir(parents=True)
        (windows / "workspace.json").write_text(json.dumps({"folder": wt.as_uri()}))
        projects.HISTORY = [(projects._cursor_windows, str(windows.parent))]
        self.assertEqual(projects.where("app"), app)

    def test_every_found_repo_is_listed(self):
        self.assertEqual({p["repo"]: p for p in projects.known()}["web"]["path"], str(self.repo))

    def test_a_member_launches_in_its_repo_without_a_folder_given(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "web", "--orch", oid, "--launch", "--no-worktree")
        self.assertEqual(os.path.realpath(self.fake.launched[0]["cwd"]), os.path.realpath(self.repo))


class Colors(HQTest):
    """Sam: each repo I work in gets its own easy-to-tell-apart color, and my agent can change one."""

    def setUp(self):
        super().setUp()
        os.environ["HQ_ZSHRC"] = str(Path(self.tmp.name, "no-zshrc"))

    def tearDown(self):
        os.environ.pop("HQ_ZSHRC", None)
        super().tearDown()

    def test_repos_take_the_palette_in_order_and_keep_their_color(self):
        self.assertEqual(projects.color("web")["bg"], projects.PALETTE[0])
        self.assertEqual(projects.color("api")["bg"], projects.PALETTE[1])
        self.assertEqual(projects.color("web")["bg"], projects.PALETTE[0], "kept")
        for i in range(25):
            projects.color(f"r{i}")
        self.assertEqual(projects.color("web")["bg"], projects.PALETTE[0], "still kept after the palette wraps")

    def test_repos_given_colors_at_once_each_keep_one(self):
        from concurrent.futures import ThreadPoolExecutor
        repos = [f"r{i}" for i in range(16)]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(projects.color, repos * 3))
        given = projects._store()["given"]
        self.assertEqual(set(given), set(repos), "none lost to another thread's save")
        self.assertEqual(len(set(given.values())), len(repos), "each its own color")

    def test_every_palette_color_reads_easily(self):
        self.assertEqual(len(set(projects.PALETTE)), 20)
        for bg in projects.PALETTE:
            self.assertGreaterEqual(projects.contrast(bg, projects.FG), 7, bg)

    def test_an_agent_sets_a_color_and_can_go_back(self):
        palette = projects.color("web")["bg"]
        self.assertIn("#ff8800", self.hq("color", "web", "#FF8800"))
        c = projects.color("web")
        self.assertEqual(c["bg"], "#ff8800")
        self.assertEqual(c["fg"], "#111418", "dark text on a light background")
        self.hq("color", "web", "--auto")
        self.assertEqual(projects.color("web")["bg"], palette)

    def test_a_color_that_cannot_be_read_is_refused(self):
        self.assertIn("at least 4.5:1", self.hq("color", "web", "#333333", "--fg", "#444444", code=1))
        self.assertIn("not a color", self.hq("color", "web", "orange", code=1))

    def test_the_config_wins(self):
        self.hq("color", "web", "#ff8800")
        Path(self.tmp.name, "config.toml").write_text('[projects.colors]\nweb = { bg = "#101010", fg = "#fafafa" }\n')
        self.assertEqual(projects.color("web")["bg"], "#101010")


class Seats(HQTest):
    """Ken: adding a session to an orchestration is one step, any agent can do it (itself too) and can replace a
    member; a session never loses or switches its address by accident."""

    def seat(self, *argv, code=0, who=("hub", "lead-s")):
        with self.agent(*who):
            return self.hq("orch", "seat", *argv, code=code)

    def test_a_loose_session_is_seated_and_rung_with_its_kickoff(self):
        oid = self.start_orch()
        self.fake.live["loose-1"] = "idle"
        out = self.seat("loose-1", "--project", "studio")
        self.assertIn(f"seated session loose-1 as studio/{oid}", out)
        self.assertEqual(self.fake.rung[-1][0], "loose-1")
        self.assertIn(f"You are studio/{oid}", self.fake.rung[-1][1])
        with self.agent("studio", "loose-1"):
            self.assertEqual(self.as_json("whoami")["address"], f"studio/{oid}")

    def test_an_agent_seats_itself(self):
        oid = self.start_orch()
        with self.agent("studio", "me-s"):
            out = self.hq("orch", "seat", "me-s", "--orch", oid)
            self.assertIn(f"that is you: you are now studio/{oid}", out)
            self.assertEqual(self.as_json("whoami")["address"], f"studio/{oid}")
        self.assertEqual(self.fake.rung, [])

    def test_replacing_a_member_stops_the_old_session_and_takes_its_address_from_it(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "old-s")
        self.fake.live.update({"old-s": "idle", "new-s": "idle"})
        path = Path(self.tmp.name, "old-s.jsonl")
        path.write_text('{"type":"user"}')
        self.fake.transcripts["old-s"] = path
        out = self.seat("new-s", "--replace", f"studio/{oid}")
        self.assertIn(str(path.resolve()), self.fake.rung[-1][1])
        self.assertIn("stopped the replaced session old-s", out)
        self.assertEqual(self.fake.stopped, ["old-s"])
        member = next(m for m in self.as_json("orch", "show", oid)["members"] if m["address"] == f"studio/{oid}")
        self.assertEqual(member["session"], "new-s")
        os.environ["HQ_ADDRESS"] = f"studio/{oid}"          # what the old one was launched with
        try:
            with self.agent("studio", "old-s"):
                self.assertEqual(self.as_json("whoami")["address"], "studio", "the seat moved; the env no longer holds it")
            with self.agent("studio", "new-s"):
                self.assertEqual(self.as_json("whoami")["address"], f"studio/{oid}")
        finally:
            os.environ.pop("HQ_ADDRESS")

    def test_a_terminal_session_is_brought_to_the_cockpit_once_it_exits_there(self):
        from hq import seat
        oid = self.start_orch()
        self.fake.live["tab-s"] = "busy"
        self.fake.kinds["tab-s"] = "interactive"
        out = self.seat("tab-s", "--project", "studio")
        self.assertIn("end tab-s where it is open (type /exit in its terminal)", out)
        self.assertEqual(list(seat.pending()), ["tab-s"])
        self.assertEqual(seat.finish_brings(self.fake.sessions()), [], "still open in its tab")
        self.fake.live.pop("tab-s")                      # the person typed /exit
        self.assertEqual(seat.finish_brings(self.fake.sessions()), ["brought session tab-s here"])
        self.assertEqual(self.fake.resumed[-1][0], "tab-s")
        self.assertIn(f"You are studio/{oid}", self.fake.resumed[-1][1])
        self.assertEqual(seat.pending(), {})

    def test_bring_from_the_cli_and_cancel(self):
        from hq import seat
        self.fake.live["tab-s"] = "idle"
        self.fake.kinds["tab-s"] = "interactive"
        self.assertIn("type /exit", self.hq("bring", "tab-s"))
        self.hq("bring", "tab-s", "--cancel")
        self.assertEqual(seat.pending(), {})
        self.fake.live["bg-s"] = "idle"
        self.assertIn("already runs in the background", self.hq("bring", "bg-s"))

    def test_what_seat_refuses(self):
        oid = self.start_orch()
        self.fake.live.update({"a-s": "idle", "b-s": "idle"})
        self.seat("a-s", "--project", "studio")
        self.assertIn("already in", self.seat("b-s", "--project", "studio", code=1))
        self.assertIn("already studio/", self.seat("a-s", "--project", "web", code=1))
        other = self.start_orch(session="lead-2", title="Other")
        self.assertIn("already", self.seat("a-s", "--orch", other, "--project", "web", code=1))
        self.assertIn("not in", self.seat("b-s", "--replace", f"web/{oid}", code=1))

    def test_resume_is_checked_first(self):
        self.fake.live["run-s"] = "busy"
        self.assertIn("already running", self.hq("resume", "run-s", code=1))
        self.assertIn("does not exist", self.hq("resume", "run-s", "--cwd", "/no/such/folder", code=1))
        self.assertIn("give the full session id", self.hq("resume", "gone", code=1))
        self.assertEqual(self.fake.resumed, [])
        self.fake.live["run-s"] = "idle"
        self.fake.live.pop("run-s")
        self.hq("resume", "f" * 36)
        self.assertEqual(self.fake.resumed, [("f" * 36, None)])

    def test_claude_resume_that_starts_a_copy_stops_the_copy_and_says_so(self):
        calls = []

        class Copying(harness.Managed):
            def _run(self, verb, cwd=None, timeout=30, env=None, **values):
                calls.append(verb)
                if verb == "resume":
                    return ("note: session fcbd2edb is already running in the background, so this started a "
                            "copy as 9bf6f222.\nbackgrounded · 9bf6f222\n")
                if verb == "list":
                    return json.dumps([{"sessionId": "9bf6f222-x", "id": "9bf6f222", "kind": "background",
                                        "status": "idle"},
                                       {"sessionId": "fcbd2edb-ed48", "id": "fcbd2edb", "kind": "background",
                                        "status": "busy"}])
                return ""

        claude = Copying(harness.profiles()["claude"])
        with self.assertRaises(HQError) as caught:
            claude.resume("fcbd2edb-ed48", "hi", None)
        self.assertIn("started a copy (9bf6f222); hq stopped the copy", str(caught.exception))
        self.assertEqual(calls, ["resume", "list", "stop"])

    def test_a_session_from_a_closed_terminal_tab_resumes_under_its_new_id_and_keeps_its_seat(self):
        """Claude brings a session that ran in a Terminal tab back as a new background session with the whole
        conversation. Nothing runs the old one, so that is the session: hq keeps it and moves the seat."""
        calls = []

        class Moving(harness.Managed):
            def _run(self, verb, cwd=None, timeout=30, env=None, **values):
                calls.append(verb)
                if verb == "resume":
                    return "backgrounded · 0c49ef66\n  claude attach 0c49ef66    open in this terminal\n"
                if verb == "list":
                    return json.dumps([{"sessionId": "0c49ef66-541f", "id": "0c49ef66", "kind": "background",
                                        "status": "busy"}])
                return ""

            def transcript(self, session):
                return Path(f"/conversations/{session}.jsonl")

        claude = Moving(harness.profiles()["claude"])
        self.assertEqual(claude.resume("94538472-fc86", "go on", None), "0c49ef66-541f")
        self.assertEqual(calls, ["resume", "list"])

        oid = self.start_orch(session="tab-s", title="R&B mix")
        lead = f"hub/{oid}"
        addr.bind_session("tab-s", lead)
        with mock.patch.object(harness, "adapter", return_value=claude):
            self.assertEqual(seat.resume("tab-s", None, None, listed=True), "0c49ef66-541f")
        self.assertEqual(orch_mod.get(oid).members[lead].session, "0c49ef66-541f")
        self.assertEqual(addr.bound_session("0c49ef66-541f"), lead)

    def test_a_card_shows_the_first_prompt_from_the_transcript(self):
        folder = Path(self.tmp.name, "projects", "-dev-hub")
        folder.mkdir(parents=True)
        lines = [{"type": "summary"}, {"type": "user", "isMeta": True, "message": {"content": "<caveat>"}},
                 {"type": "user", "message": {"content": "<command-name>/clear</command-name>"}},
                 {"type": "user", "message": {"content": [{"type": "text", "text": "Fix the  upload\npage"}]}},
                 {"type": "user", "message": {"content": "later"}}]
        (folder / "abc-123.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
        profile = {**harness.profiles()["claude"], "transcript": str(Path(self.tmp.name, "projects", "*", "{session}.jsonl"))}
        claude = harness.Managed(profile)
        self.assertEqual(claude.first_prompt("abc-123"), "Fix the upload page")
        self.assertEqual(claude.first_prompt("nope"), "")


class Reviews(HQTest):
    """Sam: whatever an agent ships gets reviewed, without the agent remembering to ask, and nothing a review
    finds ships without my go."""

    def _shipped_member(self):
        """An orchestration whose studio member joined on one commit and shipped one more."""
        repo = Path(os.path.realpath(self.tmp.name)) / "studio"
        repo.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "before")
        base = git("rev-parse", "HEAD")
        oid = self.start_orch(title="Upload page")
        member = f"studio/{oid}"
        core.append(orch_mod._member_event(oid, f"hub/{oid}", member, "member", "claude", "cf-s", str(repo), base))
        addr.bind_session("cf-s", member)
        (repo / "upload.py").write_text("print('upload')\n")
        git("add", "upload.py")
        git("commit", "-q", "-m", "Upload page")
        return oid, member, repo, git("rev-parse", "HEAD")

    def _done_and_launch(self, oid, member):
        spawned = []
        with mock.patch.object(review, "_spawn", spawned.append):
            with self.agent("studio", "cf-s"):
                self.hq("done", "shipped the upload page")
        self.assertEqual(spawned[0][-3:], ["review-launch", oid, member], "done fires the review off")
        self.hq("review-launch", oid, member)
        return next(o for o in orch_mod.fold(core.events()).values() if review.review_of(o.id))

    def test_a_member_that_shipped_code_is_reviewed_after_done_and_the_done_stands(self):
        oid, member, repo, head = self._shipped_member()
        r = self._done_and_launch(oid, member)
        self.assertIsNotNone(orch_mod.get(oid).members[member].done, "the done stood; nothing waited on review")
        subject = review.review_of(r.id)
        self.assertEqual((subject["member"], subject["head"], subject["repo"]), (member, head, str(repo)))
        kickoff = self.fake.launched[-1]["prompt"]
        self.assertEqual(self.fake.launched[-1]["model"], "opus")
        self.assertEqual(orch_mod.get(r.id).members[r.lead].model, "opus")
        self.assertIn("Upload page", kickoff)
        self.assertIn(f"diff {subject['base']} {head}", kickoff, "the reviewer reads the shipped diff")
        self.assertIn("review_pass", kickoff)
        self.assertIn("review_fix", kickoff)

    def test_no_code_shipped_means_no_review(self):
        oid = self.start_orch()
        spawned = []
        with mock.patch.object(review, "_spawn", spawned.append):
            with self.agent("hub", "lead-s"):
                self.hq("done", "researched it")
        self.assertEqual(spawned, [])

    def test_a_pass_goes_on_the_reviewed_timeline_and_ends_the_review(self):
        oid, member, _, head = self._shipped_member()
        r = self._done_and_launch(oid, member)
        reviewer = orch_mod.get(r.id).members[r.lead].session
        with self.agent("studio", "cf-s"):
            self.assertIn("only a reviewer", self.hq("review", "pass", "looks fine", code=1))
        with self.agent("studio", reviewer):
            self.hq("review", "pass", "checked the upload path and its errors")
        verdicts = [e for e in core.events() if e.get("kind") == "review" and e.get("orch") == oid]
        self.assertEqual([e["verdict"] for e in verdicts], ["started", "pass"])
        self.assertEqual(verdicts[-1]["head"], head)
        self.assertFalse(orch_mod.get(r.id).active, "the review ended")

    def test_a_fix_starts_an_orchestration_that_lines_it_up_and_waits_for_go(self):
        oid, member, repo, _ = self._shipped_member()
        r = self._done_and_launch(oid, member)
        reviewer = orch_mod.get(r.id).members[r.lead].session
        launched = len(self.fake.launched)
        with self.agent("studio", reviewer):
            self.hq("review", "fix", "high: upload.py:1 never checks the file size; reject over 2 GB")
        fix = next(o for o in orch_mod.fold(core.events()).values() if o.title.startswith("Fix: "))
        self.assertTrue(fix.active)
        self.assertFalse(orch_mod.get(r.id).active, "the review ended")
        kickoff = self.fake.launched[launched]["prompt"]
        self.assertEqual(self.fake.launched[launched]["cwd"], str(repo))
        for rule in ("Go?", "Not needed", "No commits to shared branches, pushes, deploys or releases yet", "worktree",
                     "worker-selection skill"):
            self.assertIn(rule, kickoff)
        with self.agent("studio", self.fake_session(fix)):
            self.assertIn("never checks the file size", self.hq("msg", "read"))
        self.assertEqual([e["verdict"] for e in core.events() if e.get("kind") == "review" and e.get("orch") == oid],
                         ["started", "fix"])

    def fake_session(self, o):
        return orch_mod.get(o.id).members[o.lead].session

    def _ship_more(self, oid, name, session, repo, push=True):
        """Another studio member of `oid` ships a commit (pushed to a remote unless not) and stands down; returns
        the review that fires for it, or None."""
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        if push and not git("remote"):
            remote = Path(self.tmp.name, f"remote-{repo.name}.git")
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
            git("remote", "add", "origin", str(remote))
        member = f"studio/{oid}.{name}"
        o = orch_mod.get(oid)
        core.append(orch_mod._member_event(oid, o.lead, member, "member", "claude", session, str(repo),
                                           git("rev-parse", "HEAD")))
        addr.bind_session(session, member)
        git("commit", "-q", "--allow-empty", "-m", f"{name} work")
        if push:
            git("push", "-q", "origin", "HEAD:main")
        before = {x.id for x in orch_mod.fold(core.events()).values() if review.review_of(x.id)}
        spawned = []
        with mock.patch.object(review, "_spawn", spawned.append):
            with self.agent("studio", session):
                self.hq("done", f"{name} shipped")
        if not spawned:
            return None
        self.hq("review-launch", oid, member)
        return next(x for x in orch_mod.fold(core.events()).values()
                    if review.review_of(x.id) and x.id not in before)

    def _verdict(self, r, *argv):
        with self.agent("studio", self.fake_session(r)):
            return self.hq("review", "fix", *argv)

    def fixes(self):
        return [o for o in orch_mod.fold(core.events()).values() if review.fix_of(o.id)]

    def test_a_low_finding_is_a_note_to_the_lead_and_starts_no_fix(self):
        oid, member, _, _ = self._shipped_member()
        r = self._done_and_launch(oid, member)
        asks = len(state.open_asks(core.events()))
        self.assertIn("no fix started", self._verdict(r, "harness.ts:12 compares 1/0 with a bool", "--severity", "low"))
        self.assertEqual(self.fixes(), [], "no Fix card")
        self.assertEqual(len(state.open_asks(core.events())), asks, "nobody asked")
        self.assertFalse(orch_mod.get(r.id).active, "the review ended")
        with self.agent("hub", "lead-s"):
            self.assertIn("compares 1/0 with a bool", self.hq("msg", "read"), "the lead has the note")
        self.assertEqual([e["verdict"] for e in core.events() if e.get("kind") == "review" and e.get("orch") == oid],
                         ["started", "note"])

    def test_a_second_finding_joins_the_open_fix(self):
        oid, member, repo, _ = self._shipped_member()
        first = self._done_and_launch(oid, member)
        self._verdict(first, "high: upload.py:1 never checks the file size")
        second = self._ship_more(oid, "two", "two-s", repo)
        self.assertIn("already open", self._verdict(second, "high: upload.py:1 drops the content type"))
        fixes = self.fixes()
        self.assertEqual(len(fixes), 1, "one Fix for the orchestration")
        with self.agent("studio", self.fake_session(fixes[0])):
            mail = self.hq("msg", "read")
        self.assertIn("never checks the file size", mail)
        self.assertIn("drops the content type", mail)

    def test_fixes_of_fixes_stop_after_two_and_titles_do_not_stack(self):
        oid, member, repo, _ = self._shipped_member()
        r = self._done_and_launch(oid, member)
        for n in (1, 2):
            self._verdict(r, f"high: round {n} breaks uploads")
            fix = self.fixes()[-1]
            self.assertEqual(len(self.fixes()), n)
            self.assertEqual(fix.title, "Fix: Upload page · studio" if n == 1 else "Fix 2: Upload page · studio")
            r = self._ship_more(fix.id, "dev", f"dev-{n}", repo)
            self.assertEqual(r.title, f"Review: {fix.title}", "no second · studio")
            with self.agent("studio", self.fake_session(fix)):
                self.hq("done", "shipped on Go")
        launched = len(self.fake.launched)
        self.assertIn("asked", self._verdict(r, "high: round 3 still breaks uploads"))
        self.assertEqual(len(self.fixes()), 2, "no Fix 3")
        self.assertEqual(len(self.fake.launched), launched)
        q = state.open_asks(core.events())[-1]
        self.assertFalse(q["blocking"], "the person hears once, and nothing waits on it")
        self.assertIn("round 3 still breaks uploads", q["question"])

    def test_a_fix_that_never_left_its_worktree_is_not_reviewed(self):
        oid, member, repo, _ = self._shipped_member()
        self._verdict(self._done_and_launch(oid, member), "high: upload.py:1 never checks the file size")
        fix = self.fixes()[0]
        self.assertIsNone(self._ship_more(fix.id, "dev", "dev-s", repo, push=False), "Not needed: nothing shipped")

    def test_the_reviewer_is_told_where_the_code_is(self):
        oid, member, _, _ = self._shipped_member()
        self._done_and_launch(oid, member)
        self.assertIn("no remote branch", self.fake.launched[-1]["prompt"])
        self.assertIn("`low`", self.fake.launched[-1]["prompt"])

    def test_reviewers_tools_reach_agents_but_hq_launches_reviewers_itself(self):
        from hq import mcp
        names = {t["name"] for t in mcp.tools(cli.build_parser())}
        self.assertTrue({"review_pass", "review_fix"} <= names)
        self.assertNotIn("review_launch", names)


class AgentSeat(HQTest):
    """Sam: from one agent CLI, what is waiting on me comes to me without my asking."""

    def wait(self, *argv, code=0):
        return json.loads(self.hq("asks", "--wait", "--max", "1s", "--interval", "0.05", "--json", *argv, code=code))

    def seq(self) -> int:
        return max(e["seq"] for e in core.events())

    def test_a_new_question_to_the_person_and_a_pause_on_them_arrive(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        since = self.seq()
        with self.agent("studio", "cf-s"):
            self.hq("ask", "Which bucket?", "--blocking")
        with self.agent("hub", "lead-s"):
            self.hq("pause", "planned; waiting for Sam to start", "--on", "sam")
        got = self.wait("--since", str(since))
        self.assertEqual([(i["type"], i["from"]) for i in got["items"]],
                         [("ask", f"studio/{oid}"), ("pause", f"hub/{oid}")])
        self.assertEqual(got["since"], self.seq(), "the next call starts after everything seen")

    def test_what_is_not_for_the_person_or_already_handled_does_not_arrive(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        since = self.seq()
        with self.agent("studio", "cf-s"):
            self.hq("ask", "API shape?", "--to", f"hub/{oid}")
            answered = self.hq("ask", "Ship it?").split()[1]
            self.hq("pause", "no reply from hub in 1h", "--on", f"hub/{oid}")
        with self.agent("hub", "lead-s"):
            self.hq("pause", "waiting on Sam", "--on", "sam")
        self.hq("answer", answered, "yes")
        self.fake.live.pop("lead-s")              # stopped while paused, so the wake resumes it
        self.hq("wake", f"hub/{oid}")
        got = self.wait("--since", str(since), code=2)
        self.assertEqual(got["items"], [])

    def test_blocking_only_skips_plain_questions(self):
        self.start_orch()
        since = self.seq()
        with self.agent("hub", "lead-s"):
            self.hq("ask", "Colour?")
        self.assertEqual(self.wait("--since", str(since), "--blocking", code=2)["items"], [])
        self.assertEqual(len(self.wait("--since", str(since))["items"]), 1)

    def test_without_since_only_what_comes_next_counts(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("ask", "Old question?")
        out = self.hq("asks", "--wait", "--max", "1s", "--interval", "0.05", code=2)
        self.assertIn("nothing new for sam", out)
        self.assertIn(f"Next: hq asks --wait --since {self.seq()}", out)


if __name__ == "__main__":
    unittest.main()
