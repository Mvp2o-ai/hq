"""`hq mcp`: the CLI's commands as MCP tools. The same commands, the same identity, nothing extra.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import ROOT, HQTest  # noqa: E402

from hq import cli, mcp  # noqa: E402


class Mcp(HQTest):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()

    def call(self, name, **args):
        reply = mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                         "params": {"name": name, "arguments": args}})
        result = reply["result"]
        return result["content"][0]["text"], result["isError"]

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

    def test_left_out_commands_are_not_callable(self):
        text, error = self.call("wait")
        self.assertTrue(error)

    def test_the_server_speaks_only_protocol_on_stdout(self):
        lines = "\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "doctor", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}]) + "\n"
        env = {**os.environ, "PYTHONPATH": str(ROOT), "HQ_PROJECT": "studio"}
        out = subprocess.run([sys.executable, "-m", "hq", "mcp"], input=lines, capture_output=True, text=True,
                             env=env, timeout=120).stdout
        replies = [json.loads(l) for l in out.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "hq")
        self.assertIn("studio", replies[2]["result"]["content"][0]["text"])
