"""One-turn lifecycle through a fake cursor-agent executable, a real worker and isolated git worktree."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hq import harness, launch
from hq.core import HQError


FAKE = r'''
import hashlib, json, os, signal, sqlite3, subprocess, sys, time, uuid
from pathlib import Path

root = Path(os.environ["HQ_HOME"])
args = sys.argv[1:]
assert args[:3] == ["--print", "--output-format", "stream-json"]
assert args[-2] == "--"
sid, prompt = args[4], args[-1]
workspace = hashlib.md5(os.getcwd().encode(), usedforsecurity=False).hexdigest()
store = Path(os.environ.get("CURSOR_CONFIG_DIR") or root / ".cursor") / "chats" / workspace / sid / "store.db"
if args[3] == "--new-session-id":
    assert uuid.UUID(sid).version == 4
    store.parent.mkdir(parents=True)
    db = sqlite3.connect(store)
    db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    db.execute("CREATE TABLE blobs (id TEXT, data BLOB)")
    meta = json.dumps(dict(agentId=sid, latestRootBlobId="aa")).encode().hex()
    db.execute("INSERT INTO meta VALUES ('0', ?)", (meta,))
    db.execute("INSERT INTO blobs VALUES ('aa', X'01')")
    db.commit()
    db.close()
else:
    assert args[3] == "--resume" and store.is_file()
def log(event):
    with (root / "calls").open("a") as out:
        print(json.dumps(dict(event=event, sid=sid, prompt=prompt, pid=os.getpid(), options=args[5:-2],
                              address=os.getenv("HQ_ADDRESS"), session=os.getenv("HQ_CURSOR_SESSION_ID"),
                              parent=os.getenv("CODEX_THREAD_ID") or os.getenv("CLAUDE_CODE_SESSION_ID")
                              or os.getenv("HQ_SESSION_ID") or os.getenv("HQ_NO_RING"),
                              key=os.getenv("CURSOR_API_KEY"),
                              binary=sys.argv[0])), file=out)
def emit(kind, **row):
    print(json.dumps(dict(type=kind, session_id=sid, **row)), flush=True)
def message(role, text):
    emit(role, message={"role": role, "content": [{"type": "text", "text": text}]})
def stopped(*args):
    log("stopped")
    sys.exit(1)
signal.signal(signal.SIGTERM, stopped)
log("start")
if prompt == "auth":
    sys.exit("Authentication required")
if prompt == "untrusted":
    sys.exit("Workspace Trust Required")
if prompt == "wrong":
    sid = "a-different-chat"
if prompt == "hang":
    time.sleep(20)
emit("system", subtype="init")
if prompt != "no echo":
    message("user", prompt)
if prompt == "rejected":
    emit("connection", subtype="reconnecting")
    sys.exit("Unauthenticated token")
if prompt == "init only":
    time.sleep(20)
if prompt in ("hold", "hold then fail"):
    emit("tool_call", subtype="started", call_id="a")
    while not (root / "release").exists():
        time.sleep(.03)
if prompt == "straggler":
    # cursor-agent is node: what it spawns inherits every fd it has, as with close_fds=False.
    child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=False)
    with (root / "straggler").open("w") as out:
        print(child.pid, file=out)
if prompt in ("late error", "hold then fail"):
    emit("thinking", subtype="delta")
    sys.exit("Request failed")
message("assistant", "reply " + prompt)
emit("result", subtype="success", is_error=False, result="reply " + prompt)
log("finish")
'''


class CursorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="hq-cursor-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        cli = self.home / "cursor-agent"
        cli.write_text(f"#!{sys.executable}\n" + FAKE)
        cli.chmod(0o700)
        env = patch.dict(os.environ, HQ_HOME=str(self.home), HOME=str(self.home),
                         CURSOR_CONFIG_DIR=str(self.home / ".cursor"), PATH=f"{self.home}:{os.environ['PATH']}",
                         HQ_ADDRESS="other/session",
                         CODEX_THREAD_ID="parent", CLAUDE_CODE_SESSION_ID="parent", HQ_SESSION_ID="parent",
                         HQ_NO_RING="1")
        env.start()
        self.addCleanup(env.stop)
        self.agent = harness.adapter("cursor")
        self.assertEqual(self.agent.binary, ["cursor-agent"])
        self.addCleanup(self.cleanup)
        self.env = {"HQ_ADDRESS": "test/orch.cursor", "HQ_HOME": str(self.home)}

    def cleanup(self):
        for session in self.agent.sessions():
            self.agent.stop(session)

    def calls(self):
        return [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]

    def start(self, prompt="hello", **kwargs):
        return self.agent.launch(str(self.home), "name", self.env, prompt, **kwargs)

    def idle(self):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            session, = self.agent.sessions()
            if session.process == "":
                return session
            time.sleep(.03)
        self.fail("turn never ended")

    def test_launch_ring_stop_and_resume(self):
        prompt = "--force\na prompt, not a flag"
        first = self.start(prompt)
        self.assertEqual(first.state, "working")
        session = self.idle()
        self.assertEqual(session.state, "idle")
        sid = session.session
        self.assertIsNone(self.agent.permission_mode(sid))
        self.assertEqual(self.agent.first_prompt(sid), " ".join(prompt.split()))
        previous = self.agent.last_reply(sid)
        self.assertEqual(previous[1], "reply " + prompt)
        self.assertEqual(self.agent.ring(session, "second"), "resumed")
        self.agent.stop(self.idle())
        self.assertEqual(self.agent.sessions(), [])
        self.assertEqual(self.agent.resume(sid, None, None), sid)
        self.assertEqual(self.idle().session, sid)
        self.assertEqual(self.agent.resume(sid, "third", None), sid)
        self.idle()
        transcript = self.agent.transcript(sid)
        self.assertIn("reply second", transcript.read_text())
        self.assertNotEqual(previous[0], self.agent.last_reply(sid)[0])
        self.assertEqual(self.agent.last_reply(sid)[1], "reply third")
        calls = [c for c in self.calls() if c["event"] == "start"]
        self.assertEqual([c["prompt"] for c in calls], [prompt, "second", "third"])
        for call in calls:
            self.assertEqual(call["options"], [])
            self.assertEqual(call["session"], sid)
            self.assertEqual(call["address"], self.env["HQ_ADDRESS"])
            self.assertIsNone(call["parent"])
        self.agent.remove(session)
        self.assertEqual(self.agent.sessions(), [])
        self.assertTrue(transcript.exists())
        with self.assertRaisesRegex(HQError, "no hq conversation"):
            self.agent.resume(sid, "hello", None)

    def test_busy_turn_serializes_rings_and_refuses_duplicate_resume(self):
        session = self.start("hold")
        self.assertTrue(self.agent.delivers(session))
        with self.assertRaisesRegex(HQError, "running a turn"):
            self.agent.resume(session.session, "duplicate", None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda x: self.agent.ring(session, x), ["A", "B"])), ["queued"] * 2)
        self.assertEqual(len(self.calls()), 1)
        (self.home / "release").touch()
        self.idle()
        calls = self.calls()
        self.assertEqual([c["event"] for c in calls], ["start", "finish"] * 3)
        self.assertCountEqual([c["prompt"] for c in calls[::2]], ["hold", "A", "B"])

    def test_a_child_the_cli_leaves_running_does_not_keep_the_chat_busy(self):
        session = self.start("straggler")
        self.idle()
        child = int((self.home / "straggler").read_text())
        until = time.monotonic() + 3
        while subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True,
                             text=True).stdout.strip()[:1] not in ("", "Z"):
            self.assertLess(time.monotonic(), until, "the CLI's child outlived the turn")
            time.sleep(.03)
        self.assertEqual(self.agent.ring(session, "next"), "resumed")
        self.idle()
        self.assertEqual([c["prompt"] for c in self.calls() if c["event"] == "finish"], ["straggler", "next"])

    def test_stop_interrupts_only_this_child_and_clears_queue(self):
        a, b = self.start("hold"), self.start("hold")
        first, second = self.calls()
        os.kill(first["pid"], 0)
        os.kill(second["pid"], 0)
        self.assertEqual(self.agent.ring(a, "discard"), "queued")
        self.agent.stop(a)
        self.assertEqual(self.calls()[-1]["event"], "stopped")
        with self.assertRaises(ProcessLookupError):
            os.kill(first["pid"], 0)
        os.kill(second["pid"], 0)
        self.assertEqual([s.session for s in self.agent.sessions()], [b.session])
        self.agent.stop(b)
        self.agent.resume(a.session, "continue", None)
        self.idle()
        self.assertNotIn("discard", [c["prompt"] for c in self.calls()])

    def test_worktree_and_modes(self):
        git = ["git", "-C", str(self.home)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "--allow-empty", "-qm", "root"], check=True)
        a = self.start(worktree="hq-cursor-test", permission_mode="plan")
        self.assertEqual(Path(a.cwd), self.home / ".claude/worktrees/hq-cursor-test")
        self.assertEqual(self.agent.permission_mode(a.session), "plan")
        self.idle()
        with self.assertRaisesRegex(HQError, "keeps this chat"):
            self.agent.resume(a.session, "wrong cwd", str(self.home))
        self.agent.resume(a.session, "more", a.cwd)
        self.idle()
        self.assertEqual([c["options"] for c in self.calls()], [["--mode", "plan"]] * 4)
        self.assertEqual(self.agent._options("bypassPermissions"), ["--force", "--sandbox", "disabled"])
        for mode in ("manual", "acceptEdits", "auto", "unsupported"):
            with self.assertRaisesRegex(HQError, "permission mode"):
                self.start(permission_mode=mode)
        self.assertIn("Never run `hq wait`", launch.for_harness(launch.TOOLS, "cursor"))

    def test_a_chat_keeps_its_model_on_every_turn(self):
        model = "grok-4.7-medium"
        session = self.start("hold", model=model, permission_mode="plan")
        self.assertEqual(self.agent.ring(session, "queued"), "queued")
        (self.home / "release").touch()
        self.idle()
        self.agent.ring(self.idle(), "rung")
        self.idle()
        self.agent.resume(session.session, "resume", session.cwd)
        self.idle()
        self.assertEqual({tuple(c["options"]) for c in self.calls()}, {("--mode", "plan", "--model", model)})
        self.assertEqual(len([c for c in self.calls() if c["event"] == "start"]), 4)
        self.agent.p = {**self.agent.p, "options": {}}
        with self.assertRaisesRegex(HQError, "cannot choose a model"):
            self.start("hello", model="grok-test")
        self.assertEqual(sorted(p.name for p in (self.home / "harness-state" / "cursor").iterdir()
                                if not p.name.startswith(session.session)), [])

    def test_resume_requires_original_chat_and_checkpoint(self):
        sid = self.start("no echo").session
        self.idle()
        self.assertEqual(self.agent.first_prompt(sid), "no echo")
        store, = self.home.glob(".cursor/chats/*/*/store.db")
        with closing(sqlite3.connect(store)) as db:
            db.execute("DELETE FROM blobs")
            db.commit()
            with self.assertRaisesRegex(HQError, "checkpoint"):
                self.agent.resume(sid, "next", None)
            db.execute("UPDATE meta SET value = ?", (json.dumps(dict(agentId="other")).encode().hex(),))
            db.commit()
            with self.assertRaisesRegex(HQError, "identity mismatch"):
                self.agent.resume(sid, "next", None)
        store.unlink()
        for prompt in (None, "more"):
            with self.assertRaisesRegex(HQError, "no native chat"):
                self.agent.resume(sid, prompt, None)
        self.assertFalse(store.exists())
        self.assertEqual(len(self.calls()), 2)

    def test_preflight_validates_without_resuming(self):
        session = self.start("hold")
        sid = session.session
        with self.assertRaisesRegex(HQError, "running a turn"):
            self.agent.verify_resume(sid, None)
        self.agent.stop(session)
        record = self.home / "harness-state" / "cursor" / (sid + ".json")
        before = record.read_bytes()
        self.agent.verify_resume(sid, session.cwd)
        with self.assertRaisesRegex(HQError, "keeps this chat"):
            self.agent.verify_resume(sid, str(self.home.parent))
        with self.assertRaisesRegex(HQError, "no hq conversation"):
            self.agent.verify_resume("unknown", None)
        store, = self.home.glob(".cursor/chats/*/*/store.db")
        store.unlink()
        with self.assertRaisesRegex(HQError, "no native chat"):
            self.agent.verify_resume(sid, None)
        self.assertFalse(store.exists())
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.agent.sessions(), [])
        self.assertEqual([c["event"] for c in self.calls()], ["start", "stopped"])

    def test_rejection_does_not_publish_prompt_or_file_stale_reply(self):
        sid = self.start().session
        self.idle()
        history = self.agent.transcript(sid)
        before = history.read_bytes()
        self.assertEqual(self.agent.last_reply(sid)[1], "reply hello")
        with self.assertRaisesRegex(HQError, "Unauthenticated token"):
            self.agent.resume(sid, "rejected", None)
        self.assertEqual(history.read_bytes(), before)
        self.agent.resume(sid, "late error", None)
        failed = self.idle()
        self.assertEqual(failed.state, "blocked")
        self.assertIsNone(harness.last_reply(failed))
        self.agent.resume(sid, "retry", None)
        self.assertEqual(harness.last_reply(self.idle())[1], "reply retry")

    def test_queued_prompt_rechecks_history(self):
        session = self.start("hold")
        self.assertEqual(self.agent.ring(session, "next"), "queued")
        store, = self.home.glob(".cursor/chats/*/*/store.db")
        backup = store.rename(store.with_suffix(".bak"))
        (self.home / "release").touch()
        failed = self.idle()
        self.assertEqual(failed.state, "blocked")
        self.assertIn("no native chat", failed.name)
        self.assertEqual([c["prompt"] for c in self.calls()], ["hold", "hold"])
        self.assertFalse(store.exists())
        backup.rename(store)
        self.agent.resume(session.session, "recover", None)
        self.assertEqual(self.idle().state, "idle")
        self.assertEqual([c["prompt"] for c in self.calls()[::2]], ["hold", "recover", "next"])

    def test_prompted_resume_drains_mail_after_a_late_failure(self):
        session = self.start("hold then fail")
        for notice in ("a", "b"):
            self.assertEqual(self.agent.ring(session, notice), "queued")
        (self.home / "release").touch()
        self.assertEqual(self.idle().state, "blocked")
        self.assertEqual([c["prompt"] for c in self.calls()], ["hold then fail"])
        self.agent.resume(session.session, "recover", None)
        self.assertEqual(self.idle().state, "idle")
        self.assertEqual([c["prompt"] for c in self.calls() if c["event"] == "start"],
                         ["hold then fail", "recover", "a", "b"])
        self.assertEqual(self.agent.last_reply(session.session)[1], "reply b")

    def test_failures(self):
        self.agent.p["start_timeout"] = 1
        for prompt, problem in [("auth", "Authentication required"), ("wrong", "different chat"),
                                ("untrusted", "Workspace Trust Required"), ("rejected", "Unauthenticated token"),
                                ("hang", "timed out"), ("init only", "timed out")]:
            with self.assertRaisesRegex(HQError, problem):
                self.start(prompt)
            self.assertEqual(self.agent.sessions(), [])
        self.assertEqual(list((self.home / "harness-state" / "cursor").iterdir()), [])   # no locks left either
        a = self.start("late error")
        failed = self.idle()
        self.assertEqual(failed.state, "blocked")
        self.assertIn("Request failed", failed.name)
        self.agent.stop(a)
        with self.assertRaisesRegex(HQError, "Authentication required"):
            self.agent.resume(a.session, "auth", None)
        self.assertEqual(self.agent.sessions(), [])
        with self.assertRaisesRegex(HQError, "invalid"):
            self.agent.resume("../elsewhere", None, None)

    def test_every_turn_keeps_the_launchs_binary_and_account(self):
        key = self.home / "key"
        key.write_text("launch-key\n")
        with patch.dict(os.environ, HQ_CURSOR_API_KEY_FILE=str(key)):
            session = self.start("hold")
        other = self.home / "other"
        other.mkdir()
        impostor = other / "cursor-agent"
        impostor.write_text(f"#!/bin/sh\ntouch {self.home}/impostor\nexit 3\n")
        impostor.chmod(0o700)
        ringer = patch.dict(os.environ, PATH=f"{other}:/usr/bin:/bin", CURSOR_API_KEY="ringer-key",
                            CURSOR_CONFIG_DIR=str(other))
        with ringer:
            self.assertEqual(self.agent.ring(session, "queued"), "queued")
        key.write_text("rotated-key\n")          # read at each turn, never kept
        (self.home / "release").touch()
        self.idle()
        with ringer:
            self.assertEqual(self.agent.ring(session, "rung"), "resumed")
        self.idle()
        self.assertFalse((self.home / "impostor").exists())
        starts = [c for c in self.calls() if c["event"] == "start"]
        self.assertEqual([c["prompt"] for c in starts], ["hold", "queued", "rung"])
        self.assertEqual({c["binary"] for c in starts}, {str(self.home / "cursor-agent")})
        # each turn, queued ones too, reads the file as it is then
        self.assertEqual([c["key"] for c in starts], ["launch-key", "rotated-key", "rotated-key"])
        kept = (self.home / "harness-state" / "cursor" / f"{session.session}.json").read_text()
        for secret in ("launch-key", "rotated-key", "ringer-key"):
            self.assertNotIn(secret, kept)
            self.assertNotIn(secret, self.agent.transcript(session.session).read_text())
        key.unlink()
        with self.assertRaisesRegex(HQError, "cannot read HQ_CURSOR_API_KEY_FILE"):
            self.agent.ring(self.idle(), "no key")
        blocked, = self.agent.sessions()
        self.assertEqual(blocked.state, "blocked")
        self.assertIn("cannot read HQ_CURSOR_API_KEY_FILE", blocked.name)

    def test_history_is_checked_where_the_chat_keeps_it_not_where_the_asker_would(self):
        session = self.start("hello")
        self.idle()
        self.agent.stop(session)
        with patch.dict(os.environ, CURSOR_CONFIG_DIR=str(self.home / "elsewhere"), HOME=str(self.home / "x")):
            self.agent.verify_resume(session.session, None)
            self.assertEqual(self.agent.resume(session.session, None, None), session.session)
        self.assertEqual(self.idle().state, "idle")

    def test_a_profile_default_fills_a_pinned_name_the_launcher_left_unset(self):
        own = self.home / "own-config"
        self.agent.p = {**self.agent.p, "env": {**self.agent.p["env"],
                                                "defaults": {"CURSOR_CONFIG_DIR": str(own), "NOT_PINNED": "x"}}}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CURSOR_CONFIG_DIR")
            session = self.start("hello")
        self.idle()
        record = json.loads((self.home / "harness-state" / "cursor" / f"{session.session}.json").read_text())
        self.assertEqual(record["pinned"]["CURSOR_CONFIG_DIR"], str(own))
        self.assertNotIn("NOT_PINNED", record["pinned"])
        self.assertTrue(list(own.glob("chats/*/*/store.db")))         # the CLI ran with the default
        self.agent.stop(session)
        self.agent.verify_resume(session.session, None)                # history is checked where it went
        explicit = self.start("hello")                                 # a launcher's own value wins
        self.idle()
        record = json.loads((self.home / "harness-state" / "cursor" / f"{explicit.session}.json").read_text())
        self.assertEqual(record["pinned"]["CURSOR_CONFIG_DIR"], str(self.home / ".cursor"))

    def test_a_key_in_the_environment_is_refused_at_launch(self):
        with patch.dict(os.environ, CURSOR_API_KEY="plain"), \
                self.assertRaisesRegex(HQError, "HQ_CURSOR_API_KEY_FILE"):
            self.start("hello")
        self.assertEqual(self.agent.sessions(), [])

    def test_a_ring_that_cannot_start_shows_why_until_a_turn_starts(self):
        session = self.start("hello")
        self.idle()
        with self.assertRaisesRegex(HQError, "Authentication required"):
            self.agent.ring(session, "auth")
        blocked, = self.agent.sessions()
        self.assertEqual(blocked.state, "blocked")
        self.assertIn("Authentication required", blocked.name)
        self.assertIsNone(self.agent.last_reply(session.session))
        self.assertEqual(self.agent.ring(blocked, "again"), "resumed")
        self.assertEqual(self.idle().state, "idle")
        self.assertEqual(self.agent.last_reply(session.session)[1], "reply again")

    def test_an_unreadable_record_is_one_blocked_chat(self):
        good = self.start("hello")
        self.idle()
        broken = self.home / "harness-state" / "cursor" / "broken.json"
        broken.write_text("{")
        self.addCleanup(broken.unlink)
        found = {s.session: s for s in self.agent.sessions()}
        self.assertEqual(found[good.session].state, "idle")
        self.assertEqual(found["broken"].state, "blocked")
        self.assertEqual(found["broken"].name, "unreadable record")

    def test_remove_leaves_no_lock_files(self):
        session = self.start("hello")
        self.idle()
        self.agent.remove(session)
        folder = self.home / "harness-state" / "cursor"
        self.assertEqual(sorted(p.suffix for p in folder.iterdir()), [".jsonl"])

    def test_a_one_turn_session_is_told_not_to_wait(self):
        import io
        from hq import cli
        self.assertIsNone(harness.wait_refusal("claude"))
        self.assertIsNone(harness.wait_refusal("codex"))
        self.assertIn("pause", harness.wait_refusal("cursor"))
        with patch.dict(os.environ, HQ_CURSOR_SESSION_ID="abc", CLAUDE_CODE_SESSION_ID="", CODEX_THREAD_ID="",
                        HQ_SESSION_ID=""), patch.object(cli.bus, "wait") as wait, \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            cli.cmd_wait(type("Args", (), {"max": None, "interval": "2"})())
        wait.assert_not_called()
        self.assertIn("Never run `hq wait`", out.getvalue())
