"""Cockpits for training: small made-up screens, seen through the same `Screen` the live cockpit uses.

A cockpit here is a plain dict, so the generator can build and reshuffle it:

    orchestrations: [{title, agents: [{project, role?}]}]   role names an agent when one project has two
    colors:         {project: color name}                    every agent of a project shares its window color
    sessions:       [{name, color}]                          loose sessions outside any orchestration
    asks:           [{orch, agent, question, choices}]       orch and agent are indexes
    orch, focus:    index of the orchestration on screen and of its focused agent; orch None is the wall

`screen()` turns it into desk data for `hq.voice.cockpit.Screen`, so the tools and facts in the training data are
exactly what the model gets at run time: change them in hq/voice/cockpit.py and the data follows.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hq.voice.cockpit import Screen  # noqa: E402

# A Terminal background for each spoken color; color_name() reads each back as its name.
HEX = {"red": "#7a1f1f", "orange": "#7a4a14", "yellow": "#6e6514", "green": "#1f6e2c", "teal": "#14666b",
       "blue": "#1f3f7a", "purple": "#561f7a", "pink": "#7a1f55", "grey": "#3a3a3a"}
COLORS = list(HEX)


def screen(st: dict) -> Screen:
    data = {"human": "you", "colors": {p: {"bg": HEX[c]} for p, c in st["colors"].items()},
            "orchestrations": [], "sessions": []}
    for i, o in enumerate(st["orchestrations"]):
        oid = f"o{i}"
        members = [{"project": a["project"], "address": f"{a['project']}/{oid}" + (f".{a['role']}" if a.get("role") else "")}
                   for a in o["agents"]]
        asks = [{"id": f"ask{k}", "orch": oid, "from": members[a["agent"]]["address"], "to": "you",
                 "question": a["question"], "choices": a["choices"]}
                for k, a in enumerate(st["asks"]) if a["orch"] == i and a["agent"] < len(members)]
        data["orchestrations"].append({"id": oid, "title": o["title"], "members": members, "asks": asks})
    for k, s in enumerate(st["sessions"]):
        data["colors"][f"session {k}"] = {"bg": HEX[s["color"]]}
        data["sessions"].append({"session": f"s{k}", "name": s["name"], "project": f"session {k}", "state": "idle"})
    view = {"view": "wall"}
    if st.get("orch") is not None:
        o = data["orchestrations"][st["orch"]]
        focus = st.get("focus")
        view = {"view": "orch", "orch": o["id"],
                "focus": o["members"][focus]["address"] if focus is not None and focus < len(o["members"]) else None}
    return Screen(data, view)


def row(st: dict, query: str, answers: list[dict]) -> dict:
    """One training example in the local shape the platform takes as is."""
    scr = screen(st)
    return {"system": scr.facts(), "query": query, "tools": scr.tools(), "answers": answers}


def valid(answers: list[dict], tools: list[dict]) -> bool:
    """Every call names a tool and uses only its properties, its enum values and counts in range."""
    by = {t["name"]: t for t in tools}
    for c in answers:
        t = by.get(c.get("name"))
        if not t or not isinstance(c.get("arguments"), dict):
            return False
        props = t["parameters"]["properties"]
        for k, v in c["arguments"].items():
            if k not in props or ("enum" in props[k] and v not in props[k]["enum"]):
                return False
            if k == "count" and not (isinstance(v, int) and 1 <= v <= 50):
                return False
        if any(k not in c["arguments"] for k in t["parameters"].get("required", [])):
            return False
    return True


def category(answers: list[dict]) -> str:
    if not answers:
        return "do nothing"
    if len(answers) > 1:
        return "two actions"
    n, a = answers[0]["name"], answers[0].get("arguments") or {}
    if n == "go_to":
        return "go to " + ("color" if "color" in a else "agent" if "agent" in a else "place")
    if n == "control":
        return "wake" if a.get("action") == "wake" else "control"
    return {"answer": "answer question"}.get(n, n)


def norm(calls: list[dict]) -> list:
    """Calls compared as the platform scores them, with scroll's defaults filled in."""
    out = []
    for c in calls or []:
        a = dict(c.get("arguments") or {})
        if c.get("name") == "scroll":
            a.setdefault("amount", "pages")
            a.setdefault("count", 1)
        out.append((c.get("name"), json.dumps(a, sort_keys=True)))
    return out


# ----- The fresh cockpit: a held-out test whose names appear in no training data --------------------------------

FRESH = {
    "orchestrations": [
        {"title": "New export queue", "agents": [{"project": "Harbor"}, {"project": "Marlin api"}]},
        {"title": "Queue dashboard", "agents": [{"project": "Kestrel"}, {"project": "Marlin site"}]},
        {"title": "Export retry limits", "agents": [{"project": "Kestrel"}, {"project": "Harbor"}]},
        {"title": "Fix attachment limits", "agents": [{"project": "Marlin api"}]},
        {"title": "Attachment progress bar", "agents": [{"project": "Marlin site"}, {"project": "Kestrel"}]},
        {"title": "Weekly digest email", "agents": [{"project": "Harbor"}]},
    ],
    "colors": {"Harbor": "orange", "Marlin api": "blue", "Kestrel": "green", "Marlin site": "blue"},
    "sessions": [{"name": "nightly build flake", "color": "grey"}, {"name": "font loading", "color": "pink"}],
    "asks": [], "orch": 2, "focus": 0,
}
_G = lambda **a: {"name": "go_to", "arguments": a}                                  # noqa: E731
_W = lambda a: {"name": "window", "arguments": {"action": a}}                       # noqa: E731
_WAKE = lambda o: {"name": "control", "arguments": {"action": "wake", "orchestration": o}}  # noqa: E731
FRESH_CASES = [
    ("open export queue", [_G(place="New export queue")]),
    ("go to the queue dashboard", [_G(place="Queue dashboard")]),
    ("the retry one", [_G(place="Export retry limits")]),
    ("pull up attachment limits", [_G(place="Fix attachment limits")]),
    ("show me the progress bar", [_G(place="Attachment progress bar")]),
    ("wake up the export queue orchestration", [_WAKE("New export queue")]),
    ("wake the attachment limits one", [_WAKE("Fix attachment limits")]),
    ("maximize the new export queue", [_G(place="New export queue"), _W("maximize")]),
    ("go to attachment limits and scroll down two pages",
     [_G(place="Fix attachment limits"), {"name": "scroll", "arguments": {"direction": "down", "count": 2}}]),
    ("open the marlin api agent in export queue", [_G(place="New export queue", agent="Marlin api")]),
    ("show kestrel in the queue dashboard", [_G(place="Queue dashboard", agent="Kestrel")]),
    ("the digest one", [_G(place="Weekly digest email")]),
    ("go to export retries", [_G(place="Export retry limits")]),
    ("uh the dashboard for the queue", [_G(place="Queue dashboard")]),
    ("attachment bar please", [_G(place="Attachment progress bar")]),
    ("delete the export queue orchestration", []),
    ("rename attachment limits", []),
    ("open the invoice export one", []),
    ("go to the nightly build session", [_G(place="nightly build flake")]),
    ("fix attachment limits then restore the window", [_G(place="Fix attachment limits"), _W("restore")]),
]
FRESH_NAMES = {"harbor", "marlin", "kestrel"} | {o["title"].lower() for o in FRESH["orchestrations"]} | \
              {s["name"] for s in FRESH["sessions"]}


def fresh_rows() -> list[dict]:
    return [row(FRESH, said, want) for said, want in FRESH_CASES]
