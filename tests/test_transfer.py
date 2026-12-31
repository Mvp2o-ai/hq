"""Resume the same conversation and transfer a seat across all three providers."""
from pathlib import Path
from unittest.mock import patch

from test_hq import FakeHarness, HQTest
from hq import actions, address, bus, core, harness, orch, seat
from hq.core import HQError


class Provider(FakeHarness):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.p = harness.profiles()[name]

    def sessions(self):
        rows = super().sessions()
        for s in rows:
            s.harness = self.name
        return rows

    def launch(self, *args, **kwargs):
        s = super().launch(*args, **kwargs)
        del self.live[s.session]
        s.harness = self.name
        s.session = self.name + "-" + s.session
        self.live[s.session] = "busy"
        return s


class Transfer(HQTest):
    def setUp(self):
        super().setUp()
        self.providers = {name: Provider(name) for name in ("claude", "codex", "cursor")}
        harness.ADAPTERS.update(self.providers)
        self.fake = self.providers["claude"]
        self.oid = self.start_orch()
        self.addr = f"studio/{self.oid}"
        self.folder = Path(self.tmp.name, "sample worktree")
        self.folder.mkdir()

    def source(self, name, sid, mode=None):
        agent = self.providers[name]
        path = self.folder / (sid + ".jsonl")
        path.write_text('{"type":"user","message":{"content":"work"}}\\n')
        agent.transcripts[sid] = path
        core.append(dict(kind="orch.member", orch=self.oid, address=self.addr, role="engine",
                         session=sid, cwd=str(self.folder), harness=name, permission_mode=mode, base="old-base"))
        address.bind_session(sid, self.addr)
        return path

    def test_every_pair_catches_up_from_the_source_and_keeps_the_seat(self):
        for source, agent in self.providers.items():
            for target, dest in self.providers.items():
                with self.subTest(source=source, target=target):
                    sid = f"source-{source}-{target}"
                    path = self.source(source, sid)
                    agent.live[sid] = "busy"
                    args = dict(orch=self.oid, member=self.addr, session=sid, harness=target)
                    result = actions.run("member.continue", args)
                    current = orch.get(self.oid).members[self.addr]
                    self.assertEqual((current.harness, current.session, current.base), (target, result["session"], "old-base"))
                    self.assertEqual(address.bound_session(sid), "studio")
                    self.assertEqual(address.bound_session(current.session), self.addr)
                    self.assertIn(sid, agent.stopped)
                    actual = dest.launched[-1]
                    self.assertEqual(actual["cwd"], str(self.folder.resolve()))
                    self.assertIsNone(actual["worktree"])
                    for fact in (sid, str(path.resolve()), source, agent.p["transcript_format"], self.addr, "msg_read"):
                        self.assertIn(fact, actual["prompt"])
                    self.assertEqual("Never run `hq wait`" in actual["prompt"], target != "claude")
                    self.assertEqual(self.as_json("transcript", sid)["path"], str(path.resolve()))
                    with self.assertRaisesRegex(HQError, "changed"):
                        actions.run("member.continue", args)

    def test_stopped_resume_uses_provider_and_folder_even_after_transfer(self):
        sid = "d" * 36
        self.source("codex", sid)
        with self.agent("hub", "lead-s"):
            result = self.as_json("orch", "transfer", self.addr, "--harness", "claude")
        with patch.object(self.providers["codex"], "resume", return_value=sid) as resume:
            self.hq("resume", sid, "continue")
            resume.assert_called_once_with(sid, "continue", str(self.folder))
        self.assertEqual(orch.get(self.oid).members[self.addr].session, result["session"])
        self.assertIn("belongs to", self.hq("resume", sid, "--harness", "claude", code=1))

    def test_restrictive_modes_carry_and_cross_provider_bypass_does_not(self):
        for mode, target, expected in (("plan", "cursor", "plan"), ("manual", "claude", "manual"),
                                        ("bypassPermissions", "claude", None), ("bypassPermissions", "codex", "bypassPermissions")):
            self.source("codex", "before-" + target + mode, mode)
            seat.continue_member(self.oid, self.addr, target=target)
            self.assertEqual(self.providers[target].launched[-1]["permission_mode"], expected)

    def test_missing_source_or_destination_failure_preserves_old_session(self):
        path = self.source("codex", "original")
        self.providers["codex"].live["original"] = "busy"
        with patch.object(self.providers["cursor"], "launch", side_effect=HQError("startup failed")):
            with self.assertRaisesRegex(HQError, "startup failed"):
                seat.continue_member(self.oid, self.addr, target="cursor")
        path.unlink()
        with self.assertRaisesRegex(HQError, "readable transcript"):
            seat.continue_member(self.oid, self.addr, target="cursor")
        self.assertEqual(self.providers["codex"].stopped, [])
        self.assertEqual(orch.get(self.oid).members[self.addr].session, "original")
        self.assertEqual(address.bound_session("original"), self.addr)

    def test_ambiguous_lookup_needs_provider(self):
        for name in ("codex", "cursor"):
            self.providers[name].transcripts["same"] = Path(self.tmp.name)
        with self.assertRaisesRegex(HQError, "several providers"):
            seat.locate("same")
        self.assertEqual(seat.locate("same", "cursor"), ("cursor", None))

    def test_disabled_source_cannot_be_silently_left_running(self):
        self.source("codex", "old")
        with patch.object(harness, "enabled", return_value=["claude"]):
            with self.assertRaisesRegex(HQError, "Enable codex"):
                seat.continue_member(self.oid, self.addr, target="claude")
        self.assertFalse(self.fake.launched)

    def test_removed_cursor_history_cannot_replace_a_live_member(self):
        self.source("claude", "old")
        self.fake.live["old"] = "busy"
        del harness.ADAPTERS["cursor"]
        cursor = harness.adapter("cursor")
        sid = "b" * 36
        cursor._path(sid).with_suffix(".jsonl").write_text('{"type":"user"}')
        with self.assertRaisesRegex(HQError, "no hq conversation|Resume .* first"):
            seat.seat(sid, self.oid, replace=self.addr)
        self.assertEqual(orch.get(self.oid).members[self.addr].session, "old")
        self.assertFalse(self.fake.stopped)

    def test_claude_explicit_manual_uses_default_without_changing_normal_launch(self):
        adapter = harness.Managed(harness.profiles()["claude"])
        with patch.object(adapter, "_run_argv", return_value="backgrounded · abcdef") as run, \
                patch.object(adapter, "sessions", return_value=[harness.Session(
                    "claude", "session", "abcdef", "/tmp", "test", "background", "busy")]):
            adapter.launch("/tmp", "test", {}, "go", permission_mode="manual")
            args = run.call_args.args[1]
            self.assertEqual(args[args.index("--permission-mode") + 1], "default")
            adapter.launch("/tmp", "test", {}, "go")
            self.assertNotIn("--permission-mode", run.call_args.args[1])

    def test_busy_replacement_receives_history_in_inbox(self):
        path = self.source("claude", "old")
        self.fake.live.update({"old": "idle", "new": "busy"})
        seat.seat("new", self.oid, replace=self.addr, by=address.HUMAN)
        with self.agent("studio", "new"):
            self.assertIn(str(path.resolve()), bus.unread(address.whoami())[-1]["body"])

    def test_busy_successor_can_read_a_handoff_from_its_own_predecessor(self):
        path = self.source("claude", "old")
        self.fake.live.update({"old": "idle", "new": "busy"})
        with self.agent("studio", "old"):
            seat.seat("new", self.oid, replace=self.addr)
        with self.agent("studio", "new"):
            self.assertEqual(address.whoami().address, self.addr)
            self.assertIn(str(path.resolve()), bus.unread(address.whoami())[-1]["body"])
