#!/usr/bin/env python3
"""msg.sh on hq: the agent-messages commands, forwarded to `hq msg`, so agents using the old skill
land on the one hq bus.

Installed at cutover over ~/.cursor/skills/agent-messages/scripts/msg.sh. Old messages are not
migrated. Topics become tasks: `send <project> … --topic T` is new work for project with task T.
"""
import os
import subprocess
import sys

HQ = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "bin", "hq")
if not os.path.exists(HQ):
    HQ = "hq"


def hq(*args: str) -> None:
    sys.exit(subprocess.call([HQ, *args]))


def take(args: list[str], flag: str, has_value: bool = True):
    if flag not in args:
        return None
    i = args.index(flag)
    value = args[i + 1] if has_value and i + 1 < len(args) else True
    del args[i:i + (2 if has_value else 1)]
    return value


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        hq("msg", "--help")
    sub, args = sys.argv[1], sys.argv[2:]
    take(args, "--topic") if sub != "send" else None
    if sub == "whoami":
        hq("whoami")
    if sub in ("inbox", "ls"):
        last = take(args, "--last")
        hq("msg", "inbox", *(["--all"] if take(args, "--all", False) else []), *(["--last", last] if last else []))
    if sub == "read":
        take(args, "--unread", False)
        hq("msg", "read", *args)
    if sub == "peek":
        hq("msg", "peek", *args)
    if sub == "send":
        topic = take(args, "--topic")
        reply_to = take(args, "--in-reply-to")
        extra = []
        if topic and args and "/" not in args[0] and not args[0].startswith("@") and args[0] != "all":
            extra += ["--task", topic]
        if reply_to:
            extra += ["--reply-to", reply_to]
        hq("msg", "send", *args, *extra)
    if sub in ("next", "watch"):
        timeout = take(args, "--timeout")
        hq("wait", "--max", f"{timeout}s" if timeout else "24h")
    if sub == "whois":
        out = subprocess.run([HQ, "msg", "inbox", "--all", "--json"], capture_output=True, text=True)
        import json
        print("\n".join(sorted({e["from"] for e in json.loads(out.stdout or "[]") if e.get("from")})))
        sys.exit(0)
    if sub in ("clean", "mark-seen"):
        print(f"hq keeps one durable log and per-address read state; `{sub}` has nothing to do.")
        sys.exit(0)
    print(f"unknown subcommand: {sub}", file=sys.stderr)
    sys.exit(1)


main()
