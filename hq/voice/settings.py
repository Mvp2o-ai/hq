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
    "command_pause": 3.0,        # a cockpit command ends after this long with no new words
    "trigger_lapse": 10.0,       # the trigger lapses back to dictation if no word follows within this
    "submit_wait": 0.7,          # "submit now" counts only when nothing follows it for this long
    "followup_window": 5.0,      # "again" / "a little more" repeat a scroll only this soon after it
    "hold_split": 1.0,           # a segment ending in the trigger's first word holds it back this long
    "threshold": 0.7,            # moving around (undone by "back to the wall") runs at or above this; below asks
    "threshold_effects": 0.9,    # commands with effects (answer, wake, submit, clear, lid, sleep) need this
    "model": "",                 # path to the .cact; empty means ~/.hq/voice/models/cockpit-v3-18L.cact
    "deepgram": {"key": "", "model": "nova-3"},
}
SECRET = {("deepgram", "key")}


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
        if isinstance(v, dict) and isinstance(s.get(k), dict) and k != "followups":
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
