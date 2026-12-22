"""A stand-in agent CLI whose `resume <session> <text>` puts text in a running session's queue, as
`claude --resume` does: it refuses a pipe, writes the queue's line to the session's transcript, then stays
attached until hung up. QUEUECLI_DIR holds the transcripts; it writes its pid to QUEUECLI_DIR/pid.
QUEUECLI_DROP: it never takes the text."""
import json
import os
import sys
import time

folder = os.environ["QUEUECLI_DIR"]
_, verb, session, text = sys.argv
if not sys.stdin.isatty():
    print("Error: input must be a terminal")
    sys.exit(1)
with open(os.path.join(folder, "pid"), "w") as f:
    f.write(str(os.getpid()))
print("attaching...", flush=True)
if not os.environ.get("QUEUECLI_DROP"):
    with open(os.path.join(folder, f"{session}.jsonl"), "a") as f:
        f.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}) + "\n")
time.sleep(60)
