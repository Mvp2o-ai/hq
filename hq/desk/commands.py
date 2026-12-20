"""The page's command list, for other ways in (GET /api/commands; later WebMCP and an HTTP relay).

COMMANDS lives in the page. The page sends its schema when it connects: each command's name, title, whether
voice may run it, and typed arguments. An argument that names a thing says which kind (`choices`), and this side
fills in the live choices from desk state, so a caller sees "orch: one of nbo-3f2a (New button) …" and not a
bare string.
"""
from __future__ import annotations

TYPES = {"string", "integer", "number", "boolean", "array"}


def _orchs(data: dict) -> list[dict]:
    live = [{"value": o["id"], "label": o["title"], "description": o.get("description") or ""}
            for o in data.get("orchestrations", [])]
    done = [{"value": o["id"], "label": o["title"], "description": "finished"} for o in data.get("finished", [])]
    return live + done


def _members(data: dict) -> list[dict]:
    return [{"value": m["address"], "label": f"{m['project']} ({m.get('role') or 'member'})", "orch": o["id"],
             "state": m.get("state")}
            for o in data.get("orchestrations", []) for m in o["members"]]


def _sessions(data: dict) -> list[dict]:
    return [{"value": s["session"], "label": s.get("name") or s["session"][:8], "project": s.get("project"),
             "state": s.get("state")} for s in data.get("sessions", [])]


def _closed(data: dict) -> list[dict]:
    return [{"value": c["session"], "label": c.get("name") or c["session"][:8], "cwd": c.get("cwd")}
            for c in data.get("closed", [])]


def _asks(data: dict) -> list[dict]:
    human = data.get("human")
    return [{"value": a["id"], "label": a["question"], "from": a["from"], "choices": a.get("choices") or [],
             "blocking": a.get("blocking", False)} for a in data.get("asks", []) if a.get("to") == human]


def _shells(data: dict) -> list[dict]:
    return [{"value": w["window"], "label": w.get("title") or w["window"], "cwd": w.get("cwd")}
            for w in data.get("shells", []) if w.get("alive", True)]


def _projects(data: dict) -> list[dict]:
    return [{"value": p["repo"], "label": p["repo"], "path": p.get("path")} for p in data.get("projects", [])]


KINDS = {"orch": _orchs, "member": _members, "session": _sessions, "closed": _closed, "ask": _asks,
         "shell": _shells, "project": _projects}


def clean(raw) -> list[dict]:
    """The page's schema, checked: what it sends is data, and a bad entry is dropped, not trusted."""
    out = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"]:
            continue
        args = []
        for a in c.get("args") or []:
            if not isinstance(a, dict) or not isinstance(a.get("name"), str) or a.get("type") not in TYPES:
                continue
            arg = {"name": a["name"], "type": a["type"], "description": str(a.get("description") or "")}
            if a.get("choices") in KINDS:
                arg["choices"] = a["choices"]
            if isinstance(a.get("enum"), list):
                arg["enum"] = [v for v in a["enum"] if isinstance(v, (str, int, float, bool))]
            if a.get("optional"):
                arg["optional"] = True
            args.append(arg)
        out.append({"name": c["name"], "title": str(c.get("title") or ""), "voice": c.get("voice") is not False,
                    "args": args})
    return out


def expand(commands: list[dict], data: dict, voice_only: bool = False) -> list[dict]:
    """Each thing-argument gets its live choices from this state."""
    cache: dict[str, list[dict]] = {}
    out = []
    for c in commands:
        if voice_only and not c["voice"]:
            continue
        args = []
        for a in c["args"]:
            if "choices" in a:
                kind = a["choices"]
                a = {**a, "choices": cache.setdefault(kind, KINDS[kind](data))}
            args.append(a)
        out.append({**c, "args": args})
    return out
