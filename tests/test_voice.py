"""Voice tests: the segmenter's phrase and timing rules, the screen Needle sees (it must match what the model was
trained on), the fixed table from its calls to desk commands, and the /ws/voice socket. The resolver test runs the
real model when ~/.hq/voice/models has it; the rest need only the standard library (and aiohttp for the socket).

    .venv/bin/python -m unittest tests.test_voice
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_hq  # noqa: E402,F401  (first: it sets the tests' person before hq loads)
from hq.voice import settings  # noqa: E402
from hq.voice.cockpit import Screen, color_name  # noqa: E402
from hq.voice.segmenter import Segmenter  # noqa: E402

S = settings.DEFAULTS


def types(actions):
    return [(a["type"], a.get("text") or a.get("which") or "") for a in actions if a["type"] not in ("mode",)]


class SegmenterTest(unittest.TestCase):
    def setUp(self):
        self.g = Segmenter(json.loads(json.dumps(S)))

    def test_plain_speech_is_dictated(self):
        self.assertEqual(types(self.g.final("Fix the login redirect", 1)), [("dictate", "Fix the login redirect")])

    def test_pauses_never_submit(self):
        self.g.final("think about this", 1)
        self.assertEqual(types(self.g.tick(400)), [])

    def test_trigger_starts_a_command_that_fires_after_the_pause(self):
        self.assertEqual(types(self.g.final("Hey cockpit, open billing tiers", 1)), [])
        self.assertEqual(types(self.g.tick(3.9)), [])
        self.assertEqual(types(self.g.tick(4.0)), [("command", "open billing tiers")])
        self.assertEqual(self.g.mode, "dictate")

    def test_interim_words_keep_a_command_open(self):
        self.g.final("hey cockpit open", 1)
        self.g.interim("billing", 3.5)
        self.assertEqual(types(self.g.tick(5)), [])
        self.g.final("billing tiers", 5.5)
        self.assertEqual(types(self.g.tick(8.5)), [("command", "open billing tiers")])

    def test_trigger_mid_sentence_is_dictated(self):
        self.assertEqual(types(self.g.final("we should say hey cockpit less often", 1)),
                         [("dictate", "we should say hey cockpit less often")])

    def test_trigger_split_across_segments(self):
        self.assertEqual(types(self.g.final("okay hey", 1)), [("dictate", "okay")])
        self.assertEqual(types(self.g.final("cockpit maximize", 1.5)), [])
        self.assertEqual(types(self.g.tick(5)), [("command", "maximize")])

    def test_the_trigger_counts_at_the_start_of_a_later_sentence(self):
        self.assertEqual(types(self.g.final("Sounds good. Hey, cockpit. Go back to the wall.", 1)), [("dictate", "Sounds good.")])
        self.assertEqual(types(self.g.tick(4)), [("command", "Go back to the wall.")])

    def test_a_held_trigger_word_is_dictated_when_nothing_completes_it(self):
        self.g.final("ship it hey", 1)
        self.assertEqual(types(self.g.tick(2.1)), [("dictate", "hey")])

    def test_trigger_with_nothing_after_it_lapses(self):
        self.g.final("hey cockpit", 1)
        self.assertEqual(types(self.g.tick(10.9)), [])
        out = types(self.g.tick(11))
        self.assertEqual(out[0][0], "note")
        self.assertEqual(self.g.mode, "dictate")

    def test_submit_now_at_the_end_submits_after_the_wait(self):
        self.assertEqual(types(self.g.final("ship it. Submit now.", 1)), [])
        self.assertEqual(types(self.g.tick(1.69)), [])
        self.assertEqual(types(self.g.tick(1.7)), [("dictate", "ship it."), ("submit", "")])

    def test_submit_now_alone_just_submits(self):
        self.g.final("submit now", 1)
        self.assertEqual(types(self.g.tick(2)), [("submit", "")])

    def test_submit_now_followed_by_words_is_dictated(self):
        self.g.final("make submit now", 1)
        self.assertEqual(types(self.g.interim("send", 1.3)), [("dictate", "make submit now")])
        self.assertEqual(types(self.g.tick(3)), [])

    def test_submit_now_mid_sentence_is_dictated(self):
        self.assertEqual(types(self.g.final("make submit now send Enter", 1)), [("dictate", "make submit now send Enter")])

    def test_submit_now_fires_a_command_at_once(self):
        self.g.final("hey cockpit scroll down", 1)
        self.assertEqual(types(self.g.final("submit now", 1.5)), [("command", "scroll down")])

    def test_control_characters_never_reach_the_window(self):
        self.assertEqual(types(self.g.final("rm -rf\r\nhello\x1b[2J", 1)), [("dictate", "rm -rf hello [2J")])

    def test_followups_repeat_a_scroll_inside_the_window(self):
        self.g.scrolled(10)
        self.assertEqual(types(self.g.final("again", 12)), [("followup", "again")])
        self.assertEqual(types(self.g.final("A little more.", 14)), [("followup", "more")])

    def test_followups_are_words_after_the_window_or_another_command(self):
        self.g.scrolled(10)
        self.assertEqual(types(self.g.final("again", 15.5)), [("dictate", "again")])
        self.g.scrolled(20)
        self.g.cancel_followups()
        self.assertEqual(types(self.g.final("again", 21)), [("dictate", "again")])
        self.g.scrolled(30)
        self.assertEqual(types(self.g.final("do it again", 31)), [("dictate", "do it again")])

    def test_phrase_changes_apply_at_once(self):
        s = json.loads(json.dumps(S))
        s["trigger"], s["submit"] = ["hey deck"], "send it"
        self.g.configure(s)
        self.g.final("hey deck maximize", 1)
        self.assertEqual(types(self.g.tick(4)), [("command", "maximize")])
        self.g.final("all done send it", 5)
        self.assertEqual(types(self.g.tick(6)), [("dictate", "all done"), ("submit", "")])


HEX = {"green": "#1d6b34", "red": "#8a1f1f", "teal": "#13606b", "purple": "#5b2a86", "pink": "#8a2a63",
       "yellow": "#7a6a12", "blue": "#1f3f8a", "grey": "#333333"}


def m(project, oid, task=None):
    return {"address": f"{project}/{task or oid}", "project": project}


# The cockpit Needle's eval was scored on, as the desk would show it.
DATA = {
    "human": "sam",
    "colors": {p: {"bg": HEX[c]} for p, c in [("Hub", "green"), ("Studio", "red"), ("Mobile", "teal"),
               ("API Server", "purple"), ("Studio editor", "pink"), ("Studio site", "yellow"),
               ("hq", "grey"), ("Atlas", "yellow"), ("Replay", "blue")]},
    "orchestrations": [
        {"id": "anb", "title": "Add New button", "members": [m("Hub", "anb"), m("Studio", "anb"), m("Mobile", "anb")],
         "asks": [{"id": 7, "from": "Mobile/anb", "to": "sam", "orch": "anb", "question": "Ship the build to TestFlight now?",
                   "choices": ["yes", "no"]}]},
        {"id": "nbt", "title": "New billing tiers", "members": [m("API Server", "nbt"), m("Hub", "nbt")], "asks": []},
        {"id": "bc", "title": "Button colors", "members": [m("Studio editor", "bc"), m("Studio site", "bc")], "asks": []},
    ],
    "sessions": [{"session": "s1aaaa", "name": "route weather", "project": "hq"},
                 {"session": "s2bbbb", "name": "browser tabs", "project": "Atlas"},
                 {"session": "s3cccc", "name": "replay game builder", "project": "Replay"},
                 {"session": "s4dddd", "name": "voice spike", "project": "hq"}],
}
VIEW = {"view": "orch", "orch": "anb", "focus": "Hub/anb"}
TRAINED_FACTS = ("view: orchestration Add New button; focused window: Hub; orchestration Add New button: on screen; "
                 "agents: Hub (green), Studio (red), Mobile (teal); orchestration New billing tiers: not on screen; "
                 "agents: API Server (purple), Hub (green); orchestration Button colors: not on screen; agents: Studio "
                 "editor (pink), Studio site (yellow); sessions: route weather (grey), browser tabs (yellow), replay game "
                 "builder (blue), voice spike (grey); open question: Mobile asks Ship the build to TestFlight now?")


LONG = ("Found while writing the pages: the site still promises a feature the server does not have yet, in the "
        "description search engines read first, on the about page and on the home page. The server's own "
        "instructions say it is outside its data. Shall I bring those three places in line, touching only those "
        "sentences?")


def many_asks():
    """Ten long open questions: a prompt as long as the cockpit's when "scroll down" came out as maximize."""
    data = json.loads(json.dumps(DATA))
    for i in range(10):
        o = data["orchestrations"][i % 2]
        o["asks"].append({"id": 8 + i, "from": o["members"][0]["address"], "to": "sam", "orch": o["id"],
                          "question": f"{LONG} ({i})", "choices": [f"yes {8 + i}", f"no {8 + i}"]})
    return data


class ScreenTest(unittest.TestCase):
    def setUp(self):
        self.sc = Screen(DATA, VIEW)

    def run_(self, *calls):
        return self.sc.commands([{"name": n, "arguments": a} for n, a in calls])

    def test_colors_have_spoken_names(self):
        for name, hx in HEX.items():
            self.assertEqual(color_name(hx), name)

    def test_the_screen_matches_what_the_model_was_trained_on(self):
        self.assertEqual(self.sc.facts(), TRAINED_FACTS)
        names = [t["name"] for t in self.sc.tools()]
        self.assertEqual(names, ["go_to", "window", "scroll", "control", "answer"])
        go = self.sc.tools()[0]["parameters"]["properties"]
        self.assertEqual(go["place"]["enum"], ["Add New button", "New billing tiers", "Button colors", "route weather",
                                               "browser tabs", "replay game builder", "voice spike", "the wall", "next thing that needs me"])
        self.assertEqual(go["color"]["enum"], ["green", "red", "teal"])

    def test_places_agents_and_colors_become_desk_commands(self):
        self.assertEqual(self.run_(("go_to", {"place": "New billing tiers"}))[0], [["orch.open", {"orch": "nbt"}]])
        self.assertEqual(self.run_(("go_to", {"agent": "API Server", "place": "New billing tiers"}))[0],
                         [["window.focus", {"orch": "nbt", "member": "API Server/nbt"}]])
        self.assertEqual(self.run_(("go_to", {"agent": "Hub"}))[0],           # on screen wins
                         [["window.focus", {"orch": "anb", "member": "Hub/anb"}]])
        self.assertEqual(self.run_(("go_to", {"color": "teal"}))[0], [["window.focus", {"orch": "anb", "member": "Mobile/anb"}]])
        self.assertEqual(self.run_(("go_to", {"place": "voice spike"}))[0], [["session.open", {"session": "s4dddd"}]])
        self.assertEqual(self.run_(("go_to", {"place": "the wall"}), ("window", {"action": "maximize"}))[0],
                         [["dashboard.show", {}], ["window.maximize", {}]])

    def test_controls_scroll_and_answers(self):
        self.assertEqual(self.run_(("control", {"action": "wake"}))[0], [["orch.wake", {"orch": "anb"}]])
        self.assertEqual(self.run_(("control", {"action": "wake", "orchestration": "Button colors"}))[0], [["orch.wake", {"orch": "bc"}]])
        self.assertEqual(self.run_(("control", {"action": "lid mode off"}))[0], [["lid.set", {"on": False}]])
        self.assertEqual(self.run_(("scroll", {"direction": "down", "count": 3}))[0],
                         [["view.scroll", {"direction": "down", "amount": "pages", "count": 3}]])
        self.assertEqual(self.run_(("answer", {"answer": "yes"}))[0], [["ask.answer", {"ask": 7, "text": "yes"}]])

    def test_needle_sees_one_open_question_the_newest_on_screen(self):
        data = many_asks()
        sc = Screen(data, VIEW)
        self.assertEqual([a["id"] for a in sc.asks], [16])                   # the open orchestration's newest
        self.assertTrue(sc.facts().endswith("open question: Hub asks Found while writing the pages: the site still "
                                            "promises a feature the server does not have yet, in the description "
                                            "search engines read first, on the about page and on the home page."))
        self.assertEqual(sc.tools()[-1]["parameters"]["properties"]["answer"]["enum"], ["yes 16", "no 16"])
        self.assertEqual([a["id"] for a in Screen(data, {"view": "wall"}).asks], [17])   # the newest anywhere
        self.assertEqual(Screen(data, VIEW).commands([{"name": "answer", "arguments": {"answer": "yes 16"}}])[0],
                         [["ask.answer", {"ask": 16, "text": "yes 16"}]])

    def test_a_name_not_on_screen_runs_nothing(self):
        cmds, notes = self.run_(("go_to", {"place": "Deploy pipeline"}))
        self.assertEqual(cmds, [])
        self.assertEqual(len(notes), 1)
        self.assertEqual(self.sc.commands([]), ([], []))

    def test_voice_shows_named_sessions_only_and_spoken_names(self):
        data = json.loads(json.dumps(DATA))
        data["orchestrations"][1]["members"].append(m("api-server", "nbt"))
        data["sessions"] += [{"session": f"x{i}", "name": f"hub-{i:02x}", "project": "hub"} for i in range(20)]
        data["sessions"] += [{"session": f"y{i}", "name": f"named {i}", "project": "hq", "state": "idle"} for i in range(5)]
        data["sessions"].append({"session": "zz", "name": "Bad links in threads", "project": "hq", "state": "blocked"})
        sc = Screen(data, VIEW)
        self.assertNotIn("hub-01", sc.sessions)
        self.assertEqual(len(sc.sessions), 6)
        self.assertEqual(next(iter(sc.sessions)), "Bad links in threads")          # needs Sam: never cut
        self.assertEqual(sc.left_out, 4)
        self.assertEqual(sc.commands([{"name": "go_to", "arguments": {"agent": "api server"}}])[0],
                         [["window.focus", {"orch": "nbt", "member": "api-server/nbt"}]])

    def test_on_the_wall_a_color_means_a_session(self):
        sc = Screen(DATA, {"view": "wall"})
        self.assertIn("view: the wall", sc.facts())
        self.assertEqual(sc.commands([{"name": "go_to", "arguments": {"color": "blue"}}])[0], [["session.open", {"session": "s3cccc"}]])
        self.assertEqual(sc.commands([{"name": "go_to", "arguments": {"color": "grey"}}])[0], [])   # two grey: ambiguous


class SettingsTest(unittest.TestCase):
    def test_the_popover_changes_are_checked(self):
        new = settings.update(S, {"trigger": ["Hey  Cockpit", "hey cockpit", "yo cockpit"], "command_pause": 2,
                                  "followups": {"Again": "again"}, "deepgram": {"key": "abc", "model": "nova-2"}})
        self.assertEqual(new["trigger"], ["hey cockpit", "yo cockpit"])
        self.assertEqual(new["command_pause"], 2.0)
        self.assertEqual(new["followups"], {"again": "again"})
        self.assertEqual(new["deepgram"], {"key": "abc", "model": "nova-2"})
        self.assertEqual(S["deepgram"]["key"], "")                                 # the defaults are untouched
        self.assertEqual(settings.update(new, {"deepgram": {"key": ""}})["deepgram"]["key"], "abc")   # blank keeps it
        self.assertEqual(settings.update(new, {"deepgram": {"key": None}})["deepgram"]["key"], "")   # null clears it
        for bad in ({"trigger": []}, {"submit": "  "}, {"command_pause": 0}, {"threshold": 1.5}, {"threshold": True},
                    {"provider": "siri"}, {"followups": {"again": "jump"}}, {"deepgram": {"model": "whisper"}},
                    {"submit": "hey cockpit"}, {"colour": "red"}):
            with self.assertRaises(ValueError, msg=bad):
                settings.update(S, bad)


    def test_phrases_and_the_cactus_key(self):
        new = settings.update(S, {"phrases": {"That Was Wrong": "wrong", "tell the leads": "message_all"},
                                  "message_pause": 5, "cactus": {"key": "ck"}})
        self.assertEqual(new["phrases"], {"that was wrong": "wrong", "tell the leads": "message_all"})
        self.assertEqual((new["message_pause"], new["cactus"]["key"]), (5.0, "ck"))
        self.assertIs(settings.public(new)["cactus"]["key"], True, "the page never sees the key")
        for bad in ({"phrases": {"x": "jump"}}, {"message_pause": 1}):
            with self.assertRaises(ValueError, msg=bad):
                settings.update(S, bad)


class PhraseSegmenterTest(unittest.TestCase):
    def setUp(self):
        self.g = Segmenter(json.loads(json.dumps(S)))

    def test_a_message_waits_longer_than_a_command(self):
        self.g.final("Hey cockpit, message all orchestrators, wrap up", 1)
        self.assertEqual(types(self.g.tick(4.0)), [], "command_pause would cut a message off mid-thought")
        self.g.final("and report where you are.", 4.5)
        self.assertEqual(types(self.g.tick(8.4)), [])
        got = self.g.tick(8.5)
        self.assertEqual(got[0], {"type": "phrase", "which": "message_all", "rest": "wrap up and report where you are.",
                                  "text": "message all orchestrators, wrap up and report where you are."})

    def test_that_was_wrong_keeps_what_was_meant(self):
        self.g.final("hey cockpit that was wrong, I meant the wall", 1)
        self.assertEqual(self.g.tick(4.0)[0]["rest"], "I meant the wall")
        self.g.final("hey cockpit that’s wrong", 10)
        self.assertEqual(self.g.tick(13)[0], {"type": "phrase", "which": "wrong", "rest": "", "text": "that’s wrong"})

    def test_other_commands_are_unchanged(self):
        self.g.final("hey cockpit wrong window", 1)
        self.assertEqual(types(self.g.tick(4.0)), [("command", "wrong window")])


class ThresholdTest(unittest.TestCase):
    def test_commands_with_effects_need_more_confidence_than_moving_around(self):
        from hq.voice.resolver import needed
        self.assertEqual(needed([["orch.open", {}], ["window.maximize", {}]], S), 0.7)
        self.assertEqual(needed([["orch.open", {}], ["prompt.submit", {}]], S), 0.9)
        for name in ("ask.answer", "orch.wake", "lid.set", "awake.sleep"):
            self.assertEqual(needed([[name, {}]], S), 0.9)
        self.assertEqual(needed([["prompt.clear", {}]], S), 0.7, "Ctrl+Y undoes a clear")


class FakeReasoner:
    name = "fake"

    def __init__(self, calls):
        self.got, self.answer = None, calls

    def calls(self, text, tools, facts):
        self.got = (text, tools, facts)
        return self.answer


class FallbackTest(unittest.TestCase):
    """What Needle would not act on goes to the reasoner with the same words, tools and screen."""

    def setUp(self):
        from hq.voice import reasoner
        self.home = tempfile.mkdtemp()
        os.environ["HQ_HOME"] = self.home
        self.reasoners = reasoner.REASONERS
        self.fake = FakeReasoner([{"name": "go_to", "arguments": {"place": "New billing tiers"}}])
        reasoner.REASONERS = {**self.reasoners, "fake": self.fake}

    def tearDown(self):
        from hq.voice import reasoner
        reasoner.REASONERS = self.reasoners
        os.environ.pop("HQ_HOME", None)
        shutil.rmtree(self.home, ignore_errors=True)

    def needle_unsure(self, said):
        from hq.voice.cockpit import Screen
        screen = Screen(DATA, VIEW)
        return {"id": "abc123", "said": said, "calls": [], "commands": [], "notes": [], "confidence": 0.4,
                "reasoning": None, "ms": 30, "act": False, "by": "needle", "fallback_due": True,
                "_screen": screen, "_tools": screen.tools(), "_facts": screen.facts()}

    def records(self):
        return [json.loads(line) for line in (Path(self.home) / "voice.jsonl").read_text().splitlines()]

    def test_the_reasoner_answers_and_its_answer_runs(self):
        from hq.voice.resolver import Resolver
        r = Resolver({**S, "fallback": "fake"})
        got = r.fallback(self.needle_unsure("reopen new billing tiers"))
        self.assertEqual(got["commands"], [["orch.open", {"orch": "nbt"}]])
        self.assertEqual((got["act"], got["by"], got["id"]), (True, "fake", "abc123"))
        self.assertEqual(self.fake.got[0], "reopen new billing tiers")
        self.assertIn("New billing tiers", self.fake.got[2])
        self.assertNotIn("_screen", Resolver.public(got))
        self.assertEqual(self.records()[0]["fallback"]["by"], "fake")

    def test_a_reasoner_answer_that_names_nothing_on_screen_does_not_run(self):
        from hq.voice.resolver import Resolver
        self.fake.answer = [{"name": "go_to", "arguments": {"place": "Not on screen"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("open the zebra one"))
        self.assertFalse(got["act"])

    def test_an_effect_runs_only_when_the_reasoner_agrees(self):
        from hq.voice.resolver import Resolver
        r = Resolver({**S, "fallback": "fake"})
        sure = {**self.needle_unsure("I'm done talking"), "commands": [["prompt.submit", {}]], "act": True,
                "confidence": 0.92}
        self.fake.answer = []
        got = r.fallback(sure)
        self.assertEqual((got["act"], got["commands"], got["by"]), (False, [["prompt.submit", {}]], "needle"),
                         "offered, not run")
        self.fake.answer = [{"name": "window", "arguments": {"action": "submit the prompt"}}]
        got = r.fallback(sure)
        self.assertEqual((got["act"], got["by"]), (True, "needle+fake"))

    def test_the_reasoner_has_done_and_stop_and_stop_always_asks(self):
        from hq.voice.resolver import Resolver
        data = {**DATA, "sessions": [{"session": "s-aaaa", "name": "studio-9e", "project": "studio"},
                                     {"session": "s-bbbb", "name": "studio-fd", "project": "studio"}]}
        screen = Screen(data, VIEW)
        self.assertNotIn("stop", [t["name"] for t in screen.tools()], "Needle keeps its trained tools")
        self.assertEqual({"done", "stop"} - {t["name"] for t in screen.tools(learned=True)}, set())
        r = {**self.needle_unsure("stop the two studio sessions"), "_screen": screen,
             "_tools": screen.tools(learned=True)}
        self.fake.answer = [{"name": "stop", "arguments": {"sessions": ["studio-9e", "studio-fd"]}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(r)
        self.assertEqual(got["commands"], [["session.stop", {"sessions": ["s-aaaa", "s-bbbb"]}]])
        self.assertFalse(got["act"], "stopping by voice is offered, never run outright")
        self.fake.answer = [{"name": "done", "arguments": {"orchestration": "New billing tiers"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("mark new billing tiers done"))
        self.assertEqual((got["commands"], got["act"]), ([["orch.done", {"orch": "nbt"}]], True))

    def test_the_reasoner_stops_an_agent_by_its_name_and_always_asks(self):
        from hq.voice.resolver import Resolver
        screen = Screen(DATA, VIEW)
        stop = next(t for t in screen.tools(learned=True) if t["name"] == "stop_agent")
        self.assertEqual(stop["parameters"]["required"], ["agent"], "the orchestration is optional, as on the CLI")
        self.assertIn("API Server", stop["parameters"]["properties"]["agent"]["enum"])
        for said, orch, member in (("API Server", "nbt", "API Server/nbt"),      # in one orchestration
                                   ("Hub", "anb", "Hub/anb")):                    # in two: the open one
            r = {**self.needle_unsure(f"stop the {said} agent"), "_tools": screen.tools(learned=True)}
            self.fake.answer = [{"name": "stop_agent", "arguments": {"agent": said}}]
            got = Resolver({**S, "fallback": "fake"}).fallback(r)
            self.assertEqual(got["commands"], [["member.stop", {"member": member, "orch": orch}]])
            self.assertFalse(got["act"], "stopping an agent by voice is offered, never run outright")
        self.fake.answer = [{"name": "stop_agent", "arguments": {"agent": "Hub", "orchestration": "New billing tiers"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("stop hub in billing"))
        self.assertEqual(got["commands"], [["member.stop", {"member": "Hub/nbt", "orch": "nbt"}]])
        self.fake.answer = [{"name": "stop_agent", "arguments": {"agent": "Nobody"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("stop nobody"))
        self.assertEqual(got["commands"], [], "a name not on screen runs nothing")

    def test_the_reasoner_removes_an_agent_by_its_name_and_always_asks(self):
        from hq.voice.resolver import Resolver
        screen = Screen(DATA, VIEW)
        self.assertIn("remove_agent", {t["name"] for t in screen.tools(learned=True)})
        r = {**self.needle_unsure("take the API Server agent off"), "_tools": screen.tools(learned=True)}
        self.fake.answer = [{"name": "remove_agent", "arguments": {"agent": "API Server"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(r)
        self.assertEqual(got["commands"], [["member.remove", {"member": "API Server/nbt", "orch": "nbt"}]])
        self.assertFalse(got["act"], "removing an agent by voice is offered, never run outright")

    def test_the_reasoner_can_record_that_the_last_command_was_wrong(self):
        from hq.voice.resolver import Resolver, needed
        screen = Screen(DATA, VIEW)
        self.assertIn("wrong", [t["name"] for t in screen.tools(learned=True)])
        self.fake.answer = [{"name": "wrong", "arguments": {"meant": "new billing tiers"}},
                            {"name": "go_to", "arguments": {"place": "New billing tiers"}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("wrong one, I meant new billing tiers"))
        self.assertEqual(got["commands"], [["voice.wrong", {"meant": "new billing tiers"}], ["orch.open", {"orch": "nbt"}]])
        self.assertTrue(got["act"])
        self.assertEqual(needed([["voice.wrong", {}]], S), 0.7, "recording a miss changes nothing on screen")

    def test_the_reasoner_messages_every_lead_in_the_persons_words(self):
        """Said another way ("tell every lead …"), the phrase doesn't match and Haiku has message_all."""
        from hq.voice.resolver import Resolver
        tool = next(t for t in Screen(DATA, VIEW).tools(learned=True) if t["name"] == "message_all")
        self.assertEqual(tool["parameters"]["required"], ["message"])
        self.fake.answer = [{"name": "message_all", "arguments": {"message": " post your progress "}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("tell every lead to post your progress"))
        self.assertEqual((got["commands"], got["act"]), ([["leads.message", {"message": "post your progress"}]], True))
        self.fake.answer = [{"name": "message_all", "arguments": {}}]
        got = Resolver({**S, "fallback": "fake"}).fallback(self.needle_unsure("tell every lead"))
        self.assertEqual(got["commands"], [], "no words, nothing sent")

    def test_outcomes_are_always_kept(self):
        """Sam: every command and what came of it is recorded; retraining from them is the person's call."""
        from hq.voice.resolver import Resolver
        Resolver(S).outcome("abc123", {"what": "corrected", "command": ["dashboard.show", {}]})
        Resolver(S).outcome("abc123", {"what": "ran"})
        self.assertEqual([r["outcome"]["what"] for r in self.records()], ["corrected", "ran"])

    def test_fallback_is_a_setting(self):
        self.assertEqual(S["fallback"], "claude")
        self.assertEqual(settings.update(S, {"fallback": "off"})["fallback"], "off")
        with self.assertRaises(ValueError):
            settings.update(S, {"fallback": "gpt"})


class LearnTest(unittest.TestCase):
    """The loop: what Sam did becomes labels and training rows; the gate decides; versions can be reverted."""

    def setUp(self):
        from hq.voice import reasoner
        self.home = tempfile.mkdtemp()
        os.environ["HQ_HOME"] = self.home
        self.reasoners = reasoner.REASONERS
        self.fake = FakeJudge()
        reasoner.REASONERS = {**self.reasoners, "claude": self.fake}
        screen = Screen(DATA, VIEW)
        self.facts, self.tools = screen.facts(), screen.tools(learned=True)

    def tearDown(self):
        from hq.voice import reasoner
        reasoner.REASONERS = self.reasoners
        os.environ.pop("HQ_HOME", None)
        shutil.rmtree(self.home, ignore_errors=True)

    def log(self, *recs):
        with open(Path(self.home) / "voice.jsonl", "a") as f:
            for r in recs:
                f.write(json.dumps({"ts": "2026-12-20T10:00:00Z", **r}) + "\n")

    def command(self, rid, said, calls, *outcomes, fallback=None):
        self.log({"id": rid, "said": said, "facts": self.facts, "tools": [], "tools_learned": self.tools,
                  "calls": calls, "confidence": 0.8})
        if fallback is not None:
            self.log({"id": rid, "fallback": {"by": "claude", "calls": fallback, "commands": [["x", {}]] if fallback else []}})
        for o in outcomes:
            self.log({"id": rid, "outcome": o})

    def test_what_the_person_did_becomes_labels(self):
        from hq.voice import learn
        go = [{"name": "go_to", "arguments": {"place": "New billing tiers"}}]
        restore = [{"name": "window", "arguments": {"action": "restore"}}]
        self.command("ran1", "open new billing tiers", go, {"what": "ran"})
        self.command("haiku", "reopen new billing tiers", restore, {"what": "ran"}, fallback=go)
        self.command("wrong", "kill grafana", go, {"what": "ran"}, {"what": "wrong", "meant": "stop it"})
        self.command("unclear", "hmm", restore, {"what": "ran"}, {"what": "dismissed"})
        self.command("quiet", "nothing after", [])
        self.fake.verdicts = {"kill grafana": ("wrong", []), "hmm": ("unclear", [])}
        labs = {x["id"]: x for x in learn.labels()}
        self.assertEqual(set(labs), {"ran1", "haiku", "wrong"})
        self.assertEqual(labs["haiku"]["calls"], go, "the reasoner's answer that ran and was kept")
        self.assertTrue(labs["haiku"]["miss"], "Needle had it wrong")
        self.assertEqual((labs["wrong"]["calls"], labs["wrong"]["source"]), ([], "judge"))
        self.assertIn("stop it", self.fake.seen["kill grafana"], "the judge sees what Sam meant")
        learn.labels()
        self.assertEqual(self.fake.count, 2, "judgments are cached, not asked again")
        self.assertEqual(learn.labels()[0]["test"], learn.labels()[0]["test"], "the test split is fixed by id")

    def test_the_learned_functions_come_from_the_registry(self):
        """A model trained on the five tools is scored without every function it never saw (stop_agent was missed
        when it was a hand list), and every registry voice function counts as an effect."""
        from hq.voice import learn
        names = {t["name"] for t in learn.five({"tools": self.tools})["tools"]}
        self.assertEqual(names & {"wrong", "done", "stop", "stop_agent", "message_all"}, set())
        self.assertIn("go_to", names)
        self.assertLessEqual({"answer", "done", "stop", "stop_agent", "message_all"}, learn.EFFECTS)

    def test_a_round_trains_with_the_key_from_settings(self):
        """The cockpit's button: the platform reads only CACTUS_API_KEY, so the round hands it the saved key; with
        none, the button says so before labelling anything."""
        from hq.voice import learn
        saved_env = os.environ.pop("CACTUS_API_KEY", None)
        try:
            with self.assertRaises(learn.HQError):
                learn.start()
            self.assertEqual(learn.state(), {"phase": "idle"}, "nothing started")
            settings.save(settings.update(settings.load(), {"cactus": {"key": "ck-test"}}))
            seen = {}

            def platform(argv, **kw):
                seen.update(argv=argv, key=kw["env"].get("CACTUS_API_KEY"))
                return subprocess.CompletedProcess(argv, 1, "", "stub: no run")
            real, learn.subprocess.run = learn.subprocess.run, platform
            try:
                with self.assertRaises(learn.HQError):
                    learn.run()
            finally:
                learn.subprocess.run = real
            self.assertEqual(seen["key"], "ck-test")
            self.assertEqual(seen["argv"][2:5], ["cactus", "platform", "finetune"])
            self.assertEqual(learn.state()["phase"], "failed")
        finally:
            if saved_env is not None:
                os.environ["CACTUS_API_KEY"] = saved_env

    def test_base_rows_get_the_learned_tools_from_their_own_screen(self):
        from hq.voice import learn
        row = {"system": "view: the wall; orchestration Billing: not on screen; agents: A (red); "
                         "sessions: grafana panel (blue), iam policy (teal)", "query": "q", "answers": [],
               "tools": [{"name": "go_to"}]}
        tools = {t["name"]: t for t in learn.augment(row)["tools"]}
        self.assertEqual(tools["done"]["parameters"]["properties"]["orchestration"]["enum"], ["Billing"])
        self.assertEqual(tools["stop"]["parameters"]["properties"]["sessions"]["items"]["enum"],
                         ["grafana panel", "iam policy"])
        self.assertEqual(tools["stop_agent"]["parameters"]["properties"]["agent"]["enum"], ["A"])
        self.assertIn("wrong", tools)

    def test_base_data_comes_from_the_training_kit_once(self):
        import gzip
        import io
        from hq.voice import learn
        row = {"system": "view: the wall; orchestration Billing: not on screen; agents: A (red)", "query": "q",
               "tools": [{"name": "go_to"}], "answers": []}
        kit = Path(self.home) / "kit"
        kit.mkdir()
        (kit / "validation.jsonl.gz").write_bytes(gzip.compress((json.dumps(row) + "\n").encode()))
        seed, url, urlopen = learn.SEED, learn.SEED_URL, learn.urllib.request.urlopen
        self.addCleanup(setattr, learn, "SEED", seed)
        self.addCleanup(setattr, learn.urllib.request, "urlopen", urlopen)
        learn.SEED = kit
        self.assertEqual([r["query"] for r in learn.base("validation")], ["q"], "from a checkout")
        self.assertIn("wrong", [t["name"] for t in learn.base("validation")[0]["tools"]])
        asked = []
        learn.urllib.request.urlopen = lambda u, timeout=None: (asked.append(u), io.BytesIO(
            gzip.compress((json.dumps({**row, "query": "online"}) + "\n").encode())))[1]
        learn.SEED = Path(self.home) / "no-checkout"
        self.assertEqual([r["query"] for r in learn.base("validation")], ["q"], "kept in ~/.hq after the first time")
        self.assertEqual([r["query"] for r in learn.base("train")], ["online"], "an installed hq downloads it")
        self.assertEqual(asked, [f"{url}/train.jsonl.gz"])

    def test_the_training_kit_ships_the_base_data(self):
        import gzip
        kit = Path(__file__).resolve().parents[1] / "voice" / "training" / "data"
        for name in ("train", "validation", "test"):
            with gzip.open(kit / f"{name}.jsonl.gz", "rt") as f:
                first = json.loads(f.readline())
            self.assertEqual(set(first) - {"reasoning"}, {"system", "query", "tools", "answers"}, name)

    def test_the_gate_and_versions(self):
        from hq.voice import learn
        d = Path(self.home) / "round"
        learn._write(d / "validation.jsonl", [{"system": "", "query": "q", "tools": [], "answers": []}] * 100)
        learn._write(d / "own_test.jsonl", [{"system": "", "query": "k", "tools": [], "answers": []}] * 10)
        scores = {}
        real = learn.score
        learn.score = lambda w, rows, tools: scores[(w, len(rows))]
        self.addCleanup(setattr, learn, "score", real)
        cur = learn.current()["model"]
        scores.update({("new", 100): {"right": 90, "risky": 0}, (cur, 100): {"right": 91, "risky": 0},
                       ("new", 10): {"right": 8, "risky": 0}, (cur, 10): {"right": 6, "risky": 0}})
        self.assertTrue(learn.gate("new", d)["pass"])
        scores[("new", 100)] = {"right": 80, "risky": 0}
        self.assertEqual(learn.gate("new", d)["why"], "worse on validation")
        scores[("new", 100)], scores[("new", 10)] = {"right": 91, "risky": 1}, {"right": 8, "risky": 0}
        self.assertEqual(learn.gate("new", d)["why"], "more confident wrong effects")
        model = Path(self.home) / "new.cact"
        model.write_bytes(b"x")
        dest = learn.promote(model, 4, {"pass": True, "why": "better"}, None)
        self.assertEqual(learn.current(), {"model": str(dest), "tools": "learned"})
        self.assertEqual(learn.revert()["model"], cur)
        self.assertEqual(learn.current(), {"model": cur, "tools": "five"})


class FakeJudge:
    name = "claude"

    def __init__(self):
        self.verdicts, self.seen, self.count = {}, {}, 0

    def complete(self, system, text, schema):
        self.count += 1
        case = json.loads(text)
        self.seen[case["said"]] = text
        verdict, calls = self.verdicts[case["said"]]
        return {"verdict": verdict, "calls": calls, "reasoning": "r"}


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "no node to run the page's screen.js")
class PromptBoxTest(unittest.TestCase):
    def test_real_claude_screens_show_the_input_box_only_when_words_are_safe_to_type(self):
        """Screens captured from `claude attach`: menus, questions and panels have no box (typed words would be
        hotkeys, Enter would pick an option); idle, working and slash-autocomplete screens do."""
        script = ("const {claudeBox}=require(process.argv[1]);const f=require(process.argv[2]);"
                  "const out={};for(const [k,s] of Object.entries(f.screens)){const b=claudeBox(s.lines);out[k]=b&&b.text}"
                  "console.log(JSON.stringify(out))")
        fixtures = ROOT / "tests/fixtures/claude_screens.json"
        got = json.loads(subprocess.run(["node", "-e", script, str(ROOT / "hq/desk/static/screen.js"), str(fixtures)],
                                        capture_output=True, text=True, check=True).stdout)
        want = {k: s["box"] for k, s in json.loads(fixtures.read_text())["screens"].items()}
        self.assertEqual(got, want)
        self.assertIsNone(want["question"])


MODEL = test_hq.REAL_HOME / "voice" / "models" / "cockpit-v3-18L.cact"     # the real one, if trained here


@unittest.skipUnless(MODEL.exists(), f"no voice model at {MODEL}")
@unittest.skipUnless(importlib.util.find_spec("cactus"), "cactus-compute is not installed (hq[voice])")
class ResolverTest(unittest.TestCase):
    def test_the_model_resolves_spoken_commands_on_the_desk(self):
        from hq.voice.resolver import Resolver
        os.environ["HQ_HOME"] = str(Path(__file__).resolve().parent / ".voice-home")
        Path(os.environ["HQ_HOME"]).mkdir(exist_ok=True)
        try:
            r = Resolver({**settings.load(), "model": str(MODEL)})
            cases = [("go to the green window", [["window.focus", {"orch": "anb", "member": "Hub/anb"}]]),
                     ("show the API Server agent in new billing tiers", [["window.focus", {"orch": "nbt", "member": "API Server/nbt"}]]),
                     ("scroll up two pages", [["view.scroll", {"direction": "up", "amount": "pages", "count": 2}]]),
                     ("back to the wall", [["dashboard.show", {}]]),
                     ("delete the button colors orchestration", [])]
            for said, want in cases:
                got = r.resolve(said, DATA, VIEW)
                self.assertEqual(got["commands"], want, said)
            self.assertLess(got["ms"], 2000)
            for said, way in (("scroll down.", "down"), ("scroll up.", "up"), ("scroll down a little bit.", "down")):
                got = r.resolve(said, many_asks(), VIEW)               # six long questions open: still a scroll
                self.assertEqual([(n, a.get("direction")) for n, a in got["commands"]], [("view.scroll", way)], said)
        finally:
            import shutil
            shutil.rmtree(os.environ.pop("HQ_HOME"), ignore_errors=True)


import test_desk  # noqa: E402  (as a module, so its own tests don't run twice from here)


@unittest.skipIf(test_desk.server is None, "the desk's packages are not installed (.venv)")
class VoiceSocketTest(test_desk.DeskTest):
    PORT = 4798

    def test_dictation_and_submit_over_the_socket(self):
        self.keyed()

        async def talk():
            ws = await self.client.ws_connect("/ws/voice", headers={"Origin": self.origin})
            first = json.loads((await ws.receive()).data)
            self.assertEqual(first["type"], "settings")
            self.assertIs(first["settings"]["deepgram"]["key"], False)
            await ws.send_str(json.dumps({"type": "transcript", "text": "hello there submit now", "final": True}))
            got = []
            while len(got) < 2:
                got.append(json.loads((await asyncio.wait_for(ws.receive(), 3)).data))
            await ws.close()
            return got

        got = self.run_(talk())
        self.assertEqual(got, [{"type": "dictate", "text": "hello there"}, {"type": "submit"}])

    def test_the_command_list_comes_from_the_page_with_live_choices(self):
        self.keyed()
        self.assertEqual(self.run_(self.client.get("/api/commands")).status, 503)     # no page yet
        page = [
            {"name": "orch.open", "title": "Open an orchestration", "voice": True,
             "args": [{"name": "orch", "type": "string", "description": "The orchestration", "choices": "orch"}]},
            {"name": "ask.answer", "title": "Answer a question",
             "args": [{"name": "ask", "type": "integer", "description": "", "choices": "ask"},
                      {"name": "text", "type": "string", "description": "The answer"}]},
            {"name": "orch.closeout", "title": "Close out", "voice": False,
             "args": [{"name": "orch", "type": "string", "choices": "orch"}]},
            {"name": "view.scroll", "args": [{"name": "direction", "type": "string", "enum": ["up", "down"]},
                                             {"name": "evil", "type": "function"}, {"name": "x", "type": "string", "choices": "secrets"}]},
            "not a command",
        ]

        async def connect():
            ws = await self.client.ws_connect("/ws", headers={"Origin": self.origin})
            await ws.receive()                                    # the first state push
            await ws.send_str(json.dumps({"type": "commands", "commands": page}))
            for _ in range(50):
                if self.desk.commands is not None:
                    break
                await asyncio.sleep(0.02)
            await ws.close()
        self.run_(connect())
        self.desk.last_state = {
            "human": "sam", "orchestrations": [{"id": "nbo-3f2a", "title": "New button", "description": "the button",
                                               "members": []}],
            "finished": [{"id": "old-1", "title": "Old work"}],
            "asks": [{"id": 7, "to": "sam", "from": "hub", "question": "Ship it?", "choices": ["yes", "no"]},
                     {"id": 8, "to": "hub", "from": "hq", "question": "not for Sam"}],
            "sessions": [], "shells": [], "projects": []}
        got = {c["name"]: c for c in self.get_json("/api/commands")["commands"]}
        self.assertEqual([c["value"] for c in got["orch.open"]["args"][0]["choices"]], ["nbo-3f2a", "old-1"])
        self.assertEqual(got["orch.open"]["args"][0]["choices"][0]["label"], "New button")
        self.assertEqual([(c["value"], c["choices"]) for c in got["ask.answer"]["args"][0]["choices"]],
                         [(7, ["yes", "no"])])
        self.assertTrue(got["ask.answer"]["voice"])                           # voice unless the page says not
        self.assertEqual(got["view.scroll"]["args"], [{"name": "direction", "type": "string", "description": "",
                                                       "enum": ["up", "down"]},
                                                      {"name": "x", "type": "string", "description": ""}])
        voice = [c["name"] for c in self.get_json("/api/commands?voice=1")["commands"]]
        self.assertNotIn("orch.closeout", voice)
        self.assertIn("orch.open", voice)

    def test_settings_from_the_popover_are_saved_and_applied(self):
        self.keyed()

        async def talk():
            ws = await self.client.ws_connect("/ws/voice", headers={"Origin": self.origin})
            await ws.receive()
            await ws.send_str(json.dumps({"type": "settings.set", "settings": {"command_pause": 0}}))
            refused = json.loads((await asyncio.wait_for(ws.receive(), 3)).data)
            await ws.send_str(json.dumps({"type": "settings.set", "settings": {"submit": "send it",
                                                                               "deepgram": {"key": "k123"}}}))
            saved = json.loads((await asyncio.wait_for(ws.receive(), 3)).data)
            await ws.send_str(json.dumps({"type": "transcript", "text": "hello send it", "final": True}))
            got = [json.loads((await asyncio.wait_for(ws.receive(), 3)).data) for _ in range(2)]
            await ws.close()
            return refused, saved, got

        refused, saved, got = self.run_(talk())
        self.assertEqual(refused["type"], "settings.error")
        self.assertIn("command_pause", refused["text"])
        self.assertEqual((saved["type"], saved["settings"]["submit"]), ("settings", "send it"))
        self.assertIs(saved["settings"]["deepgram"]["key"], True)                   # the page never sees the key
        self.assertEqual(got, [{"type": "dictate", "text": "hello"}, {"type": "submit"}])   # applied at once
        on_disk = json.loads(settings.path().read_text())
        self.assertEqual((on_disk["submit"], on_disk["deepgram"]["key"]), ("send it", "k123"))
        self.assertEqual(oct(settings.path().stat().st_mode & 0o777), "0o600")

    def test_fixed_phrases_never_reach_a_model_and_meant_is_kept(self):
        """'That was wrong, I meant …' marks the last command wrong (Needle once took it for a move); 'message all
        orchestrators …' runs as said. Neither is resolved, so neither becomes a command of its own."""
        self.keyed()
        settings.save(settings.update(settings.load(), {"command_pause": 1.0, "message_pause": 2.0}))

        async def talk():
            ws = await self.client.ws_connect("/ws/voice", headers={"Origin": self.origin})
            await ws.receive()

            async def say(text):
                await ws.send_str(json.dumps({"type": "transcript", "text": text, "final": True}))
                while True:
                    m = json.loads((await asyncio.wait_for(ws.receive(), 5)).data)
                    if m["type"] not in ("mode", "interim"):
                        return m
            wrong = await say("hey cockpit that’s wrong, I meant open billing")
            sent = await say("hey cockpit message all orchestrators: wrap up and report")
            await ws.send_str(json.dumps({"type": "outcome", "id": "abc", "what": "wrong", "meant": "open billing"}))
            await ws.close()
            return wrong, sent

        wrong, sent = self.run_(talk())
        self.assertEqual(wrong, {"type": "wrong", "meant": "I meant open billing"})
        self.assertEqual((sent["type"], sent["act"], sent["by"], sent["id"]), ("calls", True, "phrase", None))
        self.assertEqual(sent["commands"], [["leads.message", {"message": "wrap up and report"}]])
        recs = [json.loads(line) for line in (settings.path().parent / "voice.jsonl").read_text().splitlines()]
        self.assertEqual([r for r in recs if "said" in r], [], "no model was asked")
        self.assertEqual(recs[-1]["outcome"]["meant"], "open billing", "what the person meant is kept for the judge")

    def test_the_voice_socket_needs_the_key(self):
        async def try_it():
            r = await self.client.get("/ws/voice")
            return r.status
        self.assertEqual(self.run_(try_it()), 401)


if __name__ == "__main__":
    unittest.main()
