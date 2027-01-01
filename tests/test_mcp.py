"""`hq mcp`: the CLI's commands as MCP tools. The same commands, the same identity, nothing extra.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import ROOT, HQTest  # noqa: E402

from hq import cli, mcp  # noqa: E402


META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}


def request(method, mid=7, **params):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": {**params, "_meta": META}}


class Mcp(HQTest):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()

    def rpc(self, method, **params):
        return mcp.handle(self.parser, request(method, **params))

    def call(self, name, **args):
        result = self.call_result(name, **args)
        return result["content"][0]["text"], result["isError"]

    def call_result(self, name, **args):
        return self.rpc("tools/call", name=name, arguments=args)["result"]

    def test_every_cli_command_is_a_tool_unless_it_is_left_out_on_purpose(self):
        names = {t["name"] for t in mcp.tools(self.parser)}
        for path in mcp.commands(self.parser):
            if path[0] in mcp.EXCLUDED:
                self.assertNotIn(mcp.tool_name(path), names)
            else:
                self.assertIn(mcp.tool_name(path), names, f"hq {' '.join(path)} has no tool")
        top = {p[0] for p in mcp.commands(self.parser)}
        self.assertEqual(set(mcp.EXCLUDED) - top, set(), "EXCLUDED names a command that does not exist")

    def test_a_tools_arguments_are_the_commands_flags(self):
        send = next(t for t in mcp.tools(self.parser) if t["name"] == "msg_send")
        props = send["inputSchema"]["properties"]
        self.assertEqual(set(send["inputSchema"]["required"]), {"to", "title"})
        self.assertEqual(props["reply_to"]["type"], "integer")
        ask = next(t for t in mcp.tools(self.parser) if t["name"] == "ask")
        self.assertEqual(ask["inputSchema"]["properties"]["choice"]["type"], "array")
        self.assertEqual(ask["inputSchema"]["properties"]["blocking"]["type"], "boolean")

    def test_an_agent_messages_and_asks_through_the_tools_as_itself(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        with self.agent("studio", "cf-s"):
            text, error = self.call("msg_send", to=f"hub/{oid}", title="Review", body="looks good")
            self.assertFalse(error, text)
            text, error = self.call("ask", question="Ship it?", blocking=True, choice=["yes", "no"])
            self.assertFalse(error, text)
        with self.agent("hub", "lead-s"):
            mail = self.hq("msg", "read")
        self.assertIn(f"from:  studio/{oid}", mail)
        self.assertEqual(self.as_json("asks")[0]["choices"], ["yes", "no"])

    def test_a_refusal_comes_back_as_an_error_with_hqs_words(self):
        text, error = self.call("answer", ask=999, text="x")
        self.assertTrue(error)
        self.assertIn("999", text)
        text, error = self.call("msg_send", to="x", title="t", nope=1)
        self.assertTrue(error)
        self.assertIn("unknown argument", text)

    def test_any_record_can_be_peeked_and_a_failing_command_is_only_that_calls_error(self):
        self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("status", "building")
        seq = max(e["seq"] for e in cli.core.events())
        text, error = self.call("msg_peek", seqs=[seq])
        self.assertFalse(error, text)
        self.assertIn("kind:  status", text)
        with mock.patch.object(cli.bus, "fmt_full", side_effect=KeyError("to")):
            text, error = self.call("msg_peek", seqs=[seq])
        self.assertTrue(error)
        self.assertIn("KeyError", text)

    def test_left_out_commands_are_not_callable(self):
        self.assertEqual(self.rpc("tools/call", name="wait", arguments={})["error"]["code"], -32602)   # no such tool

    def test_the_server_speaks_only_protocol_on_stdout(self):
        lines = "\n".join(json.dumps(m) for m in [
            request("server/discover", 1),
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
            request("tools/call", 2, name="doctor", arguments={}),
            request("tools/call", 3, name="whoami", arguments={})]) + "\nnot json\n"
        env = {**os.environ, "PYTHONPATH": str(ROOT), "HQ_PROJECT": "studio"}
        out = subprocess.run([sys.executable, "-m", "hq", "mcp"], input=lines, capture_output=True, text=True,
                             env=env, timeout=120).stdout
        replies = [json.loads(l) for l in out.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, None])
        self.assertEqual(replies[0]["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "hq")
        self.assertIn("studio", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(replies[3]["error"]["code"], -32700)

    # ----- Protocol 2026-07-28 -----

    def test_discover_names_the_one_version_and_the_apps_extension(self):
        r = self.rpc("server/discover")["result"]
        self.assertEqual(r["resultType"], "complete")
        self.assertEqual(r["supportedVersions"], ["2026-07-28"])
        self.assertEqual(r["capabilities"]["extensions"], {"io.modelcontextprotocol/ui": {}})
        self.assertIn("tools", r["capabilities"])
        self.assertIn("resources", r["capabilities"])
        self.assertEqual((r["ttlMs"], r["cacheScope"]), (0, "public"))

    def test_an_older_client_is_told_the_version_hq_speaks(self):
        r = mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                     "params": {"protocolVersion": "2025-11-25", "capabilities": {}}})
        self.assertEqual(r["error"]["code"], -32022)
        self.assertEqual(r["error"]["data"], {"supported": ["2026-07-28"], "requested": "2025-11-25"})
        other = request("tools/list")
        other["params"]["_meta"] = {**META, "io.modelcontextprotocol/protocolVersion": "2025-11-25"}
        self.assertEqual(mcp.handle(self.parser, other)["error"]["code"], -32022)

    def test_a_stdio_client_may_open_with_an_older_initialize(self):
        session = {}
        def rpc(method, mid=1, tasks=False, **params):
            return mcp.handle(self.parser, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params},
                              tasks=tasks, session=session)
        r = rpc("initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "cursor"})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertEqual(r["capabilities"], {"tools": {}, "resources": {}})   # no Tasks, no extensions
        self.assertNotIn("tasks", json.dumps(r))
        self.assertEqual(r["serverInfo"]["name"], "hq")
        self.assertIsNone(mcp.handle(self.parser, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session=session))
        self.assertEqual(rpc("ping")["result"], {})
        listed = rpc("tools/list")["result"]
        self.assertIn("whoami", {t["name"] for t in listed["tools"]})
        self.assertNotIn("resultType", listed)
        self.assertNotIn("ttlMs", listed)
        for asked in (False, True):           # a legacy connection never gets Tasks, even if a caller asked
            sent = next(t for t in rpc("tools/list", tasks=asked)["result"]["tools"] if t["name"] == "msg_send")
            self.assertNotIn("await_reply", sent["inputSchema"]["properties"])
            self.assertEqual(rpc("tasks/get", tasks=asked, taskId="x")["error"]["code"], -32601)
        called = rpc("tools/call", name="whoami", arguments={})["result"]
        self.assertFalse(called["isError"])
        again = rpc("initialize", protocolVersion="2025-06-18")["error"]                       # once only
        self.assertEqual((again["code"], again["message"]), (-32600, "already initialized"))
        for asked in ("2025-09-01", "2099-01-01"):   # a version hq lacks: it offers its newest, the client decides
            other = {}
            r = mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {"protocolVersion": asked}}, session=other)
            self.assertEqual(r["result"]["protocolVersion"], "2025-11-25")
        r = mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-11-25"}})       # HTTP: still refused
        self.assertEqual(r["error"]["code"], -32022)

    def test_params_that_are_not_an_object_are_refused_not_fatal(self):
        def send(method, params, session):
            return mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 3, "method": method, "params": params},
                              session=session)
        session = {}
        self.assertEqual(send("initialize", [1], session)["error"]["code"], -32602)
        self.assertEqual(session, {})
        send("initialize", {"protocolVersion": "2025-11-25"}, session)
        self.assertEqual(send("tools/list", [1], session)["error"]["code"], -32602)
        self.assertEqual(send("tools/list", [1], None)["error"]["code"], -32602)          # HTTP, as before
        self.assertIn("tools", send("tools/list", {}, session)["result"])

    def test_a_current_client_on_stdio_is_unchanged(self):
        session = {}
        r = mcp.handle(self.parser, request("server/discover"), session=session)["result"]
        self.assertEqual(r["supportedVersions"], ["2026-07-28"])
        self.assertEqual(r["resultType"], "complete")
        bare = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        self.assertEqual(mcp.handle(self.parser, bare, session=session)["error"]["code"], -32602)
        self.assertEqual(session, {})

    def test_the_real_server_answers_an_initialize_then_serves_tools(self):
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}]
        out = subprocess.run([sys.executable, "-m", "hq", "mcp"], cwd=ROOT, capture_output=True, text=True,
                             input="".join(json.dumps(l) + "\n" for l in lines), timeout=60,
                             env=dict(os.environ)).stdout.splitlines()
        first, second = (json.loads(l) for l in out)
        self.assertEqual(first["result"]["protocolVersion"], "2025-06-18")
        self.assertTrue(second["result"]["tools"])

    def test_a_request_without_its_meta_is_malformed(self):
        r = mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        self.assertEqual(r["error"]["code"], -32602)
        self.assertEqual(self.rpc("ping")["error"]["code"], -32601)          # removed in 2026-07-28
        self.assertEqual(self.rpc("tools/call", name="nope", arguments={})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/list", cursor="x")["error"]["code"], -32602)

    def test_every_result_is_complete_and_lists_carry_caching_hints(self):
        for method in ("tools/list", "resources/list", "resources/templates/list"):
            r = self.rpc(method)["result"]
            self.assertEqual(r["resultType"], "complete", method)
            self.assertIn("ttlMs", r, method)
            self.assertIn(r["cacheScope"], ("public", "private"), method)
        self.assertEqual(self.call_result("whoami")["resultType"], "complete")

    # ----- The message view (MCP Apps) -----

    def test_msg_send_and_reply_declare_the_message_view(self):
        tools = {t["name"]: t for t in mcp.tools(self.parser)}
        for name in ("msg_send", "msg_reply"):
            self.assertEqual(tools[name]["_meta"], {"ui": {"resourceUri": "ui://hq/message"}})
        self.assertNotIn("_meta", tools["whoami"])
        self.assertEqual(tools["msg_send"]["inputSchema"]["properties"]["attach"]["type"], "array")
        listed = self.rpc("resources/list")["result"]["resources"]
        self.assertEqual([(r["uri"], r["mimeType"]) for r in listed], [("ui://hq/message", "text/html;profile=mcp-app")])
        view = self.rpc("resources/read", uri="ui://hq/message")["result"]["contents"][0]
        self.assertEqual(view["mimeType"], "text/html;profile=mcp-app")
        self.assertTrue(view["text"].lstrip().lower().startswith("<!doctype html>"))
        self.assertIn("blob:", view["_meta"]["ui"]["csp"]["resourceDomains"])
        self.assertNotIn("connectDomains", view["_meta"]["ui"]["csp"])

    def test_a_sent_file_is_copied_and_read_back_as_a_resource(self):
        oid = self.start_orch()
        src = Path(self.tmp.name) / "chart.png"
        src.write_bytes(b"\x89PNG one")
        with self.agent("hub", "lead-s"):
            result = self.call_result("msg_send", to=f"@{oid}", title="The chart", body="here", attach=[str(src)])
        self.assertFalse(result["isError"], result)
        sent = result["structuredContent"]
        self.assertEqual(sent["title"], "The chart")
        uri = f"hq://attachments/{sent['seq']}/chart.png"
        self.assertEqual(sent["attachments"], [{"name": "chart.png", "mime": "image/png", "size": 8, "uri": uri}])
        self.assertIn({"type": "resource_link", "uri": uri, "name": "chart.png", "mimeType": "image/png", "size": 8},
                      result["content"])
        src.write_bytes(b"changed after sending")
        read = self.rpc("resources/read", uri=uri)["result"]
        self.assertEqual(read["contents"][0]["blob"], base64.b64encode(b"\x89PNG one").decode())
        self.assertEqual(read["cacheScope"], "private")
        gone = self.rpc("resources/read", uri=f"hq://attachments/{sent['seq']}/../events.jsonl")
        self.assertEqual(gone["error"]["code"], -32602)
        self.assertEqual(self.rpc("resources/read", uri="file:///etc/hosts")["error"]["code"], -32602)

    def test_a_missing_file_sends_nothing(self):
        oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            text, error = self.call("msg_send", to=f"@{oid}", title="t", body="b", attach=["/no/such/file.pdf"])
            self.assertTrue(error)
            self.assertIn("no such file", text)
            self.assertNotIn("The chart", self.hq("msg", "inbox", "--all"))
        self.assertEqual([p.name for p in (Path(self.tmp.name) / "attachments").glob("*")], [])

    def test_only_the_latest_messages_keep_their_files(self):
        oid = self.start_orch()
        (Path(self.tmp.name) / "config.toml").write_text("[attachments]\nkeep = 2\n")
        src = Path(self.tmp.name) / "a.txt"
        src.write_text("x")
        seqs = []
        with self.agent("hub", "lead-s"):
            for n in range(3):
                seqs.append(self.call_result("msg_send", to=f"@{oid}", title=f"m{n}", body="b",
                                             attach=[str(src)])["structuredContent"]["seq"])
            self.assertIn("(no longer kept)", self.hq("msg", "peek", str(seqs[0])))
            self.assertIn(str(Path(self.tmp.name) / "attachments" / str(seqs[2]) / "a.txt"),
                          self.hq("msg", "peek", str(seqs[2])))
        kept = sorted(int(p.name) for p in (Path(self.tmp.name) / "attachments").iterdir())
        self.assertEqual(kept, seqs[1:])
        self.assertEqual(self.rpc("resources/read", uri=f"hq://attachments/{seqs[0]}/a.txt")["error"]["code"], -32602)
