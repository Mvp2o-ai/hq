"""Model policy, orchestration launches, and collection against isolated HQ homes."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from test_hq import HQTest
from test_transfer import Provider
from hq import actions, address, cli, core, harness, intake, mcp, models, orch, outcomes, seat, verbs
from hq.core import HQError


class Selection(HQTest):
    def setUp(self):
        super().setUp()
        self.hosts = {name: Provider(name) for name in models.WORKERS}
        harness.ADAPTERS.update(self.hosts)
        self.fake = self.hosts["claude"]
        self.parser = cli.build_parser()

    def events(self, kind):
        return [e for e in core.events() if e["kind"] == kind]

    def call(self, tool, **args):
        text, failed, _ = mcp.call(self.parser, tool, args)
        self.assertFalse(failed, text)
        return text

    def test_mcp_choices_and_launch(self):
        props = {t["name"]: t["inputSchema"]["properties"] for t in mcp.tools(self.parser)}
        self.assertEqual(set(props["orch_start"]["model"]["enum"]), {"opus", "gpt-6.3-astra"})
        self.assertEqual(set(props["orch_add"]["model"]["enum"]), set(models.ALL))
        self.call("orch_start", lead="web", title="title", description="brief", cwd=self.tmp.name,
                  harness="codex", model="gpt-6.3-astra")
        provider = self.hosts["codex"]
        self.assertEqual(provider.launched[0]["model"], "gpt-6.3-astra")
        self.assertIn("worker-selection", provider.launched[0]["prompt"])
        oid = self.events("orch.start")[0]["orch"]
        for name, choices in models.WORKERS.items():
            for i, model in enumerate(choices):
                self.call("orch_add", project=name, name=f"test{i}", orch=oid, launch=True,
                          harness=name, model=model, cwd=self.tmp.name, task_type="review", rationale="high-risk")
                self.assertEqual(self.hosts[name].launched[-1]["model"], model)
                start = self.events("worker.start")[-1]
                self.assertEqual((start["requested"], start["model"], start["task"], start["rationale"]),
                                 (model, model, "review", "high-risk"))
                self.assertEqual(orch.get(oid).members[start["address"]].attempt, start["seq"])

    def test_every_lead_start_names_the_entry_point_and_staffing(self):
        """A lead gets the one entry point however it starts: launched, received, taken over or transferred."""
        from hq import launch
        skill = Path(launch.__file__).parent / "skills" / "orchestrate" / "SKILL.md"
        self.assertTrue(skill.is_file())
        self.assertIn("## Create an orchestration", skill.read_text())
        self.assertIn(str(skill.parent.parent), launch.SKILLS_AT)
        self.call("orch_start", lead="web", title="t", description="d", cwd=self.tmp.name)
        oid = self.events("orch.start")[-1]["orch"]
        o = orch.get(oid)
        prompts = {"launched": self.fake.launched[-1]["prompt"],
                   "received": launch.received_lead_kickoff(o, ["api"]),
                   "transferred": launch.continue_kickoff(o, o.members[o.lead], dict(
                       session="s", path="p", harness="claude", cwd="c", format="f", hint=""))}
        self.fake.live["taker"] = "idle"                              # a lead seat no session has held yet
        empty = orch.create("t", "d", "web", address.HUMAN, 3600)
        seat.seat("taker", empty.id, replace=empty.lead)
        prompts["taken over"] = next(text for sid, text in self.fake.rung if sid == "taker")
        for how, prompt in prompts.items():
            with self.subTest(how=how):
                self.assertIn("orchestrate skill", prompt)
                self.assertIn("worker-selection skill", prompt)
                self.assertIn("at every staffing change", prompt)
                self.assertIn(launch.SKILLS_AT, prompt)
        self.assertIn("Create an orchestration", prompts["launched"])
        self.assertIn("orch_verify", prompts["launched"])
        self.assertIn("taking over", prompts["taken over"])
        member = launch.member_kickoff(o, orch.add("api", oid=oid)[1])
        self.assertIn("join-orchestration", member)
        self.assertIn(launch.SKILLS_AT, member)
        self.assertNotIn("worker-selection", member)

    def test_start_and_add_descriptions_carry_the_decision_as_rendered(self):
        described = {t["name"]: t["description"] for t in mcp.tools(self.parser)}
        start, add = described["orch_start"], described["orch_add"]
        for words in ("outcome", "scope", "who decides what across projects", "evidence of success",
                      "smallest capable team", "verifies the work itself", "orchestrate skill"):
            self.assertIn(words, start)
        for words in ("reassess what remains", "already covers it", "risk, cost and how you will verify it",
                      "worker-selection skill", "boundaries", "pushback"):
            self.assertIn(words, add)
        self.assertNotIn("worker-selection", start)              # each at its own decision point
        self.assertIn("worker-selection", described["orch_transfer"])
        self.assertIn("worker-selection", described["orch_seat"])
        self.assertIn("reassess", cli.build_parser()._subparsers._group_actions[0].choices["orch"]
                      ._subparsers._group_actions[0].choices["add"].format_help())

    def test_sol_is_a_codex_worker_only_and_is_pinned_on_launch_and_resume(self):
        self.assertIn("gpt-6.2-sol", models.choices("codex", False))
        self.assertNotIn("gpt-6.2-sol", models.choices("codex", True))
        oid = self.start_orch()
        self.call("orch_add", project="web", orch=oid, launch=True, cwd=self.tmp.name, harness="codex",
                  model="gpt-6.2-sol", task_type="review", rationale="independent-check")
        m = orch.get(oid).members["web/" + oid]
        self.assertEqual((m.harness, m.model, self.hosts["codex"].launched[-1]["model"]),
                         ("codex", "gpt-6.2-sol", "gpt-6.2-sol"))
        self.assertEqual(models.stored("codex", m.session), "gpt-6.2-sol")
        self.transcript("codex", m.session, dict(type="user"))
        seat.continue_member(oid, m.address)                       # same provider: keeps Sol
        self.assertEqual(self.hosts["codex"].launched[-1]["model"], "gpt-6.2-sol")
        for wrong in (dict(harness="claude", model="gpt-6.2-sol"), dict(harness="cursor", model="gpt-6.2-sol")):
            args = dict(project="api", orch=oid, launch=True, cwd=self.tmp.name, **wrong)
            self.assertTrue(mcp.call(self.parser, "orch_add", args)[1])   # refused, never moved to another provider
        with self.assertRaisesRegex(HQError, "worker-only|Unsupported"):
            models.select("codex", "gpt-6.2-sol", True)

    def test_invalid_choices_do_not_create_work_or_briefs(self):
        for h, m in (("cursor", None), ("claude", "sonnet"), ("codex", "gpt-6-luna"),
                     ("codex", "opus"), ("claude", "gpt-6.3-astra")):
            args = dict(lead="web", title="t", description="d", cwd=self.tmp.name, harness=h)
            if m:
                args["model"] = m
            self.assertTrue(mcp.call(self.parser, "orch_start", args)[1])
        self.assertFalse(core.events())
        oid = self.start_orch()
        before = core.events()
        for change in (dict(model="gpt-6-luna"), dict(model="unknown"), dict(launch=False, model="opus"),
                       dict(rationale="secret"), dict(role="lead"), dict(harness="cursor", model="sonnet")):
            args = dict(project="api", orch=oid, launch=True, cwd=self.tmp.name, brief="secret", harness="claude")
            self.assertTrue(mcp.call(self.parser, "orch_add", {**args, **change})[1])
        self.assertEqual(core.events(), before)
        with patch.object(harness, "enabled", return_value=["codex"]), self.assertRaises(HQError):
            models.select("claude", "opus", True)

    def test_worker_omission_keeps_harness_and_model_settings(self):
        oid = self.start_orch()
        for name, host in self.hosts.items():
            with patch.object(harness, "default", return_value=name):
                self.call("orch_add", project=name, orch=oid, cwd=self.tmp.name, launch=True)
                self.assertIsNone(host.launched[-1]["model"])
                start = self.events("worker.start")[-1]
                self.assertEqual((start["harness"], start["requested"], start["model"]), (name, None, None))
        with patch("hq.projects.known", return_value=[dict(repo="web", path=self.tmp.name)]):
            actions.run("member.launch", dict(orch=oid, project="web", brief="test", harness="codex"))
            self.assertIsNone(self.hosts["codex"].launched[-1]["model"])

    def test_worker_result_and_lead_verification_are_independent(self):
        oid = self.start_orch()
        self.call("orch_add", project="web", orch=oid, launch=True, cwd=self.tmp.name)
        worker = "web/" + oid
        with self.agent("hub", "lead-s"):
            self.assertIn("stands down", self.hq("orch", "verify", worker, "--verdict", "verified", code=1))
        with patch.dict(os.environ, HQ_ADDRESS=worker):
            self.call("done", summary="checked", result="passed")
            self.assertIn("Only the lead", self.hq("orch", "verify", worker, "--verdict", "verified", code=1))
        self.assertFalse(self.events("worker.verification"))
        self.assertIn("lead check: pending", self.hq("orch", "show", oid))
        with self.agent("hub", "lead-s"):
            self.call("orch_verify", address=worker, verdict="failed")
            self.assertEqual(orch.get(oid).members[worker].verification, "failed")
            self.call("orch_verify", address=worker, verdict="verified")
            self.assertIn("Only the lead", self.hq("orch", "verify", orch.get(oid).lead, "--verdict", "failed", code=1))
        [sample] = self.events("worker.sample")
        self.assertEqual(sample["result"], "passed")
        self.assertEqual(self.events("worker.verification")[-1]["attempt"], sample["attempt"])
        self.assertIn("lead check: verified", self.hq("orch", "show", oid))

    def test_top_tier_default_and_cockpit(self):
        with patch("hq.projects.known", return_value=[dict(repo="web", path=self.tmp.name)]):
            data = actions.run("orch.start", dict(title="t", description="d", lead="web"))
            self.assertIsNone(self.events("worker.start")[0]["requested"])
            self.assertEqual(self.fake.launched[0]["model"], "opus")
            args = dict(orch=data["orch"], name="qa", project="web", brief="check", harness="codex")
            with self.assertRaises(HQError):
                actions.run("member.launch", dict(args, model="sonnet"))
            result = actions.run("member.launch", dict(args, model="gpt-6-luna"))
            m = orch.get(data["orch"]).members[result["member"]]
            self.assertEqual(m.model, "gpt-6-luna")
            self.assertEqual(self.hosts["codex"].launched[-1]["model"], m.model)
            with self.assertRaises(HQError):
                actions.run("orch.start", dict(title="t", description="d", lead="web", harness="cursor"))

    def test_cursor_cannot_take_a_lead_seat(self):
        oid = self.start_orch()
        self.hosts["cursor"].live["existing"] = "idle"
        before = core.events()
        with self.assertRaisesRegex(HQError, "worker-only"):
            seat.seat("existing", oid, replace=orch.get(oid).lead)
        with self.assertRaisesRegex(HQError, "worker-only"):
            orch.adopt("t", "d", [dict(project="web", harness="cursor", session="existing")])
        with patch.dict(os.environ, HQ_CURSOR_SESSION_ID="existing"), self.assertRaisesRegex(HQError, "worker-only"):
            orch.start("t", "d")
        self.assertEqual(core.events(), before)

    def test_transfer_inherits_only_within_provider_and_ends_old_attempt(self):
        oid = self.start_orch()
        self.hq("orch", "add", "web", "--orch", oid, "--cwd", self.tmp.name, "--launch", "--model", "sonnet")
        m = orch.get(oid).members["web/" + oid]
        self.transcript("claude", m.session, dict(type="user"))
        live, _ = seat.continue_member(oid, m.address)
        self.assertEqual(self.fake.launched[-1]["model"], "sonnet")
        self.assertIsNone(self.events("worker.start")[-1]["requested"])
        self.assertEqual(self.events("worker.sample")[-1]["attempt"], m.attempt)
        self.transcript("claude", live.session, dict(type="user"))
        seat.continue_member(oid, m.address, target="codex", model="gpt-6-luna")
        self.assertEqual(self.hosts["codex"].launched[-1]["model"], "gpt-6-luna")
        samples = self.events("worker.sample")
        self.assertEqual([s["status"] for s in samples], ["transferred", "transferred"])
        self.assertNotEqual(samples[0]["attempt"], samples[1]["attempt"])
        with self.assertRaisesRegex(HQError, "worker-only"):
            seat.continue_member(oid, orch.get(oid).lead, target="cursor")

    def test_override_cannot_widen_or_drop_a_model(self):
        folder = core.home() / "harnesses"
        folder.mkdir()
        (folder / "cursor.toml").write_text('can=["launch"]\n[models]\nlead="grok-test"\n')
        (folder / "claude.toml").write_text('can=["launch"]\n[options]\nmodel = []\n')   # overlays: drop it outright
        with patch.dict(harness.ADAPTERS, {}, clear=True):
            with self.assertRaisesRegex(HQError, "worker-only"):
                models.select("cursor", None, True)
            with self.assertRaisesRegex(HQError, "cannot pin"):
                models.select("claude", "opus", True)

    def test_intake_refuses_a_worker_only_default_before_creating_an_orchestration(self):
        with patch.object(intake, "load"), patch("hq.projects.where", return_value=self.tmp.name), \
                patch.object(harness, "default", return_value="cursor"), self.assertRaisesRegex(HQError, "worker-only"):
            intake.setup("source:id", "t", "d", "app", [])
        self.assertFalse(core.events())

    def test_review_refusal_is_visible(self):
        with patch("hq.review.launch_review", side_effect=HQError("worker-only")):
            self.hq("review-launch", "orch", "web/orch", code=1)
        [notice] = self.events("ask")
        self.assertEqual((notice["from"], notice["orch"], notice["to"]), (address.HQ, "orch", address.HUMAN))
        self.assertIn("hq review-launch orch web/orch", notice["question"])
        self.assertFalse(notice["blocking"])

    def test_adopt_after_worktree_sweep_keeps_provider_but_uses_project_folder(self):
        core.append(dict(kind="orch.member", orch="old", address="web/old", session="stopped",
                         harness="codex", cwd=str(Path(self.tmp.name, "gone"))))
        with patch("hq.projects.where", return_value=Path(self.tmp.name)):
            oid = self.as_json("orch", "adopt", "--title", "t", "--description", "d",
                               "--member", "web=stopped:lead")["id"]
        m = orch.get(oid).members["web/" + oid]
        self.assertEqual((m.harness, m.cwd), ("codex", self.tmp.name))

    def test_managed_model_reaches_argv_after_session_move(self):
        oid = self.start_orch()
        self.hq("orch", "add", "web", "--orch", oid, "--cwd", self.tmp.name, "--launch", "--model", "sonnet")
        m = orch.get(oid).members["web/" + oid]
        host = harness.Managed(harness.profiles()["claude"])
        seat._moved(m.session, "newid", "claude", self.tmp.name)
        moved = orch.get(oid).members[m.address]
        self.assertEqual((moved.model, moved.attempt), ("sonnet", m.attempt))
        with patch.object(host, "_run_argv", return_value="") as run:
            host.resume("newid", "hello", self.tmp.name)
            self.assertIn("--model sonnet", " ".join(run.call_args.args[1]))
            with self.assertRaisesRegex(HQError, "could not find"):
                host.launch(self.tmp.name, "legacy", {}, "hello")
            self.assertNotIn("--model", run.call_args.args[1])
            host.resume("legacy", "hello", self.tmp.name)
            self.assertNotIn("--model", run.call_args.args[1])
            with self.assertRaisesRegex(HQError, "could not find"):
                host.launch(self.tmp.name, "test", {}, "hello", worktree="tree", model="opus")
            argv = run.call_args.args[1]
            self.assertEqual((argv[argv.index("--model")+1], argv[argv.index("-w")+1]), ("opus", "tree"))
            host.p["options"].pop("model")
            with self.assertRaisesRegex(HQError, "cannot pin"):
                host.resume("newid", "hello", self.tmp.name)

    def transcript(self, provider, session, *rows):
        path = Path(self.tmp.name, session + ".jsonl")
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.hosts[provider].transcripts[session] = path

    def test_durable_outcome_moved_session_pause_resume_and_privacy(self):
        oid = self.start_orch()
        with patch.dict(os.environ, HQ_NOW="1000"):
            self.hq("orch", "add", "web", "--orch", oid, "--launch", "--cwd", self.tmp.name, "--model", "sonnet",
                    "--brief", "secret", "--task-type", "design", "--rationale", "ambiguous")
        m = orch.get(oid).members["web/" + oid]
        row = dict(type="assistant", message=dict(id="one", model="claude-sonnet-5", content="secret",
                   usage=dict(input_tokens=10, output_tokens=1, cache_read_input_tokens=2)))
        self.transcript("claude", m.session, row, row)
        with patch.dict(os.environ, HQ_ADDRESS=m.address, HQ_NOW="1010"):
            self.hq("pause", "secret")
            os.environ["HQ_NOW"] = "1015"
            self.hq("pause", "secret")
            seat._moved(m.session, "second", m.harness, self.tmp.name)
            self.transcript("claude", "second", row, dict(row, message=dict(row["message"], id="two")))
            os.environ["HQ_NOW"] = "1060"
            self.hq("status", "secret")
            os.environ["HQ_NOW"] = "1075"
            self.hq("done", "secret", "--result", "passed")
        outcomes.sample(m, "removed", "incomplete")
        samples = self.events("worker.sample")
        self.assertEqual([s["tokens"] for s in samples], [13, 13, 26])
        self.assertEqual([s["unpaused_seconds"] for s in samples], [10, 10, 25])
        self.assertEqual(samples[-1]["result"], "passed")
        self.assertEqual(samples[-1]["usage_scope"], "main_thread_to_date")
        self.assertEqual(samples[-1]["observed"], "claude-sonnet-5")
        self.assertNotIn("secret", json.dumps(samples + self.events("worker.start")))

    def test_usage_is_not_context_and_unknown_is_not_zero(self):
        def count(n):
            return dict(type="event_msg", payload=dict(type="token_count", info=dict(
                total_token_usage=dict(total_tokens=n), last_token_usage=dict(input_tokens=7))))
        self.transcript("codex", "one", dict(type="turn_context", payload=dict(model="gpt-6-luna")),
                        count(0), count(42), count(42), count(66))
        self.assertEqual(outcomes.usage("codex", ["one", "one"]), ("gpt-6-luna", 66))
        self.transcript("codex", "two", count(0))
        self.assertEqual(outcomes.usage("codex", ["two"]), (None, 0))
        self.transcript("cursor", "chat", dict(type="system", subtype="init", model="secret text"))
        self.assertEqual(outcomes.usage("cursor", ["chat"]), (None, None))
        self.transcript("cursor", "chat", dict(type="system", subtype="init", model="grok-test"),
                        dict(type="result", usage=dict(inputTokens=0, outputTokens=1)),
                        dict(type="result", usage=dict(inputTokens=2, outputTokens=3)))
        self.assertEqual(outcomes.usage("cursor", ["chat"]), ("grok-test", 6))

    def test_failure_stop_forced_end_and_plain_done(self):
        oid = self.start_orch()
        def add(project, code=0):
            self.hq("orch", "add", project, "--orch", oid, "--launch", "--cwd", self.tmp.name, code=code)
        with patch.object(self.fake, "launch", side_effect=HQError("secret")):
            add("failed", 1)
        for project in ("stop", "unfinished", "remove", "done"):
            add(project)
        verbs.stop_member("stop/" + oid, oid, by=orch.get(oid).lead)
        verbs.remove_member("remove/" + oid, oid, by=orch.get(oid).lead)
        with patch.dict(os.environ, HQ_ADDRESS="done/" + oid):
            self.hq("done", "finished")
        with self.agent("hub", "lead-s"):
            self.hq("done", "forced", "--force")
        samples = self.events("worker.sample")
        self.assertEqual({s["status"]: s["result"] for s in samples},
                         dict(launch_failed="failed", stopped="incomplete", removed="incomplete",
                              done="unverified", ended="incomplete"))
        self.assertTrue(all(s["tokens"] is None for s in samples))
