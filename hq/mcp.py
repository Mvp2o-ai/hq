"""`hq mcp`: hq's commands as MCP tools, over stdio. Standard library only.

How agents use hq. hq never connects it by itself: it is connected per agent CLI (AGENT_README.md, step 7).

Each agent CLI starts its own copy per session (Claude Code passes it the session's environment,
CLAUDE_CODE_SESSION_ID included), so the caller's address is exactly what `hq whoami` gives in that
session's shell. The tools are generated from the CLI's own parser and run the same command code, so
the CLI and the MCP cannot drift apart: `msg send` is the tool `msg_send`, its flags are its arguments.

Protocol 2026-07-28 only (modelcontextprotocol.io/specification/2026-07-28): no initialize handshake;
`server/discover` says what hq offers, and every request carries its protocol version and the client's
capabilities in `_meta`. Over HTTP, an `initialize` gets an error naming the version hq speaks. Over stdio, a
client that opens with `initialize` (Cursor's CLI does) gets that handshake at its version when hq has it
(LEGACY_PROTOCOLS), else hq's newest of those, and the same tools and resources for the rest of the connection.

msg_send and msg_reply are an MCP App (extension io.modelcontextprotocol/ui, 2026-01-26): the tool
declares the view `ui://hq/message`, which renders the message from the result's structuredContent,
attached files included (read as resources `hq://attachments/<seq>/<name>`). The cockpit is a host for
the same view (hq/desk/static/apphost.js).

Over HTTP only (`hq mcp --http`, the person's own caller), ask and msg_send with await_reply are MCP Tasks
(extension io.modelcontextprotocol/tasks) for a client that declares them: hq/tasks.py.

Left out (EXCLUDED): commands that block for long, run or install processes, or spend. Agents keep
`hq wait` in their shell.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from . import __version__
from . import tasks as tasks_mod

PROTOCOL = "2026-07-28"
# Older versions a stdio client may open with `initialize` (Cursor's CLI does); HTTP speaks PROTOCOL only.
LEGACY_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
UI_EXTENSION = "io.modelcontextprotocol/ui"
UI_MIME = "text/html;profile=mcp-app"
VIEW_URI = "ui://hq/message"
VIEW_FILE = Path(__file__).parent / "apps" / "message.html"
VIEW_CSP = {"resourceDomains": ["blob:", "https://cdnjs.cloudflare.com", "https://cdn.jsdelivr.net",
                                "https://unpkg.com"]}
VIEW_TOOLS = {("msg", "send"), ("msg", "reply")}
AWAIT_REPLY = {"type": "boolean", "description": "wait for the first reply to this message: the call becomes an MCP "
               "task that completes with that reply; needs a call that declares io.modelcontextprotocol/tasks"}
ATTACHMENT = re.compile(r"^hq://attachments/(\d+)/([^/]+)$")
SERVER_INFO = {"name": "hq", "version": __version__}
INSTRUCTIONS = ("hq: messages between agents, orchestrations, questions to the person, status and progress. "
                "Same commands as the `hq` CLI; `hq wait` stays in the shell. To show the person something "
                "(an HTML page, a diagram, a PDF, an image, a video), attach the file to msg_send. "
                "If you end a turn with an open question for the person, file it with `ask` first; never just go quiet.")
EXCLUDED = {
    "wait": "blocks for up to an hour; run it in the background from the shell",
    "desk": "starts the cockpit's server",
    "service": "installs and starts background jobs",
    "listen": "runs the listeners (spends model turns)",
    "housekeep": "its job runs it hourly (spends a model turn)",
    "setup": "places files and registers hq in agent CLIs",
    "learn": "voice's training loop (a run spends a platform run)",
    "voice": "downloads the voice model and takes a key",
    "update": "reinstalls hq",
    "admin-grant": "asks for the machine's password",
    "awake-holder": "the keep-awake process itself",
    "mcp": "this server",
    "review-launch": "hq launches reviewers itself, at done",
}
_SKIP = (argparse._HelpAction, argparse._VersionAction, argparse._SubParsersAction)
# JSON-RPC and MCP error codes (2026-07-28)
INVALID_PARAMS, METHOD_NOT_FOUND, UNSUPPORTED_VERSION = -32602, -32601, -32022


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.data = code, data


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
        tool = {"name": tool_name(path), "description": f"hq {' '.join(path)}: {sub.description or ''}".strip(),
                "inputSchema": {"type": "object", "properties": props, "required": required}}
        if path in VIEW_TOOLS:
            tool["_meta"] = {"ui": {"resourceUri": VIEW_URI}}
        out.append(tool)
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


def call(parser: argparse.ArgumentParser, name: str, args: dict) -> tuple[str, bool, object]:
    """Run one tool as its hq command. Returns (output, is_error, what the command returned)."""
    from . import cli
    found = {tool_name(p): (p, sub) for p, sub in commands(parser).items() if p[0] not in EXCLUDED}
    if name not in found:
        raise RpcError(INVALID_PARAMS, f"no tool {name!r}")
    path, sub = found[name]
    try:
        argv = argv_for(path, sub, args or {})
    except ValueError as exc:
        return str(exc), True, None
    out, saved_stdin, code, value = io.StringIO(), sys.stdin, 0, None
    sys.stdin = io.StringIO("")            # the protocol owns stdin; a command never reads it
    try:
        with redirect_stdout(out), redirect_stderr(out):
            try:
                value = cli.run(argv, parser)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
            except Exception as exc:        # a bug in one command is that call's error, never the server's
                print(f"hq: {type(exc).__name__}: {exc}", file=sys.stderr)
                code = 1
    finally:
        sys.stdin = saved_stdin
    return out.getvalue().strip() or ("ok" if code == 0 else f"exited {code}"), code != 0, value


# ----- The message view ----------------------------------------------------------


def attachment_uri(seq: int, name: str) -> str:
    return f"hq://attachments/{seq}/{name}"


def message_view(rec: dict) -> dict:
    """A message as the view gets it (the tool result's structuredContent)."""
    view = {k: rec[k] for k in ("seq", "ts", "from", "to", "title", "body", "in_reply_to", "orch") if k in rec}
    view["attachments"] = [{**a, "uri": attachment_uri(rec["seq"], a["name"])} for a in rec.get("attachments") or []]
    return view


def message_call(rec: dict, text: str | None = None) -> dict:
    """The tools/call result of sending this message: what the agent got, and what the view renders."""
    from . import bus
    files = rec.get("attachments") or []
    content = [{"type": "text", "text": text or f"sent {rec['seq']} → {rec['to']}: {rec.get('title', '')}"}]
    for a in files:
        if bus.attachment_path(rec["seq"], a["name"]):
            content.append({"type": "resource_link", "uri": attachment_uri(rec["seq"], a["name"]), "name": a["name"],
                            "mimeType": a["mime"], "size": a["size"]})
    return {"content": content, "structuredContent": message_view(rec), "isError": False}


def message_input(rec: dict) -> dict:
    """The tool arguments a message stands for (the view's tool-input)."""
    args = {"to": rec["to"], "title": rec.get("title", ""), "body": rec.get("body", "")}
    if rec.get("attachments"):
        args["attach"] = [a["name"] for a in rec["attachments"]]
    return args


def view_resource() -> dict:
    return {"uri": VIEW_URI, "name": "hq_message", "title": "hq message",
            "description": "One hq message: its text and the files sent with it (page, diagram, PDF, image, video)",
            "mimeType": UI_MIME}


def read_resource(uri: str) -> dict:
    """resources/read's contents for one URI; RpcError when there is no such resource."""
    from . import bus
    if uri == VIEW_URI:
        return {"uri": VIEW_URI, "mimeType": UI_MIME, "text": VIEW_FILE.read_text(encoding="utf-8"),
                "_meta": {"ui": {"csp": VIEW_CSP, "prefersBorder": False}}}
    match = ATTACHMENT.match(uri)
    path = bus.attachment_path(int(match.group(1)), match.group(2)) if match else None
    if path is None:
        raise RpcError(INVALID_PARAMS, "Resource not found", {"uri": uri})
    import mimetypes
    return {"uri": uri, "mimeType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "blob": base64.b64encode(path.read_bytes()).decode("ascii")}


# ----- Protocol ----------------------------------------------------------------------


def _check(params: dict) -> None:
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict) or "io.modelcontextprotocol/protocolVersion" not in meta \
            or "io.modelcontextprotocol/clientCapabilities" not in meta:
        raise RpcError(INVALID_PARAMS, "every request carries _meta io.modelcontextprotocol/protocolVersion and "
                                       "io.modelcontextprotocol/clientCapabilities")
    version = meta["io.modelcontextprotocol/protocolVersion"]
    if version != PROTOCOL:
        raise RpcError(UNSUPPORTED_VERSION, "Unsupported protocol version", {"supported": [PROTOCOL], "requested": version})


def _no_cursor(params: dict) -> None:
    if params.get("cursor") is not None:
        raise RpcError(INVALID_PARAMS, "Invalid cursor")       # hq's lists are one page; it never hands out a cursor


def _tools_call(parser: argparse.ArgumentParser, params: dict, tasks: bool) -> dict:
    name, args = params.get("name", ""), params.get("arguments")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments is an object")
    args, wait = dict(args), False
    if tasks and name == "msg_send" and "await_reply" in args:
        wait = args.pop("await_reply")
        if not isinstance(wait, bool):
            raise RpcError(INVALID_PARAMS, "await_reply is a boolean")
        if wait and not tasks_mod.declared(params):
            raise RpcError(*tasks_mod.missing_capability())      # before anything is sent
        if wait and args.get("to") == "all":
            return {"content": [{"type": "text", "text": "await_reply waits for one reply; a message to all is "
                                                         "for awareness and gets none."}], "isError": True}
    text, error, value = call(parser, name, args)
    if tasks and not error and isinstance(value, dict) and tasks_mod.declared(params) and (wait or name == "ask"):
        return tasks_mod.start(value)
    if not error and name in {tool_name(p) for p in VIEW_TOOLS} and isinstance(value, dict):
        return message_call(value, text)
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _tasks_method(method: str, params: dict) -> dict:
    from .core import HQError
    if not tasks_mod.declared(params):
        raise RpcError(*tasks_mod.missing_capability())
    try:
        if method == "tasks/get":
            return tasks_mod.get(params.get("taskId"))
        if method == "tasks/cancel":
            tasks_mod.cancel(params.get("taskId"))
        else:
            tasks_mod.get(params.get("taskId"))   # tasks/update: hq never asks for input, so nothing is outstanding
        return {}
    except HQError as exc:
        raise RpcError(INVALID_PARAMS, str(exc)) from exc


def result_for(parser: argparse.ArgumentParser, method: str, params: dict, tasks: bool = False) -> dict:
    if method == "initialize":
        raise RpcError(UNSUPPORTED_VERSION, f"hq speaks MCP {PROTOCOL} only: use server/discover",
                       {"supported": [PROTOCOL], "requested": params.get("protocolVersion")})
    _check(params)
    fresh = {"ttlMs": 0, "cacheScope": "public"}      # cheap to fetch again, and right after an upgrade
    if method == "server/discover":
        extensions = {UI_EXTENSION: {}, **({tasks_mod.EXTENSION: {}} if tasks else {})}
        return {"supportedVersions": [PROTOCOL], "instructions": INSTRUCTIONS, **fresh,
                "capabilities": {"tools": {}, "resources": {}, "extensions": extensions}}
    if method == "tools/list":
        _no_cursor(params)
        listed = tools(parser)
        if tasks:          # listed whatever the list request declares: a client may add Tasks per call
            for tool in listed:
                if tool["name"] == "msg_send":
                    tool["inputSchema"]["properties"]["await_reply"] = AWAIT_REPLY
        return {"tools": listed, **fresh}
    if method == "tools/call":
        return _tools_call(parser, params, tasks)
    if tasks and method in ("tasks/get", "tasks/cancel", "tasks/update"):
        return _tasks_method(method, params)
    if method == "resources/list":
        _no_cursor(params)
        return {"resources": [view_resource()], **fresh}
    if method == "resources/templates/list":
        _no_cursor(params)
        return {"resourceTemplates": [{"uriTemplate": "hq://attachments/{seq}/{name}", "name": "attachment",
                                       "description": "A file sent with message <seq>, as it was when sent; "
                                                      "hq keeps the files of its latest messages"}], **fresh}
    if method == "resources/read":
        uri = params.get("uri")
        contents = read_resource(uri if isinstance(uri, str) else "")
        # A message's files never change once sent; the view's HTML changes only with hq itself.
        hints = fresh if uri == VIEW_URI else {"ttlMs": 86_400_000, "cacheScope": "private"}
        return {"contents": [contents], **hints}
    raise RpcError(METHOD_NOT_FOUND, f"no method {method}")


def legacy_result(parser: argparse.ArgumentParser, method: str, params: dict, session: dict) -> dict:
    """A stdio connection that opened with `initialize` (an agent CLI on an older protocol, as Cursor's is):
    the same tools and resources, without 2026-07-28's per-request _meta or caching hints."""
    if method == "initialize":
        if session.get("legacy"):
            raise RpcError(-32600, "already initialized")
        # Negotiation: the version asked for when hq has it, else the newest it has; the client decides.
        version = params.get("protocolVersion")
        version = version if version in LEGACY_PROTOCOLS else LEGACY_PROTOCOLS[-1]
        session["legacy"] = version
        return {"protocolVersion": version, "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    result = result_for(parser, method, {**params, "_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL,
                                                             "io.modelcontextprotocol/clientCapabilities": {}}})
    return {k: v for k, v in result.items() if k not in ("ttlMs", "cacheScope")}


def handle(parser: argparse.ArgumentParser, message, tasks: bool = False,
           session: dict | None = None) -> dict | None:
    """`session`: the state of one stdio connection (None over HTTP, where every request stands alone). A
    connection that opened with an older `initialize` never gets Tasks: only HTTP passes `tasks`."""
    if not isinstance(message, dict) or not isinstance(message.get("method", ""), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method, mid = message.get("method"), message.get("id")
    if method is None:
        return None              # a response: hq sends no requests, so there is nothing it answers
    if mid is None:
        return None              # a notification (cancelled, initialized): each call finishes before the next is read
    legacy = session is not None and (session.get("legacy") or method == "initialize")
    params = message.get("params") or {}
    try:
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params is an object")
        if legacy:
            return {"jsonrpc": "2.0", "id": mid, "result": legacy_result(parser, method, params, session)}
        result = result_for(parser, method, params, tasks)
    except RpcError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if exc.data is not None:
            error["data"] = exc.data
        return {"jsonrpc": "2.0", "id": mid, "error": error}
    result = {"resultType": "complete", **result,
              "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve() -> None:
    from . import cli
    parser = cli.build_parser()
    # The protocol gets its own copy of stdout; fd 1 then points at stderr, so nothing a command or its
    # child processes print can land in the protocol stream.
    stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    session: dict = {}
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            reply = handle(parser, json.loads(line), session=session)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
