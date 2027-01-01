"""New HQ sessions only. Never reinterpret an existing session's stored model on resume."""
import tomllib
from pathlib import Path

from . import core, harness
from .core import HQError

# Separate from user-replaceable CLI profiles. Overrides cannot widen lead eligibility.
with Path(__file__).with_suffix(".toml").open("rb") as policy:
    POLICY = tomllib.load(policy)
LEADS = {name: p["lead"] for name, p in POLICY.items() if "lead" in p}
WORKERS = {name: tuple(p["workers"]) for name, p in POLICY.items()}
ALL = tuple(model for options in WORKERS.values() for model in options)
LEAD_CHOICES = ", ".join(f"{provider} ({model})" for provider, model in LEADS.items())


def choices(provider, lead):
    if lead:
        return (LEADS[provider],) if provider in LEADS else ()
    return WORKERS.get(provider, ())


def stored(provider, session):
    if session:
        return next((e["model"] for e in reversed(core.events()) if e.get("kind") == "orch.member"
                     and e.get("session") == session and e.get("harness") == provider and e.get("model")), None)


def check_lead(provider, model=None):
    if provider in WORKERS and (provider not in LEADS or model and model != LEADS[provider]):
        raise HQError(f"This choice is worker-only. Choose a lead from {LEAD_CHOICES}.")


def select(provider, model, lead):
    """Resolve before writing seats, briefs or worktrees. Never change providers implicitly."""
    if lead:
        check_lead(provider, model)
    options = choices(provider, lead)
    if model is not None and model not in options:
        raise HQError(f"Unsupported model for {provider}. Choose from {', '.join(options) or 'no explicit models'}.")
    if lead and not options:
        raise HQError(f"Choose a lead from {LEAD_CHOICES}.")
    adapter = harness.adapter(provider)
    if provider not in harness.enabled() or "launch" not in adapter.can:
        raise HQError(f"{provider} is not enabled for launch.")
    selected = model or (options[0] if options else None)
    if selected and isinstance(adapter, (harness.Managed, harness.OneTurn)):
        adapter.model_options(selected)
    return selected
