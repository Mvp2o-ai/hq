"""Voice as an hq part: the `hq voice` and `hq learn` commands (hq/parts.py). Voice itself runs inside the cockpit.

Standard library only at import; Cactus and the learning loop load when `hq learn` runs.

`hq voice setup` puts the shared cockpit model (a Needle fine-tune, published as a release asset, not in
git) where voice looks for it, and takes the person's own Deepgram key. voice/training/ says how to make
a model of your own.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import sys
import tempfile
import urllib.request
from pathlib import Path

from ..core import HQError

MODEL_URL = "https://github.com/Mvp2o-ai/hq/releases/download/voice-v3/cockpit-v3-18L.cact"
MODEL_SHA256 = "986b6ad1a0fc8e4b9cdaa4c1ac62694a1583ffe4142ca009ad8505a6cfe447e6"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch_model(target: Path, url: str = MODEL_URL, sha256: str = MODEL_SHA256) -> str:
    """Download the shared model to `target`, checked against its hash; nothing changes when it is already there."""
    if target.exists() and _sha256(target) == sha256:
        return f"model: {target} (already there)"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False, suffix=".part") as tmp:
        part = Path(tmp.name)
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                for block in iter(lambda: r.read(1 << 20), b""):
                    tmp.write(block)
        except OSError as exc:
            part.unlink(missing_ok=True)
            raise HQError(f"could not download the voice model from {url}: {exc}") from exc
    if _sha256(part) != sha256:
        part.unlink()
        raise HQError(f"the voice model from {url} did not match its hash; nothing was changed")
    part.replace(target)
    return f"model: downloaded to {target}"


def cmd_voice(args):
    from . import settings
    s = settings.load()
    notes = []
    if s.get("model"):
        notes.append(f"model: {s['model']} (your own, from voice.json; left as it is)")
    else:
        notes.append(fetch_model(settings.model_path(s)))
    key = args.deepgram_key
    if key is None and not args.yes and sys.stdin.isatty():
        have = "set; Enter keeps it" if s["deepgram"]["key"] else "Enter skips: the browser's own speech is used"
        key = getpass.getpass(f"Deepgram key ({have}): ").strip() or None
    if key:
        s = settings.update(s, {"deepgram": {"key": key}, "provider": "deepgram"})
        settings.save(s)
        notes.append("Deepgram key saved in ~/.hq/voice.json (only you can read it); voice listens through Deepgram")
    elif not s["deepgram"]["key"]:
        notes.append("no Deepgram key: voice uses the browser's speech recognition (add one with "
                     "`hq voice setup --deepgram-key ...` or the cockpit's Voice settings)")
    if args.cactus_key:
        settings.save(settings.update(settings.load(), {"cactus": {"key": args.cactus_key}}))
        notes.append("Cactus key saved in ~/.hq/voice.json (only you can read it); learning rounds train with it")
    if not _cactus():
        notes.append("Cactus is not installed, so voice cannot run commands yet: install hq with voice "
                     "(the installer's --voice)")
    print("\n".join(notes))


def _cactus() -> bool:
    from ..setup import extra_installed
    return extra_installed("cactus")


def cmd_learn(args):
    from . import learn

    def out(data, text):
        print(json.dumps(data, indent=1, ensure_ascii=False) if args.json else text)

    if args.action == "status":
        st = learn.status()
        w = st["week"]
        out(st, f"{st['labelled']} commands labelled; {st['misses_since']} misses since the last round"
            f"{' (a round is due)' if st['due'] else ''}.\nThis week: {w['commands']} commands, Needle alone on "
            f"{w['needle_alone']}, asked the reasoner on {w['asked_reasoner']}, marked wrong {w['wrong']}.\n"
            f"Model: {st['model']['model']} ({st['model']['tools']} tools); round: {st['round'].get('phase')}")
    elif args.action == "run":
        st = learn.run()
        print(json.dumps(st, indent=1))
    elif args.action == "start":
        learn.start()
        print("round started; `hq learn status` follows it.")
    elif args.action == "revert":
        prev = learn.revert()
        print(f"back to {prev['model']}")
    elif args.action == "versions":
        out(learn.versions(), "\n".join(
            f"{v['ts']}  " + (f"round {v['round']}: {v['model']}  ({v['gate'].get('why')})" if "round" in v
                              else f"reverted to {v['model']}") for v in learn.versions()) or "no rounds yet")


def _checks() -> list[dict]:
    from ..setup import extra_installed, result
    if not extra_installed("cactus"):
        return [result("voice", "ok", "not installed (hq[voice] adds it)")]
    from . import settings
    model = settings.model_path(settings.load())
    if model.exists():
        return [result("voice", "ok", f"model {model}")]
    return [result("voice", "warn", f"model {model} is missing", "hq voice setup")]


CHECKS = [_checks]


def commands(sub, cmd) -> None:
    sp = cmd(sub, "voice", cmd_voice, "set up voice for the cockpit: download the shared cockpit model and take "
             "your Deepgram key (optional; without one the browser's speech recognition listens)")
    sp.add_argument("action", choices=["setup"])
    sp.add_argument("--deepgram-key", help="your Deepgram API key (else it asks)")
    sp.add_argument("--cactus-key", help="your Cactus platform key, for learning rounds (`hq learn`)")
    sp.add_argument("--yes", action="store_true", help="ask nothing")
    sp = cmd(sub, "learn", cmd_learn, "Needle's learning loop: status, run a round (spends one Cactus platform run), "
             "versions, revert to the previous model", True)
    sp.add_argument("action", choices=["status", "run", "start", "versions", "revert"])
