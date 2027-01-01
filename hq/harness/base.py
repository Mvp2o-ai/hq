"""What every harness adapter shares: the Session it reports, the Adapter protocol, argument templates, and the
profile-driven parts any session host composes (a CLI command by template, the transcript, headless turns,
connectors, plugins).

Argument templates: "{x}" inside an argument is replaced by a value; an argument that is only "{x?}" is dropped
when x is empty; one that is only "{x...}" splices in a list.
"""
from __future__ import annotations

import os
import re
import subprocess
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from ..core import HQError
from . import transcripts

# Harness words mapped to the cockpit's states (design/cockpit.html: working, blocked, idle, ...).
# Claude's background "done" means its turn finished, not that the agent stood down.
STATE_WORDS = {"busy": "working", "working": "working", "running": "working",
               "blocked": "blocked", "waiting": "blocked", "idle": "idle", "done": "idle"}
_TOKEN = re.compile(r"^\{(\w+)(\?|\.\.\.)\}$")
_VALUE = re.compile(r"\{(\w+)\}")


@dataclass
class Session:
    harness: str
    session: str           # the conversation id: what resume takes
    handle: str            # what attach / stop take (Claude's short id or pid)
    cwd: str
    name: str
    kind: str              # background or interactive
    raw_state: str
    started: float | None = None
    process: str | None = None  # what its process does now (busy, idle, waiting); "" when none runs; None when the harness does not say

    @property
    def state(self) -> str:
        return STATE_WORDS.get(self.raw_state, self.raw_state or "idle")

    def to_json(self) -> dict:
        return {**asdict(self), "state": self.state}


class Adapter(Protocol):
    name: str
    can: set[str]

    def sessions(self) -> list[Session]: ...
    def launch(self, cwd: str, name: str, env: dict[str, str], prompt: str,
               worktree: str | None = None, permission_mode: str | None = None,
               model: str | None = None) -> Session: ...
    def resume(self, session: str, prompt: str | None, cwd: str | None) -> str | None: ...
    def stop(self, session: Session) -> None: ...
    def remove(self, session: Session) -> None: ...
    def ring(self, session: Session, prompt: str) -> str | None: ...
    def delivers(self, session: Session) -> bool: ...
    def restarts(self, session: Session) -> bool: ...
    def restart(self, session: Session, prompt: str) -> None: ...
    def transcript(self, session: str) -> Path | None: ...
    def run_turn(self, prompt: str, cwd: str, model: str | None, tools: list[str], env: dict[str, str]) -> str: ...
    def command(self, verb: str, **values) -> list[str]: ...
    def attach(self, session: Session) -> list[str]: ...


def fill(template: list[str], values: dict) -> list[str]:
    out: list[str] = []
    for arg in template:
        whole = _TOKEN.match(arg)
        if whole:
            value = values.get(whole.group(1))
            if whole.group(2) == "...":
                out += [str(v) for v in value or []]
            elif value:
                out.append(str(value))
            continue

        def one(m: re.Match) -> str:
            if m.group(1) not in values:
                raise HQError(f"the harness template {arg!r} needs {m.group(1)!r}.")
            return str(values[m.group(1)])
        out.append(_VALUE.sub(one, arg))
    return out


def first(row: dict, keys: list[str] | str | None):
    for key in [keys] if isinstance(keys, str) else keys or []:
        if row.get(key) not in (None, ""):
            return row[key]
    return None


def connector_key(name: str) -> str:
    """A server's name as tool names carry it: "plugin:slack:slack" and "mcp__plugin_slack_slack__x"
    both give plugin_slack_slack."""
    if name.startswith("mcp__"):
        name = name[5:].split("__")[0]
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


class Base:
    """The parts of an adapter that come straight from its profile, whatever hosts its sessions: commands by
    template, the transcript and what is read from it, headless turns, connectors and plugins."""

    def __init__(self, profile: dict):
        self.p = profile
        self.name = profile["name"]
        self.can = set(profile.get("can", []))
        binary = profile.get("binary", self.name)
        self.binary = [binary] if isinstance(binary, str) else list(binary)
        self.reader = transcripts.reader(profile.get("transcript_format"))

    @property
    def title(self) -> str:
        """What people call it ("Claude Code")."""
        return self.p.get("title") or self.name

    def model_options(self, model: str | None) -> list[str]:
        """A replacement profile must actually forward an explicit choice, including on resume."""
        if not model:
            return []
        option = self.p.get("options", {}).get("model", [])
        commands = self.p.get("commands", {})
        if "{model}" not in option or any("{options...}" not in commands.get(k, []) for k in ("launch", "resume")):
            raise HQError(f"{self.name} cannot pin a model on launch and resume.")
        return fill(option, {"model": model})

    def command(self, verb: str, **values) -> list[str]:
        template = self.p.get("commands", {}).get(verb)
        # a capability covers its commands: "mcp" allows mcp_add, mcp_remove and mcp_get
        if template is None or (verb not in self.can and verb.split("_", 1)[0] not in self.can):
            raise HQError(f"{self.name} cannot {verb}.")
        return [*self.binary, *fill(template, values)]

    def attach(self, session: Session) -> list[str]:
        """What a cockpit window runs to show a background session live (`commands.attach`)."""
        return self.command("attach", handle=session.handle, session=session.session)

    def run(self, verb: str, cwd: str | None = None, timeout: float = 30, env: dict | None = None,
            **values) -> str:
        """Run one of the profile's commands; HQError when it fails."""
        return self._run(verb, cwd, timeout, env, **values)

    def _run(self, verb: str, cwd: str | None = None, timeout: float = 30, env: dict | None = None,
             **values) -> str:
        return self._run_argv(verb, self.command(verb, **values), cwd, timeout, env)

    def _run_argv(self, verb: str, argv: list[str], cwd: str | None, timeout: float, env: dict | None = None) -> str:
        try:
            # No stdin: hq never types to a CLI, and some fail when handed a terminal as input.
            out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                                 env={**os.environ, **env} if env else None, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HQError(f"{self.name} {verb} failed: {exc}") from exc
        if out.returncode != 0:
            raise HQError(f"{self.name} {verb} exited {out.returncode}: {(out.stderr or out.stdout).strip()[:400]}")
        return out.stdout

    # ----- Transcript -----------------------------------------------------------

    def transcript(self, session: str) -> Path | None:
        """The file the CLI keeps the conversation in, when its profile says where."""
        import glob
        pattern = self.p.get("transcript")
        if not pattern or not session or "/" in session or "\x00" in session:
            return None
        found = glob.glob(os.path.expanduser(pattern.replace("{session}", glob.escape(session))))
        return Path(found[0]) if found else None

    def first_prompt(self, session: str) -> str:
        """What the person (or hq's kickoff) first asked the session: what it is about. "" when unknown."""
        path = self.transcript(session)
        return self.reader.first_prompt(path) if path is not None and self.reader else ""

    def last_reply(self, session: str) -> tuple[str, str] | None:
        """The session's last words to the person, as (an id for that reply, its text); None when unknown."""
        path = self.transcript(session)
        return self.reader.last_reply(path) if path is not None and self.reader else None

    def context_tokens(self, session: str) -> int | None:
        """The tokens in a session's context at its latest turn; None when the harness does not say."""
        path = self.transcript(session)
        if path is None or not self.reader:
            return None
        return self.reader.context_tokens(path, self.p.get("context", {}))

    # ----- Turns and tools --------------------------------------------------------

    def run_turn(self, prompt: str, cwd: str, model: str | None, tools: list[str], env: dict[str, str]) -> str:
        """One headless turn, nothing saved as a session to resume: only the named tools (a listener), or none
        at all (housekeeping reads its prompt and answers). With no tools named the profile must say how to
        turn them off (`options.no_tools`): a CLI's default set is never handed over. model None: the
        profile's [headless] model."""
        option = self.p.get("options", {}).get("tools" if tools else "no_tools")
        if option is None and not tools:
            raise HQError(f"{self.name} cannot run a turn without tools: its profile has no options.no_tools.")
        model = model or self.p.get("headless", {}).get("model")
        if not model:
            raise HQError(f"no model for {self.name}'s headless turn: set [headless] model in its profile.")
        return self._run("headless", cwd=cwd, timeout=600, env=env, prompt=prompt, model=model, tools=tools,
                         options=fill(option or [], {"tools": tools}))

    def connectors(self) -> set[str]:
        """The connected MCP servers its turns can use, as tool-prefix names (`server_name`)."""
        pattern = re.compile(self.p.get("connectors", {}).get("connected", r"$^"), re.M)
        return {connector_key(m.group("name")) for m in pattern.finditer(self._run("connectors", timeout=60))}

    def plugins(self) -> set[str]:
        """The names of its enabled plugins ("hq" for the row "hq@hq")."""
        spec = self.p.get("plugins", {})
        rows = json.loads(self._run("plugins", timeout=60) or "[]")
        if spec.get("rows") and isinstance(rows, dict):
            rows = rows.get(spec["rows"]) or []
        return {str(r.get(spec.get("id", "id")) or "").split("@")[0] for r in rows
                if r.get(spec.get("enabled", "enabled"), True)}
