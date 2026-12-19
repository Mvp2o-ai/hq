"""hq core tests. Each runs against a temporary HQ_HOME with a fake harness, so no real session
is listed, launched or resumed.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hq import cli, core, harness  # noqa: E402
from hq.harness import Session  # noqa: E402

IDENTITY_ENV = ("HQ_ADDRESS", "HQ_PROJECT", "CLAUDE_CODE_SESSION_ID", "HQ_SESSION_ID", "HQ_NO_RING",
                "HQ_BATTERY", "HQ_NOW")


class FakeHarness:
    name = "claude"

    def __init__(self):
        self.live: dict[str, str] = {}       # session -> raw state
        self.resumed: list[tuple[str, str]] = []
        self.rung: list[tuple[str, str]] = []
        self.launched: list[dict] = []

    def sessions(self):
        return [Session("claude", s, s[:8], "/tmp", s, "background", st) for s, st in self.live.items()]

    def launch(self, cwd, name, env, prompt):
        session = f"launched-{len(self.launched) + 1}"
        self.launched.append({"cwd": cwd, "name": name, "env": env, "prompt": prompt})
        self.live[session] = "busy"
        return session

    def resume(self, session, prompt, cwd):
        self.resumed.append((session, prompt))
        self.live[session] = "busy"

    def stop(self, session):
        self.live.pop(session.session, None)

    def ring(self, session, prompt):
        if session.state != "idle":
            return False
        self.rung.append((session.session, prompt))
        self.live[session.session] = "busy"
        return True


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

    def tearDown(self):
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

    def test_an_unbound_sender_takes_a_task_so_replies_find_it(self):
        with self.agent("hub", "a"):
            self.hq("bind", "x")
        with self.agent("studio", "c"):
            out = self.hq("msg", "send", "hub/x", "hello", "body")
            self.assertIn("you are now studio/x", out)
        with self.agent("studio", "d"):
            self.assertEqual(self.as_json("whoami")["address"], "studio")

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
        self.assertIn(f"You are studio/{oid}", launch["prompt"])
        member = self.as_json("orch", "show", oid)["members"][1]
        self.assertEqual((member["session"], member["state"]), ("launched-1", "working"))

    def test_second_agent_from_the_same_project_needs_its_own_task(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.assertIn("already in", self.hq("orch", "add", "hub", "--session", "x", code=1))
            self.hq("orch", "add", "hub", "--session", "x", "--task", f"{oid}.review")
        with self.agent("hub", "x"):
            self.assertEqual(self.as_json("whoami")["address"], f"hub/{oid}.review")

    def test_gauge_follows_the_lead_and_may_go_down(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        with self.agent("studio", "cf-s"):
            self.hq("progress", "30", "member before the lead reports")
        self.assertEqual(self.as_json("orch", "show", oid)["progress"], 30)
        with self.agent("hub", "lead-s"):
            self.hq("progress", "60", "lead")
            self.hq("progress", "45", "found a bug")
        with self.agent("studio", "cf-s"):
            self.hq("progress", "90", "member's own")
        o = self.as_json("orch", "show", oid)
        self.assertEqual((o["progress"], o["note"]), (45, "found a bug"))
        self.assertEqual(o["members"][1]["progress"], 90)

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


if __name__ == "__main__":
    unittest.main()
