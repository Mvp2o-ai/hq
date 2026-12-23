"""One list of the person's actions (hq/actions.py), read by the CLI's twins, the cockpit and voice: nothing drifts.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hq import ROOT  # noqa: E402

from hq import actions, cli, mcp  # noqa: E402

STATIC = ROOT / "hq" / "desk" / "static"
DESK_ONLY = {"shell.open", "window.close"}          # the desk's own shell windows, not hq actions


class OneSource(unittest.TestCase):
    def test_every_cli_twin_is_a_real_command_and_its_arguments_are_that_commands(self):
        commands = mcp.commands(cli.build_parser())
        for act in actions.ACTIONS:
            if act.cli is None:
                continue
            self.assertIn(act.cli, commands, f"{act.name}: no `hq {' '.join(act.cli)}`")
            dests = {a.dest for a in commands[act.cli]._actions}
            for g in act.args:
                if g.own is None:
                    self.assertIn(g.cli or g.name, dests, f"{act.name}: `hq {' '.join(act.cli)}` has no {g.cli or g.name}")
        self.assertEqual(len(actions.schema()), len(actions.ACTIONS))

    def test_a_twins_arguments_follow_the_cli(self):
        stop = next(a for a in actions.schema() if a["name"] == "member.stop")
        member = next(g for g in stop["args"] if g["name"] == "member")
        self.assertEqual((member["type"], member["choices"]), ("string", "member"))
        self.assertTrue(next(g for g in stop["args"] if g["name"] == "orch").get("optional"),
                        "optional because `hq orch stop --orch` is")

    def test_the_page_calls_only_actions_and_lists_every_one(self):
        page = (STATIC / "app.js").read_text() + (STATIC / "voice.js").read_text() + (STATIC / "screen.js").read_text()
        called = set(re.findall(r'\bact\("([a-z.]+)"', page))
        self.assertEqual(called - set(actions.BY_NAME) - DESK_ONLY, set(), "the page calls an action hq does not have")
        listed = set(re.findall(r'\bserver\("([a-z.]+)"', page))
        self.assertEqual(set(actions.BY_NAME) - listed, set(), "an action missing from the cockpit's command list")
        self.assertEqual(listed - set(actions.BY_NAME), set())

    def test_every_command_voice_emits_exists(self):
        from hq.voice import cockpit
        page = STATIC / "app.js", STATIC / "voice.js"
        commands = set()
        for f in page:                                   # the page's own commands: COMMANDS and voice.js's additions
            commands |= set(re.findall(r'^ "([a-z.]+)":', f.read_text(), re.M))
        source = (ROOT / "hq" / "voice" / "cockpit.py").read_text()
        emitted = set(re.findall(r'\[\["([a-z.]+)"', source)) | set(cockpit.WINDOW.values()) | \
            {name for name, _ in cockpit.CONTROL.values()} | {a.name for a in cockpit.VOICE.values()}
        self.assertTrue(emitted, "found the commands voice emits")
        self.assertEqual(emitted - commands - set(actions.BY_NAME), set(), "voice emits a command nothing runs")

    def test_every_voice_function_is_a_registry_action_and_none_shadows_a_trained_one(self):
        from hq.voice import cockpit
        trained = {t["name"] for t in cockpit.Screen({"orchestrations": [], "sessions": []}, {}).tools()}
        for name, act in cockpit.VOICE.items():
            self.assertIs(actions.BY_NAME[act.name], act)
            self.assertNotIn(name, trained | {"wrong"}, f"{name} would shadow a function Needle was trained on")

    def test_voice_asks_first_where_the_registry_says(self):
        from hq.voice import resolver
        self.assertEqual(resolver.ALWAYS_ASK, actions.ALWAYS_ASK)
        self.assertIn("member.stop", actions.ALWAYS_ASK)
        self.assertIn("member.remove", actions.ALWAYS_ASK)


if __name__ == "__main__":
    unittest.main()
