"""`hq setup` and `hq doctor`: put hq in place for the agent CLIs on this machine, and check hq's health.

setup, safe to run again:
1. ~/.hq and, if there is none, a starter config.toml: the person's handle and name, and the agent
   CLIs found on PATH (from the harness profiles) as harnesses.enabled.
2. hq's skills (hq/skills) into each enabled CLI's skills folder (its profile's `skills_dir`): copied,
   or linked with --link (a checkout you work on). A skill folder hq did not place is left alone
   unless --force.
3. `hq mcp` registered in each enabled CLI that can take an MCP server (`mcp` in its profile), so
   its agents get hq's commands as tools as well as the CLI.
4. Every file and registration it placed written down in ~/.hq/installed.json; `hq setup --remove`
   stops hq's jobs and removes all of it, leaving ~/.hq and the package.
Jobs are not started: the cockpit starts with `hq desk`, intake with `hq service start listen`.

doctor checks hq's own health only. Each check is ok, warn or fail; a failure says the command that
fixes it. Parts add their own checks (`CHECKS` in a part module; hq/parts.py).
"""
from __future__ import annotations

import filecmp
import getpass
import importlib.util
import os
import shutil
import sys
from pathlib import Path

from . import __version__, config, core, harness, parts, service
from .core import HQError

SKILLS = Path(__file__).parent / "skills"


def result(check: str, status: str, detail: str, fix: str = "") -> dict:
    return {"check": check, "status": status, "detail": detail, "fix": fix}


# ----- setup ----------------------------------------------------------------------------------------


def found_harnesses() -> list[str]:
    """Harnesses whose CLI is on PATH."""
    out = []
    for name, profile in harness.profiles().items():
        binary = profile.get("binary", name)
        if shutil.which(binary if isinstance(binary, str) else binary[0]):
            out.append(name)
    return out


def starter_config(handle: str, name: str, enabled: list[str]) -> str:
    listed = ", ".join(f'"{h}"' for h in enabled)
    return f"""# hq settings. Every key is optional; see hq/config.py for all of them and their defaults.

[human]
handle = "{handle}"{' ' * max(1, 16 - len(handle))}# your address on the bus
name = "{name}"{' ' * max(1, 18 - len(name))}# what prompts and the cockpit call you

[harnesses]
enabled = [{listed}]{' ' * max(1, 12 - len(listed))}# agent CLIs whose sessions hq lists

# [projects]
# root = "~/Documents/dev"   # where your repos live

# [intake]
# sources = ["linear"]       # listeners that bring in new work (`hq service start listen` turns it on)
# receiver = "<a repo>"      # the repo whose agent sets up each new item
"""


def skill_targets() -> list[tuple[str, Path, Path]]:
    """(harness, shipped skill folder, where it goes) for each enabled harness with a skills folder."""
    out = []
    for name in harness.enabled():
        folder = harness.profiles().get(name, {}).get("skills_dir")
        if folder:
            for skill in sorted(p for p in SKILLS.iterdir() if (p / "SKILL.md").is_file()):
                out.append((name, skill, Path(folder).expanduser() / skill.name))
    return out


def same_tree(a: Path, b: Path) -> bool:
    if not b.is_dir():
        return False
    cmp = filecmp.dircmp(a, b, ignore=["__pycache__", ".DS_Store"])
    return (not cmp.left_only and not cmp.right_only and not cmp.diff_files and not cmp.funny_files
            and all(same_tree(a / d, b / d) for d in cmp.common_dirs))


def place_skills(link: bool, force: bool) -> list[str]:
    notes, placed = [], core.installed()
    for name, skill, target in skill_targets():
        ours = str(target) in placed
        if link:
            current = target.is_symlink() and target.resolve() == skill.resolve()
        else:
            current = not target.is_symlink() and same_tree(skill, target)
        if current:
            notes.append(f"{target}: up to date" if ours else f"{target}: already this skill (not placed by hq)")
            continue
        if (target.exists() or target.is_symlink()) and not ours and not force:
            notes.append(f"{target}: exists and was not placed by hq; left alone (--force replaces it)")
            continue
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if link:
            target.symlink_to(skill.resolve(), target_is_directory=True)
        else:
            shutil.copytree(skill, target, ignore=shutil.ignore_patterns("__pycache__"))
        core.record_installed(target, f"hq setup ({name})")
        notes.append(f"{target}: {'linked' if link else 'copied'} ({name})")
    return notes


MCP_NAME = "hq"


def mcp_server() -> list[str]:
    """How an agent CLI starts `hq mcp`: the hq on PATH, else this Python with the package."""
    found = shutil.which("hq")
    return [found, "mcp"] if found else [sys.executable, "-m", "hq", "mcp"]


def mcp_harnesses() -> list:
    out = []
    for name in harness.enabled():
        try:
            a = harness.adapter(name)
        except HQError:
            continue                          # the harness check reports a missing one
        if "mcp" in getattr(a, "can", ()):
            out.append(a)
    return out


def mcp_registered(adapter) -> bool:
    try:
        adapter.run("mcp_get", name=MCP_NAME)
        return True
    except HQError:
        return False


def register_mcp(force: bool) -> list[str]:
    notes, placed = [], core.installed()
    for a in mcp_harnesses():
        key, ours = f"mcp:{a.name}:{MCP_NAME}", f"mcp:{a.name}:{MCP_NAME}" in placed
        if mcp_registered(a):
            if ours or not force:
                notes.append(f"{a.name}: MCP server {MCP_NAME!r} " + ("up to date" if ours else
                             "already registered, not by hq; left as it is (--force replaces it)"))
                continue
            a.run("mcp_remove", name=MCP_NAME)
        a.run("mcp_add", name=MCP_NAME, server=mcp_server())
        core.record_installed(key, "hq setup")
        notes.append(f"{a.name}: registered MCP server {MCP_NAME!r} ({' '.join(mcp_server())})")
    return notes


def setup(yes: bool = False, link: bool = False, force: bool = False) -> list[str]:
    notes = []
    path = core.home() / config.FILE
    if not path.exists():
        found = found_harnesses()
        handle = os.environ.get("HQ_HUMAN") or getpass.getuser().lower()
        name = handle.capitalize()
        if not yes:
            handle = input(f"Your handle on the bus [{handle}]: ").strip() or handle
            name = input(f"What agents call you [{handle.capitalize()}]: ").strip() or handle.capitalize()
        if not found:
            notes.append(f"no agent CLI found on PATH (hq knows: {', '.join(harness.profiles())})")
        path.write_text(starter_config(handle, name, found or [harness.default()]))
        notes.append(f"wrote {path}")
    else:
        notes.append(f"{path} is there; left as it is")
    notes += place_skills(link, force)
    notes += register_mcp(force)
    notes.append("the cockpit starts with `hq desk`; intake with `hq service start listen`")
    return notes


def remove() -> list[str]:
    notes = []
    for job in service.jobs():
        if any(r["on"] for r in service.status([job])):
            service.stop(job)
            notes.append(f"stopped the {job} job")
    for path, by in core.installed().items():
        if path.startswith("mcp:"):
            _, name, server = path.split(":", 2)
            try:
                harness.adapter(name).run("mcp_remove", name=server)
            except HQError as exc:
                notes.append(f"could not unregister {server!r} from {name}: {exc}")
                continue
            core.record_installed(path, None)
            notes.append(f"unregistered MCP server {server!r} from {name}")
            continue
        p = Path(path)
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        core.record_installed(path, None)
        notes.append(f"removed {path} ({by})")
    notes.append(f"kept {core.home()} and the package (`uv tool uninstall hq` removes it)")
    return notes


# ----- doctor ---------------------------------------------------------------------------------------


def core_checks() -> list[dict]:
    out = [result("version", "ok", f"hq {__version__} at {Path(__file__).parent}")]
    home = core.home()
    out.append(result("home", "ok" if os.access(home, os.W_OK) else "fail", str(home),
                      "" if os.access(home, os.W_OK) else f"make {home} writable"))
    try:
        config.load()
        out.append(result("config", "ok", str(home / config.FILE)))
    except HQError as exc:
        out.append(result("config", "fail", str(exc), f"fix {home / config.FILE}"))
        return out
    for name in harness.enabled():
        try:
            n = len(harness.adapter(name).sessions())
            out.append(result(f"harness {name}", "ok", f"answers; {n} live sessions"))
        except HQError as exc:
            out.append(result(f"harness {name}", "fail", str(exc),
                              f"install {name}'s CLI, or take it out of harnesses.enabled"))
    for name, skill, target in skill_targets():
        if not target.exists():
            out.append(result(f"skill {skill.name} ({name})", "fail", f"missing at {target}", "hq setup"))
        elif same_tree(skill, target):
            out.append(result(f"skill {skill.name} ({name})", "ok", str(target)))
        else:
            out.append(result(f"skill {skill.name} ({name})", "warn", f"{target} differs from hq {__version__}'s",
                              "hq setup" + ("" if str(target) in core.installed() else " --force")))
    for a in mcp_harnesses():
        if mcp_registered(a):
            out.append(result(f"mcp ({a.name})", "ok", f"`hq mcp` is registered as {MCP_NAME!r}"))
        else:
            out.append(result(f"mcp ({a.name})", "fail", f"{a.name} has no MCP server {MCP_NAME!r}", "hq setup"))
    for r in service.status():
        if not r["on"]:
            out.append(result(f"job {r['job']}", "ok", "off"))
        elif not r["every"] and not r["running"]:
            out.append(result(f"job {r['job']}", "fail", f"on but not running; see {r['log']}",
                              f"hq service restart {r['job']}"))
        elif r["last_exit"] not in (None, "0", "(never exited)") and r["every"]:
            out.append(result(f"job {r['job']}", "warn", f"last run exited {r['last_exit']}; see {r['log']}"))
        else:
            out.append(result(f"job {r['job']}", "ok", f"running (pid {r['pid']})" if r["running"] else "on"))
    return out


def doctor() -> list[dict]:
    out = core_checks()
    for m in parts.modules():
        for check in getattr(m, "CHECKS", []):
            try:
                out += check()
            except Exception as exc:              # one broken check must not hide the others
                out.append(result(f"{m.__name__} check", "fail", repr(exc)))
    return out


def extra_installed(*modules: str) -> bool:
    return all(importlib.util.find_spec(m) for m in modules)
