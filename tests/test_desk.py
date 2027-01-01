"""CLI Cockpit server tests: the key and origin rules, the state the page gets, Sam's actions, and a
real shell over the terminal socket. They need the desk's packages (the repo's .venv):

    .venv/bin/python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_hq  # noqa: E402,F401  (first: it sets the tests' person before hq loads)

try:
    from aiohttp.test_utils import TestClient, TestServer
    from hq.desk import server
except ImportError:            # the core tests run without the desk's packages
    server = None

from test_hq import HQTest  # noqa: E402


@unittest.skipIf(server is None, "the desk's packages are not installed (.venv)")
class DeskTest(HQTest):
    PORT = 4799

    def setUp(self):
        super().setUp()
        os.environ["HQ_NO_RING"] = "1"
        self.loop = asyncio.new_event_loop()
        self.desk = server.Desk(self.PORT)
        self.client = TestClient(TestServer(server.make_app(self.desk), port=self.PORT), loop=self.loop)
        self.loop.run_until_complete(self.client.start_server())
        self.origin = f"http://127.0.0.1:{self.PORT}"

    def tearDown(self):
        self.desk.terms.close_all()
        self.loop.run_until_complete(self.client.close())
        self.loop.close()
        super().tearDown()

    def run_(self, coro):
        return self.loop.run_until_complete(coro)

    def keyed(self):
        r = self.run_(self.client.get(f"/?t={self.desk.token}", allow_redirects=False))
        self.assertEqual(r.status, 302)

    def get_json(self, path):
        r = self.run_(self.client.get(path))
        self.assertEqual(r.status, 200, path)
        return self.run_(r.json())

    def act(self, name, args=None, origin=True):
        headers = {"Origin": self.origin} if origin else {}
        r = self.run_(self.client.post("/api/act", json={"name": name, "args": args or {}}, headers=headers))
        return r.status, self.run_(r.json()) if r.status == 200 else None

    def test_nothing_without_the_key(self):
        for path in ("/", "/api/state", "/static/app.js"):
            self.assertEqual(self.run_(self.client.get(path)).status, 401, path)
        self.assertEqual(self.run_(self.client.get("/?t=wrong")).status, 401)

    def test_the_key_link_sets_a_cookie_and_opens_the_page(self):
        self.keyed()
        r = self.run_(self.client.get("/"))
        self.assertEqual(r.status, 200)
        self.assertIn("CLI Cockpit", self.run_(r.text()))

    def test_actions_only_from_the_pages_own_origin(self):
        self.keyed()
        r = self.run_(self.client.post("/api/act", json={"name": "awake.sleep"}, headers={"Origin": "https://evil.example"}))
        self.assertEqual(r.status, 403)
        self.assertEqual(self.act("awake.sleep", origin=False)[0], 403)
        self.assertEqual(self.act("awake.sleep")[1]["ok"], True)

    def test_a_one_time_link_signs_in_once_and_nothing_shown_carries_the_key(self):
        self.assertNotIn(self.desk.token, self.desk.url)
        link = server.login_link({"port": self.PORT})
        self.assertNotIn(self.desk.token, link)
        self.assertNotIn(link.split("?c=")[1], server._login_file().read_text())   # only its hash is kept
        self.assertEqual(oct(server._login_file().stat().st_mode & 0o777), "0o600")
        path = link.split(str(self.PORT), 1)[1]
        r = self.run_(self.client.get(path, allow_redirects=False))
        self.assertEqual(r.status, 302)
        self.assertEqual(self.run_(self.client.get("/")).status, 200)
        self.client.session.cookie_jar.clear()
        self.assertEqual(self.run_(self.client.get(path, allow_redirects=False)).status, 401)   # used up
        self.assertEqual(self.run_(self.client.get("/?c=guess", allow_redirects=False)).status, 401)
        late = server.login_link({"port": self.PORT})
        with mock.patch.object(server.time, "time", return_value=time.time() + server.LOGIN_TTL + 1):
            self.assertEqual(self.run_(self.client.get(late.split(str(self.PORT), 1)[1],
                                                       allow_redirects=False)).status, 401)   # expired
        self.assertFalse(server._login_file().exists())

    def test_a_new_key_and_desk_json_are_owner_only_from_the_start(self):
        key_file = Path(os.environ["HQ_HOME"]) / "desk-key"
        key_file.unlink()
        seen = []
        real_replace = os.replace
        def replace(src, dst):                       # the moment before the file takes its name
            seen.append(oct(os.stat(src).st_mode & 0o777))
            real_replace(src, dst)
        with mock.patch.object(server.os, "replace", side_effect=replace):
            fresh = server.Desk(self.PORT + 2)
            server._write_private(server.desk_file(), json.dumps({"url": fresh.url, "port": 1, "pid": 1}))
        self.assertEqual(seen, ["0o600", "0o600"])
        self.assertEqual(oct(key_file.stat().st_mode & 0o777), "0o600")
        self.assertNotIn(fresh.token, server.desk_file().read_text())
        self.assertEqual(list(Path(os.environ["HQ_HOME"]).glob(".*.tmp")), [])

    def test_the_key_survives_a_restart(self):
        self.assertEqual(server.Desk(self.PORT + 1).token, self.desk.token)

    def test_state_has_lead_defaults_and_model_suggestions(self):
        self.keyed()
        harnesses = {h["name"]: h for h in self.get_json("/api/state")["harnesses"]}
        for provider, default, suggestions in (
            ("codex", "gpt-6.3-astra", ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"]),
            ("claude", "opus", ["opus", "sonnet"]),
            ("cursor", None, ["grok-4.7-medium"]),
        ):
            self.assertEqual(harnesses[provider]["lead_model"], default)
            self.assertEqual(harnesses[provider]["suggested_models"], suggestions)

    def test_state_has_members_live_sessions_and_one_join_per_member(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["cf-s"] = "busy"
        with self.agent("hub", "lead-s"):
            o = orch_get(oid)
            from hq import orch as orch_mod
            orch_mod.set_session(o, f"studio/{oid}", "cf-s", "claude", "/tmp/wt")
        self.keyed()
        data = self.get_json("/api/state")
        o = data["orchestrations"][0]
        cf = next(m for m in o["members"] if m["project"] == "studio")
        self.assertEqual(cf["live"]["attachable"], True)
        self.assertIn("process", cf["live"], "a window reattaches once its session's process runs again")
        joins = [r for r in o["timeline"] if r["kind"] == "JOINED"]
        self.assertEqual(len(joins), 2)
        self.assertEqual(data["human"], "sam")

    def test_answering_from_the_page_answers_as_the_person(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            ask = self.hq("ask", "Which bucket?", "--blocking").split()[1]
        os.environ["HQ_ADDRESS"] = "sam"          # what `hq desk` sets for itself
        try:
            self.keyed()
            status, body = self.act("ask.answer", {"ask": int(ask), "text": "shared"})
        finally:
            os.environ.pop("HQ_ADDRESS")
        self.assertTrue(body["ok"], body)
        with self.agent("hub", "lead-s"):
            self.assertIn("from:  sam", self.hq("msg", "read"))

    def test_dismissing_from_the_page_closes_the_question_and_tells_the_agent(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            ask = int(self.hq("ask", "Click Always allow for me?").split()[1])
        os.environ["HQ_ADDRESS"] = "sam"
        try:
            self.keyed()
            status, body = self.act("ask.dismiss", {"ask": ask})
        finally:
            os.environ.pop("HQ_ADDRESS")
        self.assertTrue(body["ok"], body)
        self.assertEqual(self.as_json("orch", "show", oid)["asks"], [])
        with self.agent("hub", "lead-s"):
            mail = self.hq("msg", "read")
        self.assertIn("dismissed your question", mail)
        self.assertIn("own judgment", mail)

    def test_the_page_asks_for_this_builds_files_so_an_update_is_never_served_from_cache(self):
        r = self.run_(self.client.get(f"/?t={self.desk.token}"))
        page = self.run_(r.text())
        self.assertIn(f'/static/app.js?v={self.desk.build}"', page)
        self.assertIn(f'/static/style.css?v={self.desk.build}"', page)

    def test_a_refused_action_says_why(self):
        self.keyed()
        status, body = self.act("orch.closeout", {"orch": "nope"})
        self.assertEqual((status, body["ok"]), (200, False))
        self.assertIn("no orchestration", body["error"])

    def test_a_shell_window_runs_and_replays_to_a_new_viewer(self):
        self.keyed()
        status, body = self.act("shell.open", {"cwd": self.tmp.name})
        wid = body["result"]["window"]

        async def session(send: str | None, want: str) -> str:
            ws = await self.client.ws_connect(f"/ws/term?window={wid}", headers={"Origin": self.origin})
            if send:
                await ws.send_str(json.dumps({"t": "in", "d": send}))
            seen = ""
            try:
                while want not in seen:
                    msg = await asyncio.wait_for(ws.receive(), 10)
                    if isinstance(msg.data, bytes):
                        seen += msg.data.decode("utf-8", "replace")
            finally:
                await ws.close()
            return seen

        # The shell's own echo of the command says 40+2; only running it prints 42.
        self.assertIn("hq-desk-42", self.run_(session("echo hq-desk-$((40+2))\r", "hq-desk-42")))
        self.assertIn("hq-desk-42", self.run_(session(None, "hq-desk-42")), "a reconnecting page gets the scrollback")

    def test_a_reconnecting_page_gets_the_full_screen_mode_its_tail_lost(self):
        # Claude's attach view switches to the full-screen buffer once; after 512 KB more output the kept tail has
        # lost that switch, and a page shown only the tail scrolls a scrollback that is not there.
        self.keyed()
        wid = self.act("shell.open", {"cwd": self.tmp.name})[1]["result"]["window"]

        async def session(send: str | None, want: str) -> str:
            ws = await self.client.ws_connect(f"/ws/term?window={wid}", headers={"Origin": self.origin})
            if send:
                await ws.send_str(json.dumps({"t": "in", "d": send}))
            seen = ""
            try:
                while want not in seen:
                    msg = await asyncio.wait_for(ws.receive(), 20)
                    if isinstance(msg.data, bytes):
                        seen += msg.data.decode("utf-8", "replace")
            finally:
                await ws.close()
            return seen

        self.run_(session("printf '\\033[?1049h\\033[?1000;1006h'; head -c 700000 /dev/zero | tr '\\0' x;"
                          " echo; echo hq-full-$((6*7))\r", "hq-full-42"))
        term = self.desk.terms.get(wid)
        self.assertNotIn(b"\x1b[?1049h", bytes(term.buf), "the switch fell out of the kept tail")
        replay = self.run_(session(None, "hq-full-42"))
        self.assertTrue(replay.startswith("\x1b[?1049h"), replay[:40])
        self.assertIn("\x1b[?1000h", replay[:40])
        self.assertIn("\x1b[?1006h", replay[:40])

    def test_the_person_stops_a_member_from_its_card(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["cf-s"] = "busy"
        self.keyed()
        self.assertTrue(self.act("member.stop", {"orch": oid, "member": f"studio/{oid}"})[1]["ok"])
        self.assertEqual(self.fake.stopped, ["cf-s"])
        cf = next(m for m in self.get_json("/api/state")["orchestrations"][0]["members"] if m["project"] == "studio")
        self.assertEqual((cf["state"], cf["done"]["by"]), ("done", "sam"))

    def test_the_person_removes_a_member_from_its_card(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["cf-s"] = "busy"
        self.keyed()
        self.assertTrue(self.act("member.remove", {"orch": oid, "member": f"studio/{oid}"})[1]["ok"])
        self.assertEqual(self.fake.stopped, ["cf-s"])
        o = self.get_json("/api/state")["orchestrations"][0]
        self.assertEqual([m["project"] for m in o["members"]], ["hub"])
        self.assertIn("REMOVED", [r["kind"] for r in o["timeline"]])

    def test_the_person_marks_an_orchestration_and_a_member_done_and_reopens(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.fake.live["cf-s"] = "busy"
        self.keyed()
        self.assertTrue(self.act("member.done", {"orch": oid, "member": f"studio/{oid}"})[1]["ok"])
        o = self.get_json("/api/state")["orchestrations"][0]
        cf = next(m for m in o["members"] if m["project"] == "studio")
        self.assertEqual((cf["state"], cf["done"]["by"]), ("working", "sam"), "a busy session shows working, stood down or not")
        self.assertIn("cf-s", self.fake.live, "done is bookkeeping: the member's session keeps running")
        self.fake.live["cf-s"] = "idle"
        cf = next(m for m in self.get_json("/api/state")["orchestrations"][0]["members"] if m["project"] == "studio")
        self.assertEqual(cf["state"], "done", "once it stops working it shows stood down")
        self.assertTrue(self.act("orch.done", {"orch": oid})[1]["ok"])
        data = self.get_json("/api/state")
        self.assertEqual((data["orchestrations"], data["finished"][0]["ended"]["summary"]), ([], "marked done by Sam"))
        self.assertTrue(self.act("orch.reopen", {"orch": oid})[1]["ok"])
        self.assertEqual(self.get_json("/api/state")["orchestrations"][0]["id"], oid)

    def test_stop_takes_a_list_and_a_closed_session_can_be_resumed(self):
        self.fake.live.update({"loose-a": "idle", "loose-b": "busy"})
        self.keyed()
        status, body = self.act("session.stop", {"sessions": ["loose-a", "loose-b"]})
        self.assertEqual(body["result"]["stopped"], ["loose-a", "loose-b"])
        data = self.get_json("/api/state")
        self.assertEqual(sorted(c["session"] for c in data["closed"]), ["loose-a", "loose-b"])
        self.assertNotIn("loose-a", [s["session"] for s in data["sessions"]])
        self.assertIn("not running", self.act("session.done", {"sessions": ["gone"]})[1]["error"])
        self.assertTrue(self.act("session.reopen", {"session": "loose-a"})[1]["ok"])
        self.assertEqual(self.fake.resumed[-1], ("loose-a", None))
        data = self.get_json("/api/state")
        self.assertEqual([c["session"] for c in data["closed"]], ["loose-b"])
        self.assertIn("loose-a", [s["session"] for s in data["sessions"]])

    def test_stopping_a_member_does_not_close_it(self):
        oid = self.start_orch()
        self.keyed()
        self.assertTrue(self.act("session.stop", {"sessions": ["lead-s"]})[1]["ok"])
        data = self.get_json("/api/state")
        self.assertEqual(data["closed"], [])
        self.assertEqual(data["orchestrations"][0]["members"][0]["state"], "stopped")

    def test_track_makes_a_loose_session_a_one_agent_orchestration(self):
        self.fake.live["loose-t"] = "idle"
        self.keyed()
        r = self.act("session.track", {"session": "loose-t"})[1]["result"]
        data = self.get_json("/api/state")
        o = next(x for x in data["orchestrations"] if x["id"] == r["orch"])
        self.assertEqual([m["session"] for m in o["members"]], ["loose-t"])
        self.assertEqual(o["lead"], r["lead"])
        self.assertNotIn("loose-t", [s["session"] for s in data["sessions"]])
        self.assertIn("already", self.act("session.track", {"session": "loose-t"})[1]["error"])

    def test_dropping_a_session_card_seats_it_and_on_an_agent_replaces_that_agent(self):
        oid = self.start_orch()
        self.fake.live.update({"loose-a": "idle", "loose-b": "idle"})
        self.keyed()
        r = self.act("member.seat", {"orch": oid, "session": "loose-a", "replace": ""})[1]["result"]
        self.assertEqual(r["member"], f"tmp/{oid}")
        source = Path(self.tmp.name, "loose-a.jsonl")
        source.write_text('{"type":"user"}')
        self.fake.transcripts["loose-a"] = source
        r = self.act("member.seat", {"orch": oid, "session": "loose-b", "replace": f"tmp/{oid}"})[1]["result"]
        self.assertIn("stopped the replaced session loose-a", " ".join(r["notes"]))
        data = self.get_json("/api/state")
        member = next(m for m in data["orchestrations"][0]["members"] if m["address"] == f"tmp/{oid}")
        self.assertEqual(member["session"], "loose-b")
        self.assertEqual(self.fake.stopped, ["loose-a"])

    def test_bring_here_is_shared_with_agents_through_the_log(self):
        self.fake.live["tab-s"] = "busy"
        self.fake.kinds["tab-s"] = "interactive"
        self.hq("bring", "tab-s")                          # an agent asked for it from the CLI
        self.keyed()
        self.assertEqual(self.get_json("/api/state")["bringing"], ["tab-s"])
        self.fake.live.pop("tab-s")
        self.desk.build_state()
        self.desk.check_bringing()
        self.assertEqual(self.fake.resumed[-1][0], "tab-s")
        self.assertEqual(self.get_json("/api/state")["bringing"], [])

    def test_show_in_terminal_only_for_a_session_in_a_tab(self):
        from hq import terminal
        self.assertEqual(terminal.tty_path("ttys012\n"), "/dev/ttys012")

    def test_a_session_is_named_by_the_app_it_is_open_in(self):
        from hq import terminal
        tree = {"10": "20 /opt/bin/claude", "20": "30 -zsh",
                "30": "1 /Applications/Cursor.app/Contents/Frameworks/Cursor Helper.app/Contents/MacOS/Cursor Helper",
                "11": "1 /usr/local/bin/claude"}
        saved = terminal.subprocess.run
        terminal.subprocess.run = lambda argv, **kw: type("R", (), {"stdout": tree.get(argv[-1], "")})()
        terminal.host.cache_clear()
        try:
            self.assertEqual(terminal.host(10), ("Cursor", "/Applications/Cursor.app"))
            self.assertEqual(terminal.where(10), "in Cursor: type /exit, or close it")
            self.assertEqual(terminal.host_name(11), "a terminal", "tmux or ssh: no app")
        finally:
            terminal.subprocess.run = saved
            terminal.host.cache_clear()
        self.assertIsNone(terminal.tty_path("??"))
        self.assertIsNone(terminal.tty_path(""))
        self.fake.live["bg-s"] = "idle"
        self.keyed()
        for sid in ("bg-s", "gone"):
            status, body = self.act("session.show", {"session": sid})
            self.assertEqual((status, body["ok"]), (200, False), sid)
            self.assertIn("runs in the background", body["error"])

    def test_a_terminal_for_a_session_that_is_not_running_says_so(self):
        self.keyed()

        async def go():
            ws = await self.client.ws_connect("/ws/term?window=agent:gone", headers={"Origin": self.origin})
            msg = await asyncio.wait_for(ws.receive_json(), 5)
            await ws.close()
            return msg
        self.assertIn("not running", self.run_(go())["text"])

    def test_card_lines_stop_at_claudes_input_box(self):
        rule = "─" * 40
        raw = f"⏺ Built the menu\r\n  ⎿ 41 lines\r\n✻ Running tests…\r\n{rule}\r\n❯ \r\n{rule}\r\n  ⏵⏵ bypass\r\n".encode()
        self.assertEqual(server._screen_lines(raw, 2), ["  ⎿ 41 lines", "✻ Running tests…"])


def orch_get(oid):
    from hq import orch
    return orch.get(oid)



@unittest.skipIf(server is None, "the desk's packages are not installed (.venv)")
class DeskStart(HQTest):
    """Sam: `hq desk` is the one way to start the cockpit, and a dead one never blocks it."""

    def setUp(self):
        super().setUp()
        from hq import service
        from hq.desk import part
        from test_service import FakeLaunchd
        self.service, self.part = service, part
        self.launchd = FakeLaunchd(Path(self.tmp.name, "agents"))
        self.saved_desk = (service.backend, server.open_in_browser)
        service.backend = self.launchd
        self.opened: list[str] = []
        server.open_in_browser = self.opened.append

    def tearDown(self):
        self.service.backend, server.open_in_browser = self.saved_desk
        super().tearDown()

    def dead_pid(self) -> int:
        import subprocess
        p = subprocess.Popen(["true"])
        p.wait()
        return p.pid

    def test_a_desk_json_left_by_a_dead_desk_is_removed(self):
        server.desk_file().write_text(json.dumps({"pid": self.dead_pid(), "url": "old"}))
        self.assertIsNone(server.running())
        self.assertFalse(server.desk_file().exists())

    def test_hq_desk_starts_the_job_waits_for_it_and_opens_the_page(self):
        server.desk_file().write_text(json.dumps({"pid": self.dead_pid(), "url": "old"}))
        self.launchd.on_load = lambda job: server.desk_file().write_text(
            json.dumps({"pid": os.getpid(), "port": 4700, "url": "http://127.0.0.1:4700/?t=k", "token": "k"}))
        out = self.hq("desk")
        self.assertIn(self.service.label("desk"), self.launchd.loaded)
        self.assertIn("CLI Cockpit: http://127.0.0.1:4700/\n", out)      # an older desk.json's keyed url is not shown
        self.assertNotIn("t=k", out)
        opened, = self.opened
        self.assertTrue(opened.startswith("http://127.0.0.1:4700/?c="), opened)

    def test_hq_desk_says_where_to_look_when_the_job_never_comes_up(self):
        self.part.START_WAIT = 0.5
        try:
            out = self.hq("desk", "--no-open", code=1)
        finally:
            self.part.START_WAIT = 20
        self.assertIn("desk.log", out)
        self.assertEqual(self.opened, [])

    def test_a_running_desk_is_opened_not_started_again(self):
        server.desk_file().write_text(json.dumps({"pid": os.getpid(), "port": 4711, "url": "x/?t=k", "token": "k"}))
        self.assertIn("already running: http://127.0.0.1:4711/\n", self.hq("desk"))
        self.assertEqual(self.launchd.loaded, {})
        opened, = self.opened
        self.assertTrue(opened.startswith("http://127.0.0.1:4711/?c="), opened)
        link = self.hq("desk", "--url").strip()
        self.assertTrue(link.startswith("http://127.0.0.1:4711/?c=") and "k" not in link.split("?c=")[0], link)


if __name__ == "__main__":
    unittest.main()
