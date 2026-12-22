"""Voice settings in ~/.hq/voice.json (owner-only): phrases, timings, model, threshold, provider keys."""
from __future__ import annotations

import json
from pathlib import Path

from .. import core

DEFAULTS = {
    "provider": "webspeech",
    "trigger": ["hey cockpit", "hey cock pit", "hi cockpit"],   # Deepgram streams it reliably; no prompt starts with it
    "submit": "submit now",
    "followups": {"again": "again", "a little more": "more"},
    # Commands said the same way every time, run as said and never sent to a model: "that was wrong[, I meant …]"
    # marks the last voice command wrong; "message all orchestrators <words>" sends the words to every lead.
    "phrases": {"that was wrong": "wrong", "that's wrong": "wrong", "message all orchestrators": "message_all",
                "message all the orchestrators": "message_all"},
    "command_pause": 3.0,        # a cockpit command ends after this long with no new words
    "message_pause": 4.0,        # "message all orchestrators …" ends after this long: a message has pauses in it
    "trigger_lapse": 10.0,       # the trigger lapses back to dictation if no word follows within this
    "submit_wait": 0.7,          # "submit now" counts only when nothing follows it for this long
    "followup_window": 5.0,      # "again" / "a little more" repeat a scroll only this soon after it
    "hold_split": 1.0,           # a segment ending in the trigger's first word holds it back this long
    "threshold": 0.7,            # moving around (undone by "back to the wall") runs at or above this; below asks
    "threshold_effects": 0.9,    # commands with effects (answer, wake, submit, lid, sleep) need this
    "model": "",                 # path to the .cact; empty means ~/.hq/voice/models/cockpit-v3-18L.cact
    "deepgram": {"key": "", "model": "nova-3"},
    "cactus": {"key": ""},       # the Cactus platform key a learning round trains with (hq learn)
    "sounds": False,             # a soft tick when a command runs, a low tone when nothing matched
    "fallback": "claude",        # who answers when Needle is unsure (hq/voice/reasoner.py); "off" asks instead
    "model_tools": "five",       # "learned" once a learning round's model (trained on done/stop/wrong) is promoted
}
SECRET = {("deepgram", "key"), ("cactus", "key")}


def path() -> Path:
    return core.home() / "voice.json"


def model_path(s: dict) -> Path:
    return Path(s["model"]).expanduser() if s.get("model") else core.home() / "voice" / "models" / "cockpit-v3-18L.cact"


def load() -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    try:
        saved = json.loads(path().read_text())
    except (OSError, ValueError):
        return s
    for k, v in saved.items():
        if isinstance(v, dict) and isinstance(s.get(k), dict) and k not in ("followups", "phrases"):
            s[k].update(v)
        else:
            s[k] = v
    return s


def save(s: dict) -> None:
    p = path()
    p.write_text(json.dumps(s, indent=1))
    p.chmod(0o600)


def public(s: dict) -> dict:
    """What the page may see: keys show as set or not, never their value."""
    out = json.loads(json.dumps(s))
    for group, key in SECRET:
        out[group][key] = bool(out[group].get(key))
    return out


TIMINGS = {"command_pause": (1.0, 10.0), "message_pause": (2.0, 15.0), "trigger_lapse": (3.0, 30.0), "submit_wait": (0.3, 3.0),
           "followup_window": (1.0, 15.0), "hold_split": (0.3, 3.0), "threshold": (0.0, 1.0),
           "threshold_effects": (0.0, 1.0)}
PROVIDERS = ("deepgram", "webspeech")
PHRASES = ("wrong", "message_all")
DEEPGRAM_MODELS = ("nova-3", "nova-2")


def _phrase(v) -> str:
    if not isinstance(v, str) or not " ".join(v.split()):
        raise ValueError("a phrase can't be empty")
    return " ".join(v.lower().split())


def update(s: dict, patch: dict) -> dict:
    """The settings with the page's changes, checked; raises ValueError naming the bad field.

    The Deepgram key is write-only: a non-empty string sets it, "" leaves it, null clears it."""
    out = json.loads(json.dumps(s))
    for k, v in patch.items():
        if k == "trigger":
            spellings = [_phrase(t) for t in (v if isinstance(v, list) else [])]
            if not spellings:
                raise ValueError("trigger: give at least one spelling")
            out[k] = list(dict.fromkeys(spellings))
        elif k == "submit":
            out[k] = _phrase(v)
        elif k == "followups":
            if not isinstance(v, dict) or set(v.values()) - {"again", "more"}:
                raise ValueError("followups: each phrase means again or more")
            out[k] = {_phrase(p): w for p, w in v.items()}
        elif k == "phrases":
            if not isinstance(v, dict) or set(v.values()) - set(PHRASES):
                raise ValueError(f"phrases: each phrase means one of {', '.join(PHRASES)}")
            out[k] = {_phrase(p): w for p, w in v.items()}
        elif k == "cactus" and isinstance(v, dict):
            if v.get("key") is None and "key" in v:
                out[k]["key"] = ""
            elif isinstance(v.get("key"), str) and v["key"].strip():
                out[k]["key"] = v["key"].strip()
        elif k in TIMINGS:
            lo, hi = TIMINGS[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"{k}: between {lo:g} and {hi:g}")
            out[k] = float(v)
        elif k == "provider":
            if v not in PROVIDERS:
                raise ValueError(f"provider: one of {', '.join(PROVIDERS)}")
            out[k] = v
        elif k == "learn":
            pass                     # an old setting: what happens after each command is always recorded now
        elif k == "sounds":
            out[k] = bool(v)
        elif k == "fallback":
            from .reasoner import REASONERS
            if v != "off" and v not in REASONERS:
                raise ValueError(f"fallback: off or one of {', '.join(REASONERS)}")
            out[k] = v
        elif k == "deepgram" and isinstance(v, dict):
            if "model" in v:
                if v["model"] not in DEEPGRAM_MODELS:
                    raise ValueError(f"deepgram model: one of {', '.join(DEEPGRAM_MODELS)}")
                out[k]["model"] = v["model"]
            if v.get("key") is None and "key" in v:
                out[k]["key"] = ""
            elif isinstance(v.get("key"), str) and v["key"].strip():
                out[k]["key"] = v["key"].strip()
        else:
            raise ValueError(f"{k}: not a voice setting")
    if out["submit"] in out["trigger"]:
        raise ValueError("the submit phrase can't also be the trigger")
    return out

