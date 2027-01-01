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
        self.hosts = {name: Provider(name) for name in models.SUGGESTIONS}
        harness.ADAPTERS.update(self.hosts)
        self.fake = self.hosts["claude"]
        self.parser = cli.build_parser()

    def events(self, kind):
        return [e for e in core.events() if e["kind"] == kind]

    def call(self, tool, **args):
        text, failed, _ = mcp.call(self.parser, tool, args)
        self.assertFalse(failed, text)
        return text

    def test_mcp_accepts_explicit_models_for_leads_and_workers(self):
        props = {t["name"]: t["inputSchema"]["properties"] for t in mcp.tools(self.parser)}
        for tool in ("orch_start", "orch_add", "orch_transfer"):
            self.assertEqual(props[tool]["model"]["type"], "string")
            self.assertNotIn("enum", props[tool]["model"])
            self.assertIn("grok-4.7-medium", props[tool]["model"]["description"])
        for name, model in (("codex", "gpt-6-sol"), ("codex", "gpt-6-luna"), ("claude", "sonnet"),
                            ("claude", "claude-sonnet-5-5"), ("claude", "opus[1m]"), ("cursor", "grok-4.7-medium")):
            with self.subTest(harness=name, model=model):
                self.call("orch_start", lead="web", title="title", description="brief", cwd=self.tmp.name,
                          harness=name, model=model)
                self.assertIn("worker-selection", self.hosts[name].launched[-1]["prompt"])
                oid = self.events("orch.start")[-1]["orch"]
                self.assert_pin(oid, name, model)
                self.call("orch_add", project="api", orch=oid, launch=True, harness=name, model=model,
                          cwd=self.tmp.name, task_type="review", rationale="high-risk")
                self.assert_pin(oid, name, model)
                start = self.events("worker.start")[-1]
                self.assertEqual((start["task"], start["rationale"]), ("review", "high-risk"))

    def assert_pin(self, oid, name, model):
        start = self.events("worker.start")[-1]
        self.assertEqual((start["harness"], start["requested"], start["model"]), (name, model, model))
        member = orch.get(oid).members[start["address"]]
        self.assertEqual((member.attempt, member.model), (start["seq"], model))
        self.assertEqual(models.stored(name, member.session), model)
        self.assertEqual(self.hosts[name].launched[-1]["model"], model)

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

    def test_invalid_choices_do_not_create_work_or_briefs(self):
        for model in ("", "has spaces", "sonnet\n", "model;echo", "model$(echo)", "model|echo", "[1m]"):
            args = dict(lead="web", title="t", description="d", cwd=self.tmp.name, harness="claude", model=model)
            error, failed, _ = mcp.call(self.parser, "orch_start", args)
            self.assertTrue(failed)
            self.assertIn("Invalid model ID", error)
        self.assertFalse(core.events())
        self.assertFalse(self.fake.launched)
        oid = self.start_orch()
        before = core.events()
        for change in (dict(model="m & m"), dict(model=""), dict(launch=False, model="opus"),
                       dict(rationale="secret"), dict(role="lead")):
            args = dict(project="api", orch=oid, launch=True, cwd=self.tmp.name, brief="secret", harness="claude")
            self.assertTrue(mcp.call(self.parser, "orch_add", {**args, **change})[1])
        self.assertEqual(core.events(), before)
        with patch.object(harness, "enabled", return_value=["codex"]), self.assertRaisesRegex(HQError, "not enabled"):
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

    def test_lead_defaults_and_cockpit_overrides(self):
        with patch("hq.projects.known", return_value=[dict(repo="web", path=self.tmp.name)]):
            for provider, model in (("codex", "gpt-6.3-astra"), ("claude", "opus")):
                with patch.object(harness, "default", return_value=provider):
                    data = actions.run("orch.start", dict(title="t", description="d", lead="web"))
                self.assertIsNone(self.events("worker.start")[-1]["requested"])
                self.assertEqual(self.hosts[provider].launched[-1]["model"], model)
            args = dict(orch=data["orch"], name="qa", project="web", brief="check", harness="codex")
            result = actions.run("member.launch", dict(args, model="vendor/model:latest"))
            m = orch.get(data["orch"]).members[result["member"]]
            self.assertEqual(m.model, "vendor/model:latest")
            self.assertEqual(self.hosts["codex"].launched[-1]["model"], m.model)
            cursor = dict(title="t", description="d", lead="web", harness="cursor")
            before = core.events()
            with self.assertRaisesRegex(HQError, "cursor has no default lead model.*--model"):
                actions.run("orch.start", cursor)
            self.assertEqual(core.events(), before)
            data = actions.run("orch.start", dict(cursor, model="grok-4.7-medium"))
            self.assert_pin(data["orch"], "cursor", "grok-4.7-medium")

    def test_existing_cursor_sessions_can_lead(self):
        oid = self.start_orch()
        self.hosts["cursor"].live["seated"] = "idle"
        self.transcript("claude", "lead-s", dict(type="user"))
        seat.seat("seated", oid, replace=orch.get(oid).lead)
        self.assertEqual(orch.get(oid).members[orch.get(oid).lead].session, "seated")
        adopted = orch.adopt("t", "d", [dict(project="web", harness="cursor", session="adopted")])
        self.assertEqual(adopted.members[adopted.lead].harness, "cursor")
        with patch.dict(os.environ, HQ_CURSOR_SESSION_ID="self-led"):
            started = orch.start("t", "d")
        self.assertEqual(started.members[started.lead].session, "self-led")
        self.assertFalse(self.hosts["cursor"].launched)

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

    def test_lead_transfer_inherits_uses_destination_default_or_requires_override(self):
        data = self.as_json("orch", "start", "--lead", "web", "--title", "t", "--description", "d",
                            "--cwd", self.tmp.name, "--harness", "cursor", "--model", "grok-4.7-medium")
        oid, lead = data["id"], data["lead"]
        self.transcript("cursor", data["session"], dict(type="user"))
        live, _ = seat.continue_member(oid, lead)
        self.assertEqual(self.hosts["cursor"].launched[-1]["model"], "grok-4.7-medium")
        self.assertIsNone(self.events("worker.start")[-1]["requested"])
        self.transcript("cursor", live.session, dict(type="user"))
        live, _ = seat.continue_member(oid, lead, target="codex")
        self.assertEqual(self.hosts["codex"].launched[-1]["model"], "gpt-6.3-astra")
        self.transcript("codex", live.session, dict(type="user"))
        before = core.events()
        with self.assertRaisesRegex(HQError, "cursor has no default lead model"):
            seat.continue_member(oid, lead, target="cursor")
        with self.assertRaisesRegex(HQError, "Invalid model ID"):
            seat.continue_member(oid, lead, target="cursor", model="bad model")
        self.assertEqual(core.events(), before)
        with patch.dict(os.environ, HQ_ADDRESS=lead):
            self.call("orch_transfer", address=lead, orch=oid, harness="claude", model="claude-sonnet-5-5")
        self.assert_pin(oid, "claude", "claude-sonnet-5-5")

    def test_adapter_must_support_pinning_and_cursor_still_needs_a_default(self):
        folder = core.home() / "harnesses"
        folder.mkdir()
        (folder / "cursor.toml").write_text('can=["launch"]\n[models]\nlead="grok-test"\n')
        (folder / "claude.toml").write_text('can=["launch"]\n[options]\nmodel = []\n')   # overlays: drop it outright
        with patch.dict(harness.ADAPTERS, {}, clear=True):
            with self.assertRaisesRegex(HQError, "no default lead model"):
                models.select("cursor", None, True)
            with self.assertRaisesRegex(HQError, "cannot pin"):
                models.select("claude", "claude-sonnet-5-5", True)

    def test_intake_requires_a_lead_default_before_creating_an_orchestration(self):
        with patch.object(intake, "load"), patch("hq.projects.where", return_value=self.tmp.name), \
                patch.object(harness, "default", return_value="cursor"), self.assertRaisesRegex(HQError, "no default lead model"):
            intake.setup("source:id", "t", "d", "app", [])
        self.assertFalse(core.events())

    def test_review_refusal_is_visible(self):
        with patch("hq.review.launch_review", side_effect=HQError("cursor has no default lead model")):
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
        model = "claude-sonnet-5-5"
        self.hq("orch", "add", "web", "--orch", oid, "--cwd", self.tmp.name, "--launch", "--model", model)
        m = orch.get(oid).members["web/" + oid]
        host = harness.Managed(harness.profiles()["claude"])
        seat._moved(m.session, "newid", "claude", self.tmp.name)
        moved = orch.get(oid).members[m.address]
        self.assertEqual((moved.model, moved.attempt), (model, m.attempt))
        with patch.object(host, "_run_argv", return_value="") as run:
            host.resume("newid", "hello", self.tmp.name)
            argv = run.call_args.args[1]
            self.assertEqual(argv[argv.index("--model")+1], model)
            with self.assertRaisesRegex(HQError, "could not find"):
                host.launch(self.tmp.name, "legacy", {}, "hello")
            self.assertNotIn("--model", run.call_args.args[1])
            host.resume("legacy", "hello", self.tmp.name)
            self.assertNotIn("--model", run.call_args.args[1])
            with self.assertRaisesRegex(HQError, "could not find"):
                host.launch(self.tmp.name, "test", {}, "hello", worktree="tree", model=model)
            argv = run.call_args.args[1]
            self.assertEqual((argv[argv.index("--model")+1], argv[argv.index("-w")+1]), (model, "tree"))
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
