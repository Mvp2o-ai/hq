"""The CLI Cockpit as an hq part: the `hq desk` command and the desk job (hq/parts.py).

Standard library only at import; the server and its packages (hq[desk]) load when `hq desk` runs.
"""
from __future__ import annotations

import json
import os
import time

from .. import config, core, service
from ..core import HQError

START_WAIT = 90             # seconds `hq desk` waits for the cockpit's job to come up
SLOW = 5                    # after this long it says why it may be waiting
INSTALL = "curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh"


def _running_pid() -> int | None:
    """The pid in ~/.hq/desk.json, if that process is alive (server.running() without aiohttp)."""
    try:
        pid = json.loads((core.home() / "desk.json").read_text())["pid"]
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _not_started_by_hand(info: dict | None) -> None:
    pid = _running_pid()
    if pid and pid != (info or {}).get("pid"):
        raise HQError(f"a cockpit started by hand is running (pid {pid}). Stop it (Ctrl+C in its terminal, "
                      f"or `kill {pid}`), then run this again.")


JOBS = [service.Job("desk", "the CLI Cockpit's server; kept alive, started by `hq desk`, never at login",
                    lambda options: ["desk", "--serve", "--port", str(options.get("port") or config.get("desk.port"))],
                    keep_alive=True, check=_not_started_by_hand)]


def _checks() -> list[dict]:
    from ..setup import extra_installed, result
    if not extra_installed("aiohttp", "pyte"):
        return [result("cockpit", "warn", "its packages are not installed", "install hq with the desk extra, hq[desk]")]
    job = next(r for r in service.status(["desk"]))
    pid = _running_pid()
    if not job["on"]:
        return [result("cockpit", "ok", "installed; not running (`hq desk` starts it)")]
    if pid and pid == job["pid"]:
        return [result("cockpit", "ok", f"running (pid {pid}); `hq desk --url` gives the link")]
    return [result("cockpit", "fail", f"its job is on but nothing answers (desk.json pid {pid}); see {job['log']}",
                   "hq service restart desk")]


CHECKS = [_checks]


def cmd_desk(args):
    try:
        from . import server
    except ImportError as exc:
        raise HQError(f"the cockpit needs its packages ({exc.name}), which hq's installer adds: `{INSTALL}`.") from exc
    if args.serve:
        server.serve(args.port or config.get("desk.port"))
        return
    current = server.running()
    if current:
        if args.url:
            print(server.login_link(current))
            return
        print(f"CLI Cockpit is already running: {server.address(current)}")
        if not args.no_open:
            server.open_in_browser(server.login_link(current))
        return
    if args.url:
        raise HQError("CLI Cockpit is not running. Start it with `hq desk`.")
    job = service.start("desk", port=args.port)
    began, told = time.monotonic(), False
    while not (current := server.running()):
        waited = time.monotonic() - began
        if waited > SLOW and not told:
            # The first start reads the repos folder; when that is in Documents or Desktop, macOS asks first.
            print("Starting the cockpit… If macOS asks whether Python may access a folder, click Allow.", flush=True)
            told = True
        if waited > START_WAIT:
            raise HQError(f"the cockpit did not come up in {START_WAIT}s; see {job['log']}. "
                          "`hq service stop desk` stops it trying again.")
        time.sleep(0.25)
    print(f"CLI Cockpit: {server.address(current)}\nIt runs in the background and restarts if it crashes. "
          "Stop it with `hq service stop desk`.")
    if not args.no_open:
        server.open_in_browser(server.login_link(current))


def commands(sub, cmd) -> None:
    sp = cmd(sub, "desk", cmd_desk, "CLI Cockpit: the local page that shows every orchestration and session. "
             "Starts its server as a background job (restarted if it crashes, never at login) and opens the "
             "page; `hq service stop desk` stops it")
    sp.add_argument("--port", type=int, help="default: desk.port in ~/.hq/config.toml, else 4700")
    sp.add_argument("--no-open", action="store_true", help="do not open the page")
    sp.add_argument("--url", action="store_true",
                    help="print a one-time link to the running cockpit (it signs one browser in, within a minute)")
    sp.add_argument("--serve", action="store_true", help="run the server in this terminal (what the job runs)")
