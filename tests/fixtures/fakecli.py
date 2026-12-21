"""A stand-in agent CLI for the harness tests, unlike Claude Code on purpose: its own command names,
list format and a command that types into a live session. Its sessions live in $FAKECLI_STATE."""
import json
import os
import sys
import uuid

path = os.environ["FAKECLI_STATE"]
try:
    with open(path) as f:
        chats = json.load(f)
except FileNotFoundError:
    chats = {}
cmd, args = sys.argv[1], sys.argv[2:]
by_short = {c["short"]: c for c in chats.values()}

if cmd == "ls":
    print(json.dumps(list(chats.values())))
elif cmd == "new":                       # new <title> <env json> <prompt>
    chat = uuid.uuid4().hex
    chats[chat] = {"chat": chat, "short": chat[:6], "dir": os.getcwd(), "title": args[0], "mode": "background",
                   "activity": "idle", "env": json.loads(args[1]), "heard": [args[2]]}
    print(f"started {chat[:6]}")
elif cmd == "continue":                  # continue <chat> [prompt]
    chats[args[0]]["heard"] += args[1:]
    chats[args[0]]["activity"] = "busy"
elif cmd == "say":                       # say <short> <prompt>: types into a live session
    by_short[args[0]]["heard"].append(args[1])
elif cmd == "kill":
    del chats[by_short[args[0]]["chat"]]
else:
    sys.exit(f"fakecli: unknown command {cmd}")
with open(path, "w") as f:
    json.dump(chats, f)
