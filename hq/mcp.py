"""`hq mcp`: hq's commands as MCP tools, over stdio. Standard library only.

How agents use hq. hq never connects it by itself: it is connected per agent CLI (AGENT_README.md, step 7).

Each agent CLI starts its own copy per session (Claude Code passes it the session's environment,
CLAUDE_CODE_SESSION_ID included), so the caller's address is exactly what `hq whoami` gives in that
session's shell. The tools are generated from the CLI's own parser and run the same command code, so
the CLI and the MCP cannot drift apart: `msg send` is the tool `msg_send`, its flags are its arguments.

Left out (EXCLUDED): commands that block for long, run or install processes, or spend. Agents keep
`hq wait` in their shell.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout

from . import __version__

PROTOCOL = "2025-06-18"
EXCLUDED = {
    "wait": "blocks for up to an hour; run it in the background from the shell",
    "desk": "starts the cockpit's server",
    "service": "installs and starts background jobs",
    "listen": "runs the listeners (spends model turns)",
    "setup": "places files and registers hq in agent CLIs",
    "learn": "voice's training loop (a run spends a platform run)",
    "voice": "downloads the voice model and takes a key",
    "update": "reinstalls hq",
    "admin-grant": "asks for the machine's password",
    "awake-holder": "the keep-awake process itself",
    "mcp": "this server",
}
_SKIP = (argparse._HelpAction, argparse._VersionAction, argparse._SubParsersAction)


def commands(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], argparse.ArgumentParser]:
    """Every runnable command: its path of subcommand names -> its parser."""
    out = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                out.update(commands(sub, (*path, name)))
    if path and parser.get_default("fn"):
        out[path] = parser
    return out


def tool_name(path: tuple[str, ...]) -> str:
    return "_".join(path).replace("-", "_")


def _schema(action: argparse.Action) -> dict:
    many = isinstance(action, argparse._AppendAction) or action.nargs in ("*", "+")
    if isinstance(action, argparse._StoreTrueAction):
        item = {"type": "boolean"}
    elif action.type is int:
        item = {"type": "integer"}
    else:
        item = {"type": "string"}
    if action.choices:
        item["enum"] = list(action.choices)
    schema = {"type": "array", "items": item} if many else item
    if action.help and action.help != argparse.SUPPRESS:
        schema["description"] = action.help
    return schema


def _args(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    return [a for a in parser._actions if not isinstance(a, _SKIP)]


def tools(parser: argparse.ArgumentParser) -> list[dict]:
    out = []
    for path, sub in commands(parser).items():
        if path[0] in EXCLUDED:
            continue
        props, required = {}, []
        for a in _args(sub):
            props[a.dest] = _schema(a)
            if not a.option_strings and a.nargs not in ("?", "*") or a.required:
                required.append(a.dest)
        out.append({"name": tool_name(path), "description": f"hq {' '.join(path)}: {sub.description or ''}".strip(),
                    "inputSchema": {"type": "object", "properties": props, "required": required}})
    return out


def argv_for(path: tuple[str, ...], parser: argparse.ArgumentParser, args: dict) -> list[str]:
    """The command line that a tool call stands for: options first, then `--`, then the positionals."""
    known = {a.dest: a for a in _args(parser)}
    unknown = sorted(set(args) - set(known))
    if unknown:
        raise ValueError(f"unknown argument(s): {', '.join(unknown)}")
    options, positionals = [], []
    for dest, a in known.items():
        if dest not in args or args[dest] is None:
            continue
        value = args[dest]
        if not a.option_strings:
            positionals += [str(v) for v in value] if isinstance(value, list) else [str(value)]
            continue
        flag = max(a.option_strings, key=len)
        if isinstance(a, argparse._StoreTrueAction):
            options += [flag] if value else []
        elif isinstance(value, list):
            for v in value:
                options += [flag, str(v)]
        else:
            options += [flag, str(value)]
    return [*path, *options, *(["--", *positionals] if positionals else [])]


def call(parser: argparse.ArgumentParser, name: str, args: dict) -> tuple[str, bool]:
    """Run one tool as its hq command. Returns (output, is_error)."""
    from . import cli
    found = {tool_name(p): (p, sub) for p, sub in commands(parser).items() if p[0] not in EXCLUDED}
    if name not in found:
        return f"no tool {name!r}", True
    path, sub = found[name]
    try:
        argv = argv_for(path, sub, args or {})
    except ValueError as exc:
        return str(exc), True
    out, saved_stdin, code = io.StringIO(), sys.stdin, 0
    sys.stdin = io.StringIO("")            # the protocol owns stdin; a command never reads it
    try:
        with redirect_stdout(out), redirect_stderr(out):
            try:
                cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        sys.stdin = saved_stdin
    return out.getvalue().strip() or ("ok" if code == 0 else f"exited {code}"), code != 0


def handle(parser: argparse.ArgumentParser, message: dict) -> dict | None:
    method, mid = message.get("method"), message.get("id")
    if mid is None:
        return None                          # a notification (initialized, cancelled): nothing to answer
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "hq", "version": __version__},
                  "instructions": "hq: messages between agents, orchestrations, questions to the person, status "
                                  "and progress. Same commands as the `hq` CLI; `hq wait` stays in the shell."}
    elif method == "tools/list":
        result = {"tools": tools(parser)}
    elif method == "tools/call":
        params = message.get("params") or {}
        text, error = call(parser, params.get("name", ""), params.get("arguments") or {})
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve() -> None:
    from . import cli
    parser = cli.build_parser()
    # The protocol gets its own copy of stdout; fd 1 then points at stderr, so nothing a command or its
    # child processes print can land in the protocol stream.
    stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        reply = handle(parser, message)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
