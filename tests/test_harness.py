"""Harness parts: identity scrubbing, transcript readers, and the app-server host against a fake daemon (a real
unix socket speaking WebSocket JSON-RPC), so no real Codex runs.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("HQ_HOME", tempfile.mkdtemp(prefix="hq-tests-"))

from hq import harness  # noqa: E402
from hq.core import HQError  # noqa: E402
from hq.harness import appserver, transcripts  # noqa: E402


class FakeDaemon:
    """Answers app-server requests from `threads`; records every request in `calls`."""

    def __init__(self, path: str):
        self.path, self.calls, self.threads, self.turns = path, [], {}, {}
        self.n = 0
        self.config: dict = {}                   # the person's own Codex config, as config/read gives it
        self.fail: set[str] = set()              # methods that fail
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(path)
        self.sock.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.sock.close()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._conn, args=(conn,), daemon=True).start()

    def _conn(self, conn):
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += conn.recv(4096)
        head, buf = buf.split(b"\r\n\r\n", 1)
        key = [l.split(b":", 1)[1].strip() for l in head.split(b"\r\n") if l.lower().startswith(b"sec-websocket-key")][0]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        while True:
            while len(buf) < 2:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            op, n, off = buf[0] & 0x0F, buf[1] & 0x7F, 2
            if n == 126:
                n, off = struct.unpack(">H", buf[2:4])[0], 4
            elif n == 127:
                n, off = struct.unpack(">Q", buf[2:10])[0], 10
            while len(buf) < off + 4 + n:
                buf += conn.recv(65536)
            mask, data, buf = buf[off:off + 4], buf[off + 4:off + 4 + n], buf[off + 4 + n:]
            if op == 0x8:
                conn.close()
                return
            msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
            if "id" not in msg:
                continue
            self.calls.append((msg["method"], msg.get("params") or {}))
            try:
                reply = {"id": msg["id"], "result": self.answer(msg["method"], msg.get("params") or {})}
            except KeyError as exc:
                reply = {"id": msg["id"], "error": {"code": -32600, "message": f"thread not found: {exc}"}}
            out = json.dumps(reply).encode()
            size = bytes([len(out)]) if len(out) < 126 else bytes([126]) + struct.pack(">H", len(out)) \
                if len(out) < 65536 else bytes([127]) + struct.pack(">Q", len(out))
            conn.sendall(bytes([0x81]) + size + out)

    def answer(self, method, p):
        if method in self.fail:
            raise KeyError(f"{method} failed")
        if method == "initialize":
            return {"userAgent": "fake"}
        if method == "config/read":
            return {"config": self.config, "origins": {}}
        if method == "thread/start":
            self.n += 1
            tid = f"thread-{self.n}"
            self.threads[tid] = {"id": tid, "cwd": p.get("cwd"), "status": {"type": "idle"}, "name": None,
                                 "createdAt": 100}
            return {"thread": self.threads[tid]}
        if method == "thread/name/set":
            self.threads[p["threadId"]]["name"] = p["name"]
            return {}
        if method == "turn/start":
            t = self.threads[p["threadId"]]
            if t["status"]["type"] == "notLoaded":
                raise KeyError(p["threadId"])
            t["status"] = {"type": "active", "activeFlags": []}
            self.turns[p["threadId"]] = "turn-1"
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        if method == "thread/list":
            return {"data": [self.threads[i] for i in p.get("includedThreadIds") or self.threads
                             if i in self.threads], "nextCursor": None}
        if method == "thread/resume":
            t = self.threads[p["threadId"]]
            t["status"] = {"type": "idle"}
            return {"thread": t}
        if method == "thread/turns/list":
            turn = self.turns.get(p["threadId"])
            return {"data": [{"id": turn, "status": "inProgress"}] if turn else []}
        if method == "turn/steer":
            return {"turnId": p["expectedTurnId"]}
        if method == "turn/interrupt":
            self.turns.pop(p["threadId"], None)
            self.threads[p["threadId"]]["status"] = {"type": "idle"}
            return {}
        if method == "thread/archive":
            self.threads.pop(p["threadId"])
            return {}
        raise AssertionError(f"unexpected {method}")


PROFILE = {
    "name": "box", "binary": "box", "style": "app-server", "session_env": "BOX_THREAD",
    "identity_env": ["BOX_TOOL"], "can": ["list", "launch", "resume", "stop", "remove", "ring", "deliver",
                                            "worktree", "permission_mode"],
    "commands": {"serve": ["daemon", "start"]},
    "thread": {"env": ["shell", "set"], "env_exclude": ["shell", "exclude"]},
    "permission_modes": {"plan": {"sandbox": "read-only", "approvalPolicy": "never"}},
    "status": {"active": "busy", "waitingOnApproval": "waiting", "idle": "idle", "notLoaded": ""},
}


class AppServerHost(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="hq-as-", dir="/tmp")    # short: unix socket paths are limited
        self.home = Path(tempfile.mkdtemp(prefix="hq-home-"))
        self.env = mock.patch.dict(os.environ, {"HQ_HOME": str(self.home)})
        self.env.start()
        sock = os.path.join(self.dir, "d.sock")
        self.daemon = FakeDaemon(sock)
        self.a = appserver.AppServer({**copy.deepcopy(PROFILE), "server": {"socket": sock, "client": "hq"}})

    def tearDown(self):
        self.daemon.close()
        self.env.stop()

    def calls(self, method):
        return [p for m, p in self.daemon.calls if m == method]

    def test_launch_starts_a_thread_with_its_env_settings_and_first_turn(self):
        self.daemon.config = {"shell": {"set": {"EDITOR": "vi"}, "exclude": ["AWS_*"]}}      # the person's own
        with mock.patch.object(harness, "identity_env", return_value=["HQ_ADDRESS", "CLAUDE_CODE_*", "BOX_THREAD"]):
            s = self.a.launch("/work", "studio", {"HQ_ADDRESS": "web/t1"}, "go", permission_mode="plan")
        [start] = self.calls("thread/start")
        self.assertEqual(start["cwd"], "/work")
        self.assertNotIn("model", start)
        self.assertNotIn("model", self.calls("turn/start")[0])
        self.assertEqual(start["config"]["shell"]["set"], {"EDITOR": "vi", "HQ_ADDRESS": "web/t1"})
        # every other identity (and an hq home not given) is kept out of the thread's shell, beside the person's
        # own excludes; its own identity and the address it is given stay
        self.assertEqual(start["config"]["shell"]["exclude"], ["AWS_*", "CLAUDE_CODE_*", "HQ_HOME"])
        self.assertNotIn("sandbox", start["config"])                 # nothing of hq's home is opened
        self.assertEqual((start["sandbox"], start["approvalPolicy"]), ("read-only", "never"))
        self.assertEqual(self.calls("turn/start")[0]["input"], [{"type": "text", "text": "go"}])
        self.assertEqual(self.calls("thread/name/set")[0]["name"], "studio")
        self.assertEqual((s.session, s.kind, s.process), ("thread-1", "background", "busy"))

    def test_model_on_thread_first_turn_idle_mail_and_resume(self):
        model = "gpt-6-luna"
        s = self.a.launch("/work", "studio", {}, "go", model=model)
        self.assertEqual(self.calls("thread/start")[0]["model"], model)
        self.daemon.threads[s.session]["status"] = {"type": "idle"}
        self.assertEqual(self.a.ring(self.a.sessions()[0], "mail"), "rang")
        self.daemon.threads[s.session]["status"] = {"type": "notLoaded"}
        self.assertEqual(self.a.ring(self.a.sessions()[0], "more"), "resumed")
        self.assertEqual(self.calls("thread/resume")[0]["model"], model)
        self.assertEqual([t["model"] for t in self.calls("turn/start")], [model] * 3)

    def test_personal_defaults_cover_untracked_resume_and_explicit_modes_win(self):
        self.a.p["thread"]["settings"] = {"sandbox": "danger-full-access", "approvalPolicy": "never"}
        self.daemon.threads["external"] = {"id": "external", "cwd": "/prior"}
        self.a.resume("external", None, None)
        [params] = self.calls("thread/resume")
        self.assertNotIn("cwd", params)
        self.assertEqual((params["sandbox"], params["approvalPolicy"]), ("danger-full-access", "never"))
        self.a.launch("/work", "restricted", {}, "go", permission_mode="plan")
        self.assertEqual(self.calls("thread/start")[0]["sandbox"], "read-only")

    def test_sessions_are_hqs_own_threads_with_live_state(self):
        self.a.launch("/work", "studio", {}, "go")
        self.daemon.threads["stranger"] = {"id": "stranger", "status": {"type": "idle"}}
        [s] = self.a.sessions()
        self.assertEqual((s.session, s.process, s.state, s.name), ("thread-1", "busy", "working", "studio"))
        self.daemon.threads["thread-1"]["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
        self.assertEqual((self.a.sessions()[0].process, self.a.sessions()[0].state), ("waiting", "blocked"))
        self.daemon.threads["thread-1"]["status"] = {"type": "notLoaded"}
        self.assertEqual(self.a.sessions()[0].process, "")

    def test_with_the_daemon_down_its_threads_run_nothing(self):
        self.a.launch("/work", "studio", {}, "go")
        self.daemon.close()
        os.unlink(self.a.socket)
        [s] = self.a.sessions()
        self.assertEqual((s.session, s.process, s.cwd), ("thread-1", "", "/work"))

    def test_ring_steers_a_running_turn_starts_an_idle_one_and_resumes_an_unloaded_one(self):
        with mock.patch.object(harness, "identity_env", return_value=[]):
            self.a.launch("/work", "studio", {"HQ_ADDRESS": "web/t1"}, "go", permission_mode="plan")
        live = self.a.sessions()[0]
        self.assertEqual(self.a.ring(live, "mail"), "queued")
        self.assertEqual(self.calls("turn/steer")[0]["expectedTurnId"], "turn-1")
        self.daemon.threads["thread-1"]["status"] = {"type": "active", "activeFlags": ["waitingOnApproval"]}
        self.assertIsNone(self.a.ring(self.a.sessions()[0], "mail"))       # a person's approval comes first
        self.daemon.threads["thread-1"]["status"] = {"type": "idle"}
        self.assertEqual(self.a.ring(self.a.sessions()[0], "mail"), "rang")
        self.daemon.threads["thread-1"]["status"] = {"type": "notLoaded"}
        with mock.patch.object(harness, "identity_env", return_value=[]):
            self.assertEqual(self.a.ring(self.a.sessions()[0], "mail"), "resumed")
        [resume] = self.calls("thread/resume")
        # the daemon forgot the thread's settings: hq sends them again
        self.assertEqual((resume["config"]["shell"]["set"], resume["sandbox"]), ({"HQ_ADDRESS": "web/t1"}, "read-only"))
        self.assertEqual(self.calls("turn/start")[-1]["input"][0]["text"], "mail")

    def test_hqs_mcp_server_when_connected_speaks_as_the_thread(self):
        self.a.p["thread"]["mcp_servers"] = ["mcp"]
        self.daemon.config = {"mcp": {"hq": {"command": "hq", "args": ["mcp"], "env": {"X": "1"}}, "other": {}}}
        self.a.launch("/work", "studio", {"HQ_ADDRESS": "web/t1"}, "go")
        [start] = self.calls("thread/start")
        self.assertEqual(start["config"]["mcp"], {"hq": {"env": {"X": "1", "HQ_ADDRESS": "web/t1"}}})
        self.daemon.config = {}                      # not connected: nothing is added for it
        self.a.launch("/work", "studio", {"HQ_ADDRESS": "web/t2"}, "go")
        self.assertNotIn("mcp", self.calls("thread/start")[-1]["config"])

    def test_an_idle_thread_the_daemon_let_go_meanwhile_is_resumed(self):
        self.a.launch("/work", "studio", {}, "go")
        self.daemon.threads["thread-1"]["status"] = {"type": "idle"}
        live = self.a.sessions()[0]
        self.daemon.threads["thread-1"]["status"] = {"type": "notLoaded"}      # unloaded after it was listed
        self.assertEqual(self.a.ring(live, "mail"), "resumed")

    def test_a_launch_whose_first_turn_fails_leaves_no_thread_behind(self):
        self.daemon.fail.add("turn/start")
        with self.assertRaises(HQError):
            self.a.launch("/work", "studio", {}, "go")
        self.assertEqual((self.a._threads(), self.calls("thread/archive")), ({}, [{"threadId": "thread-1"}]))

    def test_a_broken_state_file_is_an_error_not_an_empty_list(self):
        self.a.launch("/work", "studio", {}, "go")
        self.a._state_path().write_text("{half")
        with self.assertRaises(HQError):
            self.a.sessions()

    def test_a_dead_daemons_socket_means_nothing_runs(self):
        self.a.launch("/work", "studio", {}, "go")
        self.daemon.close()                          # the socket file stays, nothing answers
        [s] = self.a.sessions()
        self.assertEqual(s.process, "")

    def test_resume_refuses_a_running_thread(self):
        self.a.launch("/work", "studio", {}, "go")
        with self.assertRaises(HQError):
            self.a.resume("thread-1", "again", None)

    def test_stop_interrupts_the_turn_and_remove_archives_and_forgets(self):
        self.a.launch("/work", "studio", {}, "go")
        live = self.a.sessions()[0]
        self.a.stop(live)
        self.assertEqual(self.calls("turn/interrupt"), [{"threadId": "thread-1", "turnId": "turn-1"}])
        self.assertEqual(self.a.sessions(), [])              # stopped: out of the list, as a CLI's stopped session
        self.a.resume("thread-1", "back", None)
        self.assertEqual([s.session for s in self.a.sessions()], ["thread-1"])
        self.a.remove(live)
        self.assertEqual(self.calls("thread/archive"), [{"threadId": "thread-1"}])
        self.assertEqual(self.a.sessions(), [])
        self.assertEqual(self.a._threads(), {})

    def test_attaching_to_a_thread_nothing_runs_loads_it_with_hqs_settings_first(self):
        self.a.can.add("attach")
        self.a.p["commands"]["attach"] = ["resume", "--remote", "{session}"]
        with mock.patch.object(harness, "identity_env", return_value=[]):
            self.a.launch("/work", "studio", {"HQ_ADDRESS": "web/t1"}, "go", permission_mode="plan")
            self.daemon.threads["thread-1"]["status"] = {"type": "notLoaded"}      # after a daemon restart
            argv = self.a.attach(self.a.sessions()[0])
        self.assertEqual(argv, ["box", "resume", "--remote", "thread-1"])
        # the TUI would load it with the person's own config: hq loads it first, with its address and mode
        [resume] = self.calls("thread/resume")
        self.assertEqual((resume["config"]["shell"]["set"], resume["sandbox"]), ({"HQ_ADDRESS": "web/t1"}, "read-only"))
        self.assertEqual(len(self.calls("turn/start")), 1)               # loaded only: no turn of its own
        self.daemon.threads["thread-1"]["status"] = {"type": "idle"}
        self.a.attach(self.a.sessions()[0])                              # loaded already: attached as it is
        self.assertEqual(len(self.calls("thread/resume")), 1)

    def test_stop_and_remove_with_a_dead_daemons_socket(self):
        self.a.launch("/work", "studio", {}, "go")
        live = self.a.sessions()[0]
        self.daemon.close()                          # the socket file stays, nothing answers
        self.a.stop(live)                            # no turn runs to interrupt
        self.assertEqual(self.a.sessions(), [])
        os.unlink(self.a.socket)
        self.daemon = FakeDaemon(self.a.socket)      # remove starts the daemon to archive the thread
        self.daemon.threads["thread-1"] = {"id": "thread-1", "status": {"type": "notLoaded"}}
        with mock.patch.object(self.a, "_serve"):
            self.a.remove(live)
        self.assertEqual((self.calls("thread/archive"), self.a._threads()), ([{"threadId": "thread-1"}], {}))

    def test_a_thread_the_daemon_no_longer_has_is_not_listed(self):
        self.a.launch("/work", "studio", {}, "go")
        del self.daemon.threads["thread-1"]
        self.assertEqual(self.a.sessions(), [])

    def test_an_unknown_permission_mode_is_refused(self):
        with self.assertRaises(HQError):
            self.a.launch("/work", "studio", {}, "go", permission_mode="yolo")


class LocalProfiles(unittest.TestCase):
    def test_a_local_profile_overlays_the_shipped_one_and_a_new_name_adds_a_harness(self):
        with tempfile.TemporaryDirectory() as shipped, tempfile.TemporaryDirectory() as local:
            Path(shipped, "cli.toml").write_text('name = "cli"\nbinary = "cli"\ncan = ["list", "launch"]\n'
                                                 '[env]\npin = ["PATH"]\n[commands]\nlaunch = ["go"]\n')
            Path(local, "cli.toml").write_text('binary = "/opt/wrap"\ncan = ["list"]\n'
                                               '[env]\ndefaults = { PATH = "/x" }\n')
            Path(local, "box.toml").write_text('name = "box"\nbinary = "box"\n')
            with mock.patch.object(harness, "profile_dirs", return_value=[Path(shipped), Path(local)]):
                found = harness.profiles()
        self.assertEqual(found["cli"], {"name": "cli", "binary": "/opt/wrap", "can": ["list"],   # a list replaces
                                        "env": {"pin": ["PATH"], "defaults": {"PATH": "/x"}},    # tables merge
                                        "commands": {"launch": ["go"]}})                          # kept from shipped
        self.assertEqual(found["box"], {"name": "box", "binary": "box"})


class Identity(unittest.TestCase):
    def test_child_env_drops_every_profiles_identity_and_keeps_the_rest(self):
        profiles = {"claude": {"session_env": "CLAUDE_CODE_SESSION_ID", "identity_env": ["CLAUDE_CODE_*", "CLAUDECODE"]},
                    "box": {"session_env": "BOX_THREAD", "identity_env": "BOX_TOOL"},     # a string is one pattern
                    "bad": {"identity_env": ["*"]}}                                      # never the whole env
        env = {"PATH": "/bin", "HQ_ADDRESS": "web/t1", "HQ_SESSION_ID": "x", "CLAUDE_CODE_SESSION_ID": "c",
               "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDECODE": "1", "BOX_THREAD": "t", "BOX_TOOL": "u", "HOME": "/h"}
        with mock.patch.object(harness, "profiles", return_value=profiles):
            self.assertEqual(harness.child_env(env), {"PATH": "/bin", "HOME": "/h"})

    def test_a_broken_profile_still_drops_hqs_own_identity(self):
        with mock.patch.object(harness, "profiles", side_effect=HQError("bad toml")):
            self.assertEqual(harness.child_env({"HQ_ADDRESS": "a", "PATH": "/bin"}), {"PATH": "/bin"})

    def test_shipped_profiles_each_name_a_session_env_and_a_known_style_and_reader(self):
        for name, p in harness.profiles().items():
            self.assertTrue(p.get("session_env"), name)
            self.assertIn(p.get("style", "managed"), harness.STYLES, name)
            self.assertIn(p.get("transcript_format"), transcripts.READERS, name)


class CodexRollout(unittest.TestCase):
    def test_first_prompt_last_reply_and_context(self):
        rows = [{"type": "session_meta", "payload": {"id": "t"}},
                {"type": "response_item", "payload": {"type": "message", "role": "developer",
                                                      "content": [{"type": "input_text", "text": "rules"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": "<environment_context>"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>..."}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": "Fix  the\nbug"}]}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "id": "m1",
                                                      "content": [{"type": "output_text", "text": "On it."}]}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 900}}}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant", "id": "m2",
                                                      "content": [{"type": "output_text", "text": "Done?"}]}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 1200}}}}]
        path = Path(tempfile.mkdtemp()) / "rollout.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        r = transcripts.reader("codex-rollout")
        self.assertEqual(r.first_prompt(path), "Fix the bug")
        self.assertEqual(r.last_reply(path), ("m2", "Done?"))
        spec = harness.profiles()["codex"]["context"]
        self.assertEqual(r.context_tokens(path, spec), 1200)


if __name__ == "__main__":
    unittest.main()
