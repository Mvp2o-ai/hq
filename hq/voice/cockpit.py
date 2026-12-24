"""The cockpit as Needle was trained to see it, and its answers back as desk commands.

Needle's fine-tune (voice/training/cockpits.py) learned five tools whose enums are the names on screen, plus
the screen as facts in `system`. `Screen` builds exactly that from the desk's state and the page's view, keeping
the names it gave out mapped to ids. `commands()` turns Needle's calls into COMMANDS runs with a fixed table over
those names: it never looks at the words that were said.
"""
from __future__ import annotations

import colorsys
import re

from .. import actions

WALL, NEEDS = "the wall", "next thing that needs me"
WINDOW = {"maximize": "window.maximize", "restore": "window.restore", "clear the prompt": "prompt.clear",
          "submit the prompt": "prompt.submit"}
MAX_SESSIONS = 6        # training screens had up to 5 loose sessions; more names means more look-alikes
MAX_QUESTION = 200      # training questions were one short line; past ~9k characters of prompt Needle stops hearing scrolls
RANK = {"blocked": 0, "working": 1, "idle": 2}
CONTROL = {"mic off": ("mic.off", {}), "lid mode off": ("lid.set", {"on": False}), "let the Mac sleep": ("awake.sleep", {})}


def color_name(hex_bg: str) -> str:
    """A spoken name for a Terminal profile's background (dark, saturated colors)."""
    try:
        r, g, b = (int(hex_bg[i:i + 2], 16) / 255 for i in (1, 3, 5))
    except (ValueError, IndexError, TypeError):
        return "grey"
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    if s < 0.25:
        return "grey"
    h *= 360
    for limit, name in ((15, "red"), (45, "orange"), (70, "yellow"), (160, "green"), (200, "teal"),
                        (250, "blue"), (290, "purple"), (345, "pink"), (360, "red")):
        if h < limit:
            return name
    return "red"


def spoken(name: str) -> str:
    """A repo or task name as it is said: "mobile-app-ai" -> "mobile app ai"."""
    return " ".join(re.split(r"[-_./]+", name)).strip()


def brief(question: str) -> str:
    """A question's first sentence, at most MAX_QUESTION characters: what Needle needs to tell it apart."""
    first = re.split(r"(?<=[.?!])\s", question.strip(), maxsplit=1)[0]
    return first if len(first) <= MAX_QUESTION else first[:MAX_QUESTION].rsplit(" ", 1)[0] + "…"


def nameable(s: dict) -> bool:
    """A session someone named. Claude Code calls unnamed ones "<project>-<2 hex>", which nobody says."""
    name = (s.get("name") or "").strip()
    return bool(name) and not re.fullmatch(re.escape(s.get("project") or "") + r"-[0-9a-f]{2}", name)


def _E(values, desc):
    return {"type": "string", "enum": list(values), "description": desc}


WRONG = {"name": "wrong", "description": "The person says the last voice command did the wrong thing "
         "(\"that was wrong\", \"no\", \"not that\"). Records it so voice learns; if they say what they "
         "meant, also call the tool that does it",
         "parameters": {"type": "object", "properties": {"meant": {
             "type": "string", "description": "what they meant, in their words, if they said"}}, "required": []}}
# Each kind of thing an action names, as a voice parameter over the names on screen.
PARAM = {"orch": "orchestration", "member": "agent", "session": "session"}


def _voice_args(act: actions.Action) -> list[dict]:
    """The action's arguments that name a thing, as the registry gives them (optional or not, from the CLI)."""
    listed = next(x for x in actions.schema([act]))
    return [g for g in listed["args"] if g.get("choices") in PARAM]


def _said_args(act: actions.Action) -> list[dict]:
    """The action's required free-text arguments: the person's own words (a message), passed on as said."""
    listed = next(x for x in actions.schema([act]))
    return [g for g in listed["args"] if g["type"] == "string" and not g.get("choices") and not g.get("optional")]


def learned_tools(titles: list[str], sessions: list[str], agents: list[str] = ()) -> list[dict]:
    """The functions the reasoner has and Needle has not learned yet: `wrong`, and every action marked for voice in
    hq/actions.py, its parameters the names on screen. An action is left out while nothing on screen fits it."""
    names = {"orch": list(titles), "member": list(agents), "session": list(sessions)}
    out = [WRONG]
    for act in actions.ACTIONS:
        if act.voice is None:
            continue
        props, required, fits = {}, [], True
        for g in _voice_args(act):
            kind, optional = g["choices"], g.get("optional", False)
            if not names[kind]:
                fits = fits and optional
                continue
            word = PARAM[kind]
            if g["type"] == "array":
                key = word + "s"
                props[key] = {"type": "array", "items": _E(names[kind], f"a {word}"), "description": f"the {word}s"}
            else:
                key = word
                props[key] = _E(names[kind], f"the {word}")
            if not optional:
                required.append(key)
        for g in _said_args(act):
            props[g["name"]] = {"type": "string", "description": g["description"]}
            required.append(g["name"])
        if fits:
            out.append({"name": act.voice.name, "description": act.voice.description,
                        "parameters": {"type": "object", "properties": props, "required": required}})
    return out


VOICE = {a.voice.name: a for a in actions.ACTIONS if a.voice}


class Screen:
    """One command's view of the cockpit: names for Needle, ids for the desk."""

    def __init__(self, data: dict, view: dict):
        self.view = view
        colors = data.get("colors") or {}
        col = lambda p: color_name((colors.get(p) or {}).get("bg", ""))
        self.orchs: dict[str, dict] = {}                       # title -> orchestration
        self.agents: dict[str, dict[str, str]] = {}            # orch id -> {agent name -> member address}
        self.agent_color: dict[tuple[str, str], str] = {}      # (orch id, agent name) -> color
        for o in data.get("orchestrations", []):
            title = o["title"] if o["title"] not in self.orchs else f"{o['title']} {o['id']}"
            self.orchs[title] = o
            names: dict[str, str] = {}
            projects = [m["project"] for m in o["members"]]
            for m in o["members"]:
                task = (m["address"].split("/")[1] if "/" in m["address"] else "").replace(o["id"] + ".", "")
                name = spoken(m["project"]) if projects.count(m["project"]) == 1 or not task or task == o["id"] \
                    else f"{spoken(m['project'])} {spoken(task)}"
                names[name] = m["address"]
                self.agent_color[(o["id"], name)] = col(m["project"])
            self.agents[o["id"]] = names
        self.sessions: dict[str, dict] = {}                    # name -> loose session
        named = sorted((s for s in data.get("sessions", []) if nameable(s)), key=lambda s: RANK.get(s.get("state"), 3))
        self.left_out = max(0, len(named) - MAX_SESSIONS)
        for s in named[:MAX_SESSIONS]:
            name = s["name"].strip()
            if name in self.sessions:
                name = f"{name} {s['session'][:4]}"
            self.sessions[name] = {**s, "color": col(s.get("project", ""))}
        self.every_session: dict[str, dict] = {}              # every loose session by its name, for stop
        for s in data.get("sessions", []):
            name = (s.get("name") or s["session"][:8]).strip()
            self.every_session[name if name not in self.every_session else f"{name} {s['session'][:4]}"] = s
        self.current = None
        if view.get("view") == "orch":
            self.current = next((o for o in data.get("orchestrations", []) if o["id"] == view.get("orch")), None)
        # One open question, as in training: with several long ones in its prompt Needle hears "scroll down" as
        # maximize. The newest in the open orchestration, else the newest anywhere.
        asks = sorted((a for o in data.get("orchestrations", []) for a in o.get("asks", [])
                       if a.get("to") == data.get("human") and a.get("choices")), key=lambda a: a["id"])
        here = [a for a in asks if self.current and a.get("orch") == self.current["id"]]
        self.asks = (here or asks)[-1:]
        self.title_of = {o["id"]: t for t, o in self.orchs.items()}

    # ----- what Needle sees ----------------------------------------------------------------------

    def focus_name(self) -> str | None:
        if not self.current:
            return None
        return next((n for n, a in self.agents[self.current["id"]].items() if a == self.view.get("focus")), None)

    def windows(self) -> list[tuple[str, str]]:
        """(name, color) of the windows a color can mean: the open orchestration's agents, else loose sessions."""
        if self.current:
            oid = self.current["id"]
            return [(n, self.agent_color[(oid, n)]) for n in self.agents[oid]]
        return [(n, s["color"]) for n, s in self.sessions.items()]

    def tools(self, learned: bool = False) -> list[dict]:
        """Needle's five trained tools (plus answer); `learned` adds the functions the reasoner has and Needle does not
        yet (done, stop). Needle gets them when a learning round passes the gate with them (voice/training/README.md)."""
        titles = list(self.orchs)
        places = titles + list(self.sessions) + [WALL, NEEDS]
        names = list(dict.fromkeys(n for names in self.agents.values() for n in names))
        colors = sorted({c for _, c in self.windows()})
        go = {"place": _E(places, "where to go")}
        if names:
            go["agent"] = _E(names, "the agent whose window to show, if one is said")
        if colors:
            go["color"] = _E(colors, "the color of the window to show, if a color is said")
        out = [
            {"name": "go_to", "description": "Go to a place on the cockpit: an orchestration, a session, the wall (home, "
             "everything), or the next thing that needs me; or show an agent's window by its name or color",
             "parameters": {"type": "object", "properties": go, "required": []}},
            {"name": "window", "description": "Do something to the focused window: maximize it (full screen), restore it "
             "(shrink it back), clear its prompt, or submit its prompt",
             "parameters": {"type": "object", "properties": {"action": _E(WINDOW, "what to do")}, "required": ["action"]}},
            {"name": "scroll", "description": "Scroll up or down, or to the top or bottom",
             "parameters": {"type": "object", "properties": {
                 "direction": {"type": "string", "enum": ["up", "down", "top", "bottom"]},
                 "amount": {"type": "string", "enum": ["lines", "pages"], "default": "pages"},
                 "count": {"type": "integer", "minimum": 1, "maximum": 50, "default": 1, "description": "how many lines or pages"}},
                 "required": ["direction"]}},
            {"name": "control", "description": "Turn the mic off, turn lid mode off, let the Mac sleep, or wake an "
             "orchestration's stopped agents",
             "parameters": {"type": "object", "properties": {
                 "action": _E(list(CONTROL) + ["wake"], "what to do"),
                 **({"orchestration": _E(titles, "the orchestration to wake")} if titles else {})}, "required": ["action"]}},
        ]
        if learned:
            out += learned_tools(titles, list(self.every_session), names)
        if self.asks:
            choices = list(dict.fromkeys(c for a in self.asks for c in a["choices"]))
            out.append({"name": "answer", "description": "Answer the open question: " + "; ".join(self._ask_text(a) for a in self.asks),
                        "parameters": {"type": "object", "properties": {"answer": _E(choices, "the answer")}, "required": ["answer"]}})
        return out

    def facts(self) -> str:
        f = {"view": f"orchestration {self.title_of[self.current['id']]}" if self.current else "the wall"}
        if self.focus_name():
            f["focused window"] = self.focus_name()
        for title, o in self.orchs.items():
            state = "on screen" if self.current is o else "not on screen"
            f[f"orchestration {title}"] = state + "; agents: " + ", ".join(
                f"{n} ({self.agent_color[(o['id'], n)]})" for n in self.agents[o["id"]])
        if self.sessions:
            f["sessions"] = ", ".join(f"{n} ({s['color']})" for n, s in self.sessions.items())
        if self.asks:
            f["open question"] = "; ".join(self._ask_text(a) for a in self.asks)
        return "; ".join(f"{k}: {v}" for k, v in f.items())

    def _ask_text(self, a: dict) -> str:
        who = a["from"]
        for oid, names in self.agents.items():
            who = next((n for n, addr in names.items() if addr == a["from"]), who)
        return f"{who} asks {brief(a['question'])}"

    # ----- what the desk runs --------------------------------------------------------------------

    def commands(self, calls: list[dict]) -> tuple[list[list], list[str]]:
        """Needle's calls as [command, args] for run(), and a note for each call that names nothing on screen."""
        out, notes = [], []
        for c in calls:
            n, a = c.get("name"), c.get("arguments") or {}
            got = getattr(self, "_" + str(n), None)
            run = got(a) if got else self._action(VOICE[n], a) if n in VOICE else None
            if run:
                out.extend(run)
            else:
                notes.append(f"{n} {a}: nothing on screen by that name")
        return out, notes

    def _go_to(self, a: dict) -> list[list] | None:
        place, agent, color = a.get("place"), a.get("agent"), a.get("color")
        if not agent and color:
            hits = [n for n, c in self.windows() if c == color]
            if len(hits) != 1:
                return None
            if not self.current:
                return [["session.open", {"session": self.sessions[hits[0]]["session"]}]]
            agent = hits[0]
        if agent:
            o = self.orchs.get(place) or (self.current if self.current and agent in self.agents[self.current["id"]] else None)
            if o is None:
                having = [x for x in self.orchs.values() if agent in self.agents[x["id"]]]
                o = having[0] if len(having) == 1 else None
            if o is None or agent not in self.agents[o["id"]]:
                return None
            return [["window.focus", {"orch": o["id"], "member": self.agents[o["id"]][agent]}]]
        if place in self.orchs:
            return [["orch.open", {"orch": self.orchs[place]["id"]}]]
        if place in self.sessions:
            return [["session.open", {"session": self.sessions[place]["session"]}]]
        if place == WALL:
            return [["dashboard.show", {}]]
        if place == NEEDS:
            return [["needs.next", {}]]
        return None

    def _window(self, a: dict) -> list[list] | None:
        cmd = WINDOW.get(a.get("action"))
        return [[cmd, {}]] if cmd else None

    def _scroll(self, a: dict) -> list[list] | None:
        if a.get("direction") not in ("up", "down", "top", "bottom"):
            return None
        args = {"direction": a["direction"], "amount": a.get("amount") if a.get("amount") in ("lines", "pages") else "pages"}
        if isinstance(a.get("count"), int) and 1 <= a["count"] <= 50:
            args["count"] = a["count"]
        return [["view.scroll", args]]

    def _wrong(self, a: dict) -> list[list] | None:
        meant = a.get("meant")
        return [["voice.wrong", {"meant": meant} if isinstance(meant, str) and meant.strip() else {}]]

    def _action(self, act: actions.Action, a: dict) -> list[list] | None:
        """A registry action's voice call: each name said back to the id the action takes. None when a name is
        not on screen or a required one is missing."""
        said_orch = a.get("orchestration")
        orch = self.orchs.get(said_orch) if said_orch is not None else None
        if said_orch is not None and orch is None:
            return None
        out: dict = {}
        for g in _voice_args(act):
            kind = g["choices"]
            if kind == "member" and a.get("agent") is not None:
                o = orch or self._orch_of(a["agent"])
                if o is None:
                    return None
                out[g["name"]] = self.agents[o["id"]][a["agent"]]
                orch = o                                   # an agent says which orchestration it is in
            elif kind == "session" and a.get("sessions") is not None:
                said = a["sessions"]
                if not isinstance(said, list) or not said or any(n not in self.every_session for n in said):
                    return None
                out[g["name"]] = list(dict.fromkeys(self.every_session[n]["session"] for n in said))
        for g in _said_args(act):
            said = a.get(g["name"])
            if not isinstance(said, str) or not said.strip():
                return None
            out[g["name"]] = said.strip()
        for g in _voice_args(act):
            if g["choices"] == "orch" and orch is not None:
                out[g["name"]] = orch["id"]
            if g["name"] not in out and not g.get("optional"):
                return None
        return [[act.name, out]]

    def _orch_of(self, agent: str) -> dict | None:
        """The orchestration an agent name means: the open one if it has it, else the only one that does."""
        if self.current and agent in self.agents[self.current["id"]]:
            return self.current
        having = [o for o in self.orchs.values() if agent in self.agents[o["id"]]]
        return having[0] if len(having) == 1 else None

    def _control(self, a: dict) -> list[list] | None:
        act = a.get("action")
        if act == "wake":
            o = self.orchs.get(a.get("orchestration")) or self.current
            return [["orch.wake", {"orch": o["id"]}]] if o else None
        if act in CONTROL:
            name, args = CONTROL[act]
            return [[name, dict(args)]]
        return None

    def _answer(self, a: dict) -> list[list] | None:
        asks = [x for x in self.asks if a.get("answer") in x["choices"]]
        if not asks:
            return None
        here = [x for x in asks if self.current and x.get("orch") == self.current["id"]]
        ask = (here or asks)[-1]
        return [["ask.answer", {"ask": ask["id"], "text": a["answer"]}]]
