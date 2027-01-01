"""MCP Tasks over `hq mcp --http`: the person's ask and a message awaiting its first reply, followed to their end.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import HQTest  # noqa: E402

from hq import address, cli, core, mcp, state, tasks  # noqa: E402

PLAIN = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
TASKS = {**PLAIN, "io.modelcontextprotocol/clientCapabilities": {"extensions": {tasks.EXTENSION: {}}}}


class Tasks(HQTest):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()
        self.oid = self.start_orch()
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
        self.hub, self.studio = f"hub/{self.oid}", f"studio/{self.oid}"

    def rpc(self, method, meta=TASKS, http=True, **params):
        return mcp.handle(self.parser, {"jsonrpc": "2.0", "id": 1, "method": method,
                                        "params": {**params, "_meta": meta}}, tasks=http)

    @contextmanager
    def person(self):
        """The HTTP caller: remote.serve runs every call as the person."""
        os.environ["HQ_ADDRESS"] = address.HUMAN
        try:
            yield
        finally:
            os.environ.pop("HQ_ADDRESS", None)

    def call(self, name, meta=TASKS, **args):
        with self.person():
            return self.rpc("tools/call", meta, name=name, arguments=args)

    def get(self, task_id):
        return self.rpc("tasks/get", taskId=task_id)["result"]

    def ref(self, task_id):
        """The seq of the question or message a task stands for."""
        return next(e["ref"] for e in core.events() if e.get("kind") == "task" and e["task"] == task_id)

    def reply(self, project, session, seq, body):
        with self.agent(project, session):
            self.hq("msg", "read", str(seq))
            self.hq("msg", "reply", str(seq), "Re", body)

    def test_http_offers_tasks_and_stdio_does_not(self):
        caps = self.rpc("server/discover")["result"]["capabilities"]["extensions"]
        self.assertIn(tasks.EXTENSION, caps)
        caps = self.rpc("server/discover", http=False)["result"]["capabilities"]["extensions"]
        self.assertNotIn(tasks.EXTENSION, caps)
        # await_reply is listed over HTTP whatever the list request declares; stdio never lists it
        send = next(t for t in self.rpc("tools/list", PLAIN)["result"]["tools"] if t["name"] == "msg_send")
        self.assertEqual(send["inputSchema"]["properties"]["await_reply"]["type"], "boolean")
        send = next(t for t in self.rpc("tools/list", http=False)["result"]["tools"] if t["name"] == "msg_send")
        self.assertNotIn("await_reply", send["inputSchema"]["properties"])
        # and stdio has no tasks methods at all, even for a client that declares them
        self.assertEqual(self.rpc("tasks/get", http=False, taskId="x")["error"]["code"], -32601)
        with self.person():
            result = self.rpc("tools/call", http=False, name="ask", arguments={"question": "Ship?"})["result"]
        self.assertEqual(result["resultType"], "complete")

    def test_the_persons_ask_is_a_task_until_it_is_answered(self):
        created = self.call("ask", question="Which colour?")["result"]
        self.assertEqual((created["resultType"], created["status"]), ("task", "working"))
        self.assertIsNone(created["ttlMs"])
        task_id = created["taskId"]
        self.assertEqual(self.get(task_id)["status"], "working")      # readable the moment it is returned
        ask = state.open_asks(core.events())[-1]
        self.assertEqual((ask["from"], ask["to"]), (address.HUMAN, address.HUMAN))
        self.hq("answer", str(ask["seq"]), "blue")
        done = self.get(task_id)
        self.assertEqual(done["status"], "completed")
        self.assertIn("blue", done["result"]["content"][0]["text"])
        sc = done["result"]["structuredContent"]
        self.assertEqual((sc["outcome"], sc["ref"], sc["body"]), ("answered", ask["seq"], "blue"))
        self.assertEqual(self.get(task_id), done)                      # every read says the same
        self.parser = cli.build_parser()                              # a reconnect: nothing held in memory
        self.assertEqual(self.get(task_id), done)

    def test_an_ask_to_an_agent_completes_with_its_answer_or_dismissal(self):
        one = self.call("ask", question="Tests green?", to=self.studio)["result"]["taskId"]
        two = self.call("ask", question="Deploy now?", to=self.studio)["result"]["taskId"]
        asks = {a["question"]: a["seq"] for a in state.open_asks(core.events())}
        with self.agent("studio", "cf-s"):
            self.hq("dismiss", str(asks["Deploy now?"]), "--note", "not mine")
            self.assertEqual(self.get(one)["status"], "working")
            self.hq("answer", str(asks["Tests green?"]), "yes, 411 OK")
        first, second = self.get(one), self.get(two)
        self.assertEqual(first["result"]["structuredContent"]["outcome"], "answered")
        self.assertIn("yes, 411 OK", first["result"]["content"][0]["text"])
        self.assertEqual(second["result"]["structuredContent"]["outcome"], "dismissed")
        self.assertIn("not mine", second["result"]["content"][0]["text"])

    def test_a_client_without_tasks_keeps_its_receipt(self):
        before = len(core.events())
        result = self.call("ask", PLAIN, question="Ship?")["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertIn("asked", result["content"][0]["text"])
        self.assertFalse([e for e in core.events()[before:] if e.get("kind") == "task"])
        result = self.call("msg_send", PLAIN, to=self.hub, title="Hi", body="plain")["result"]
        self.assertEqual((result["resultType"], result["structuredContent"]["body"]), ("complete", "plain"))
        self.assertEqual(self.call("msg_send", to=self.hub, title="Hi", body="no wait")["result"]["resultType"],
                         "complete")                                   # Tasks declared, but no await_reply

    def test_each_awaited_message_gets_its_own_first_reply(self):
        a = self.call("msg_send", to=self.hub, title="Status?", body="hub, how far?", await_reply=True)["result"]
        b = self.call("msg_send", to=self.studio, title="Status?", body="studio, how far?", await_reply=True)["result"]
        self.assertEqual((a["resultType"], b["resultType"]), ("task", "task"))
        sent = [e for e in core.events() if e.get("kind") == "message" and e["from"] == address.HUMAN]
        to_hub, to_studio = sent[-2]["seq"], sent[-1]["seq"]
        with self.agent("studio", "cf-s"):                              # unrelated mail to the person
            self.hq("msg", "send", address.HUMAN, "FYI", "unrelated")
        self.assertEqual(self.get(a["taskId"])["status"], "working")
        self.reply("studio", "cf-s", to_studio, "studio: 80%")        # answered in the other order
        self.assertEqual(self.get(a["taskId"])["status"], "working")
        self.reply("hub", "lead-s", to_hub, "hub: 40%")
        self.reply("hub", "lead-s", to_hub, "hub: now 50%")           # a later reply is only mail
        got_a, got_b = self.get(a["taskId"]), self.get(b["taskId"])
        self.assertEqual(got_a["result"]["structuredContent"]["body"], "hub: 40%")
        self.assertEqual(got_b["result"]["structuredContent"]["body"], "studio: 80%")
        sc = got_b["result"]["structuredContent"]                     # the message view's own fields, flat
        self.assertEqual((sc["outcome"], sc["ref"], sc["from"], sc["in_reply_to"]),
                         ("replied", to_studio, self.studio, to_studio))
        self.assertIn("studio: 80%", got_b["result"]["content"][0]["text"])

    def test_await_reply_needs_a_tasks_call_and_one_addressee(self):
        before = len(core.events())
        error = self.call("msg_send", PLAIN, to=self.hub, title="Hi", body="x", await_reply=True)["error"]
        self.assertEqual(error["code"], -32021)
        self.assertEqual(error["data"]["requiredCapabilities"], {"extensions": {tasks.EXTENSION: {}}})
        result = self.call("msg_send", to="all", title="Hi", body="x", await_reply=True)["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(len(core.events()), before)                  # nothing was sent
        with self.person():                                            # stdio: not an argument at all
            result = self.rpc("tools/call", http=False, name="msg_send",
                              arguments={"to": self.hub, "title": "Hi", "body": "x", "await_reply": True})["result"]
        self.assertIn("unknown argument", result["content"][0]["text"])

    def test_cancel_withdraws_the_question_and_keeps_the_mail(self):
        ask_task = self.call("ask", question="Now?", to=self.studio)["result"]["taskId"]
        ask_seq = self.ref(ask_task)
        wait_task = self.call("msg_send", to=self.hub, title="Q", body="q", await_reply=True)["result"]["taskId"]
        sent = self.ref(wait_task)
        mail_before = [e for e in core.events() if e.get("kind") == "message"]
        for task_id in (ask_task, wait_task):
            self.assertEqual(self.get(task_id)["status"], "working")     # waiting before it is cancelled
            self.assertEqual(self.rpc("tasks/cancel", taskId=task_id)["result"], {"resultType": "complete",
                             "_meta": {"io.modelcontextprotocol/serverInfo": mcp.SERVER_INFO}})
            self.assertEqual(self.get(task_id)["status"], "cancelled")
        self.assertNotIn(ask_seq, {a["seq"] for a in state.open_asks(core.events())})
        self.assertEqual([e for e in core.events() if e.get("kind") == "message"], mail_before)   # nobody told
        with self.agent("studio", "cf-s"):
            self.hq("answer", str(ask_seq), "late", code=1)             # closed: the answer is refused
        self.reply("hub", "lead-s", sent, "late reply")               # mail as ever; the task stays cancelled
        self.assertEqual(self.get(wait_task)["status"], "cancelled")
        self.rpc("tasks/cancel", taskId=wait_task)                     # again: acked, nothing changes
        self.assertEqual(sum(e.get("kind") == "task.cancelled" for e in core.events()), 1)

    def test_cancelling_after_the_end_changes_nothing(self):
        task_id = self.call("ask", question="Go?")["result"]["taskId"]
        ask_seq = self.ref(task_id)
        self.hq("answer", str(ask_seq), "go")
        done = self.get(task_id)
        self.rpc("tasks/cancel", taskId=task_id)
        self.assertEqual(self.get(task_id), done)
        self.assertEqual(sum(e.get("kind") == "ask.closed" and e["ref"] == ask_seq for e in core.events()), 1)

    def test_unknown_tasks_and_undeclared_clients_get_the_specs_errors(self):
        self.assertEqual(self.rpc("tasks/get", taskId="nope")["error"],
                         {"code": -32602, "message": tasks.NOT_FOUND})
        self.assertEqual(self.rpc("tasks/cancel", taskId=None)["error"]["code"], -32602)
        task_id = self.call("ask", question="Go?")["result"]["taskId"]
        self.assertEqual(self.rpc("tasks/get", PLAIN, taskId=task_id)["error"]["code"], -32021)
        self.assertEqual(self.rpc("tasks/update", taskId=task_id, inputResponses={})["result"]["resultType"], "complete")

    def test_a_finished_tasks_result_is_a_complete_tool_result(self):
        asked = self.call("ask", question="Which colour?", to=self.studio)["result"]
        sent = self.call("msg_send", to=self.hub, title="Q", body="q", await_reply=True)["result"]
        self.assertEqual(self.get(asked["taskId"])["statusMessage"],
                         f"Waiting for {self.studio} to answer question {self.ref(asked['taskId'])}.")
        self.assertEqual(self.get(sent["taskId"])["statusMessage"],
                         f"Waiting for {self.hub} to reply to message {self.ref(sent['taskId'])}.")
        with self.agent("studio", "cf-s"):
            self.hq("answer", str(self.ref(asked["taskId"])), "blue")
        self.reply("hub", "lead-s", self.ref(sent["taskId"]), "done")
        for task_id in (asked["taskId"], sent["taskId"]):
            got = self.get(task_id)
            self.assertEqual(got["resultType"], "complete")                  # tasks/get's own
            self.assertEqual(got["result"]["resultType"], "complete")        # and the tool result inside it
            self.assertFalse(got["result"]["isError"])

    def test_bad_arguments_are_refused_before_anything_is_sent(self):
        before = len(core.events())
        for wait in ("false", "true", 1, None):
            error = self.call("msg_send", to=self.hub, title="Hi", body="x", await_reply=wait)["error"]
            self.assertEqual(error["code"], -32602, wait)
        for http in (True, False):
            with self.person():
                error = self.rpc("tools/call", http=http, name="msg_send", arguments=["to", self.hub])["error"]
            self.assertEqual(error["code"], -32602)
        self.assertEqual(len(core.events()), before)
        # Tasks is declared only by an extensions map holding a Tasks object
        for caps in ({"extensions": [tasks.EXTENSION]}, {"extensions": {tasks.EXTENSION: True}}, {"tasks": {}}, []):
            meta = {**PLAIN, "io.modelcontextprotocol/clientCapabilities": caps}
            self.assertFalse(tasks.declared({"_meta": meta}), caps)
            self.assertEqual(self.call("ask", meta, question="Go?")["result"]["resultType"], "complete")

    def test_an_answer_written_before_a_cancel_is_the_end(self):
        task_id = self.call("ask", question="Go?", to=self.studio)["result"]["taskId"]
        seq = self.ref(task_id)
        # verbs._close writes the answer, then the ask.closed: a cancel landing between them
        core.append({"kind": "message", "from": self.studio, "to": address.HUMAN, "title": "Answer", "body": "go",
                     "answers": seq, "orch": self.oid})
        self.rpc("tasks/cancel", taskId=task_id)
        core.append({"kind": "ask.closed", "from": self.studio, "ref": seq, "answers": seq})
        got = self.get(task_id)
        self.assertEqual((got["status"], got["result"]["structuredContent"]["body"]), ("completed", "go"))
        self.assertFalse([e for e in core.events() if e.get("withdraws") == seq])     # no withdrawal was written

    def test_polling_slows_as_the_wait_grows(self):
        start = core.now()
        task_id = self.call("ask", question="Go?")["result"]["taskId"]
        for after, ms in ((0, 5_000), (601, 30_000), (3_601, 60_000)):
            os.environ["HQ_NOW"] = str(start + after)
            self.assertEqual(self.get(task_id)["pollIntervalMs"], ms)
