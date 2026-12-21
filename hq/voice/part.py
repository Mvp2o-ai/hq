"""Voice as an hq part: the `hq learn` command (hq/parts.py). Voice itself runs inside the cockpit.

Standard library only at import; Cactus and the learning loop load when `hq learn` runs.
"""
from __future__ import annotations

import json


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
    return [result("voice", "warn", f"model {model} is missing", "set model in ~/.hq/voice.json, or train one (`hq learn`)")]


CHECKS = [_checks]


def commands(sub, cmd) -> None:
    sp = cmd(sub, "learn", cmd_learn, "Needle's learning loop: status, run a round (spends one Cactus platform run), "
             "versions, revert to the previous model", True)
    sp.add_argument("action", choices=["status", "run", "start", "versions", "revert"])
