"""New HQ sessions only. Never reinterpret an existing session's stored model on resume."""
import re
import tomllib
from pathlib import Path

from . import core, harness
from .core import HQError

# Shipped defaults and suggestions are separate from user-replaceable CLI profiles.
with Path(__file__).with_suffix(".toml").open("rb") as settings:
    MODELS = tomllib.load(settings)
LEAD_DEFAULTS = {name: p["lead"] for name, p in MODELS.items() if "lead" in p}
SUGGESTIONS = {name: tuple(p["suggestions"]) for name, p in MODELS.items()}
DEFAULTS_HELP = ", ".join(f"{provider} ({model})" for provider, model in LEAD_DEFAULTS.items())
MODEL_HELP = "Any model ID supported by the harness. Suggestions: " + "; ".join(
    f"{provider}: {', '.join(options)}" for provider, options in SUGGESTIONS.items()) + "."
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]*")   # an argv item, never shell text: opus[1m] is fine


def stored(provider, session):
    if session:
        return next((e["model"] for e in reversed(core.events()) if e.get("kind") == "orch.member"
                     and e.get("session") == session and e.get("harness") == provider and e.get("model")), None)


def select(provider, model, lead, *, inherited=None):
    """Resolve before writing seats, briefs or worktrees. Never change providers implicitly."""
    if model is not None and (not isinstance(model, str) or not MODEL_ID.fullmatch(model)):
        raise HQError("Invalid model ID. Use a model name without whitespace or shell metacharacters.")
    adapter = harness.adapter(provider)
    if provider not in harness.enabled() or "launch" not in adapter.can:
        raise HQError(f"{provider} is not enabled for launch.")
    selected = model or inherited
    if selected is None and lead:
        selected = LEAD_DEFAULTS.get(provider)
        if selected is None:
            raise HQError(f"{provider} has no default lead model. Specify a model with --model.")
    if selected and isinstance(adapter, (harness.Managed, harness.OneTurn)):
        adapter.model_options(selected)
    return selected
