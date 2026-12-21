"""`hq setup` and `hq doctor`: put hq in place for the agent CLIs on this machine, and check hq's health.

setup, safe to run again:
1. ~/.hq and, if there is none, a starter config.toml: the agent CLIs found on PATH (from the harness
   profiles) as harnesses.enabled. It asks nothing: the person's handle is their login name and repos
   are found where agents work, each changeable in the config.
2. hq's skills (plugins/hq/skills, shipped in the package as hq/skills) in one place, ~/.hq/skills (a
   copy of this hq's, or with --link a link to a checkout you work on), and each agent CLI's skills
   folder linked to it: the harnesses' `skills_dir`, and the folders other installed CLIs read
   (SKILL_READERS). One source, so `hq update` reaches every CLI at once. A skill folder hq did not
   place is left alone unless --force.
3. `hq mcp` registered in each enabled CLI that can take an MCP server (`mcp` in its profile), so
   its agents get hq's commands as tools as well as the CLI.
   A CLI with the hq plugin (plugins/hq) gets its skills and MCP from the plugin: setup leaves both
   to it, and takes back its own copies there. --config-only (what the plugin's bootstrap runs) does
   step 1 alone.
4. Every file and registration it placed written down in ~/.hq/installed.json; `hq setup --remove`
   stops hq's jobs and removes all of it, leaving ~/.hq and the package.
Jobs are not started: the cockpit starts with `hq desk`, intake with `hq service start listen`.

doctor checks hq's own health only. Each check is ok, warn or fail; a failure says the command that
fixes it. Parts add their own checks (`CHECKS` in a part module; hq/parts.py).
"""
from __future__ import annotations

import filecmp
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__, config, core, harness, parts, service
from .core import HQError

SKILLS = Path(__file__).parent / "skills"


def result(check: str, status: str, detail: str, fix: str = "") -> dict:
    return {"check": check, "status": status, "detail": detail, "fix": fix}


# ----- setup ----------------------------------------------------------------------------------------


def on_path(name: str) -> bool:
    profile = harness.profiles().get(name, {})
    binary = profile.get("binary", name)
    return bool(shutil.which(binary if isinstance(binary, str) else binary[0]))


def found_harnesses() -> list[str]:
    """Harnesses whose CLI is on PATH."""
    return [name for name in harness.profiles() if on_path(name)]


def missing_harnesses() -> list[str]:
    """Enabled harnesses whose CLI is not installed: setup has nothing to put in place for them yet."""
    return [name for name in harness.enabled() if name in harness.profiles() and not on_path(name)]


def starter_config(enabled: list[str]) -> str:
    listed = ", ".join(f'"{h}"' for h in enabled)
    return f"""# hq settings. Every key is optional; see hq/config.py for all of them and their defaults.

[harnesses]
enabled = [{listed}]{' ' * max(1, 12 - len(listed))}# agent CLIs whose sessions hq lists

# [human]
# handle = "sam"             # how agents address you; default your login name
# name = "Sam"               # what prompts and the cockpit call you; default the handle, capitalized

# [projects]
# root = ["~/code"]          # folders that hold repos; hq also finds repos where agents have worked

# [intake]
# sources = ["linear"]       # listeners that bring in new work (`hq service start listen` turns it on)
# receiver = "<a repo>"      # the repo whose agent sets up each new item
"""


PLUGIN = "hq"                  # the plugin's name in plugins/hq; a CLI that has it gets skills and MCP from it


def plugin_harnesses() -> set[str]:
    """Enabled harnesses with the hq plugin turned on."""
    out = set()
    for name in harness.enabled():
        try:
            a = harness.adapter(name)
            if "plugins" in getattr(a, "can", ()) and PLUGIN in a.plugins():
                out.add(name)
        except (HQError, ValueError):
            continue
    return out


# Agent CLIs that read skills but that hq runs no sessions for (no harness profile): the commands that
# mean one is installed, its skills folder, and the folders it also reads (no second copy needed there).
SKILL_READERS = {
    "codex": {"binaries": ["codex"], "skills_dir": "~/.agents/skills", "also_reads": []},
    "cursor": {"binaries": ["cursor-agent", "cursor"], "skills_dir": "~/.cursor/skills",
               "also_reads": ["~/.claude/skills"]},
}


def skill_folders(skip: set[str] = frozenset()) -> list[tuple[str, Path]]:
    """(agent CLI, skills folder) for each CLI here that hq's skills should reach: the enabled harnesses,
    then every other installed CLI that reads skills, unless a folder it reads already has them."""
    out = []
    for name in harness.enabled():
        folder = harness.profiles().get(name, {}).get("skills_dir")
        if folder and name not in skip:
            out.append((name, Path(folder).expanduser()))
    for name, r in SKILL_READERS.items():
        if name in skip or name in harness.profiles() or not any(shutil.which(b) for b in r["binaries"]):
            continue
        if {Path(f).expanduser() for f in r["also_reads"]} & {f for _, f in out}:
            continue
        out.append((name, Path(r["skills_dir"]).expanduser()))
    return out


def skill_targets(skip: set[str] = frozenset()) -> list[tuple[str, Path, Path]]:
    """(agent CLI, shipped skill folder, where it goes) for each skills folder hq's skills should reach."""
    skills = sorted(p for p in SKILLS.iterdir() if (p / "SKILL.md").is_file())
    return [(name, skill, folder / skill.name) for name, folder in skill_folders(skip) for skill in skills]


def same_tree(a: Path, b: Path) -> bool:
    if not b.is_dir():
        return False
    cmp = filecmp.dircmp(a, b, ignore=["__pycache__", ".DS_Store"])
    return (not cmp.left_only and not cmp.right_only and not cmp.diff_files and not cmp.funny_files
            and all(same_tree(a / d, b / d) for d in cmp.common_dirs))


def central() -> Path:
    """~/.hq/skills: the one copy of hq's skills that every agent CLI's skills folder links to."""
    return core.home() / "skills"


def fill_central(link: bool) -> list[str]:
    """Put hq's skills in ~/.hq/skills: a copy of this hq's, or with --link a link to them (a checkout,
    so edits are live everywhere). A copy is replaced when it differs, which is how `hq update` reaches
    every agent CLI at once."""
    notes = []
    for skill in sorted(p for p in SKILLS.iterdir() if (p / "SKILL.md").is_file()):
        dest = central() / skill.name
        if link:
            current = dest.is_symlink() and dest.resolve() == skill.resolve()
        else:
            current = not dest.is_symlink() and same_tree(skill, dest)
        if current:
            continue
        _remove_path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if link:
            dest.symlink_to(skill.resolve(), target_is_directory=True)
        else:
            shutil.copytree(skill, dest, ignore=shutil.ignore_patterns("__pycache__"))
        core.record_installed(dest, "hq setup")
        notes.append(f"{dest}: linked to {skill.resolve()}" if link else f"{dest}: hq {__version__}'s skill")
    return notes


def clear_central() -> list[str]:
    """No agent CLI links to ~/.hq/skills (a plugin brings the skills everywhere): take it back."""
    notes = []
    for path in core.installed():
        if Path(path).parent == central():
            _remove_path(Path(path))
            core.record_installed(path, None)
            notes.append(f"{path}: removed; nothing links to it")
    return notes


def place_skills(link: bool, force: bool, skip: set[str] = frozenset()) -> list[str]:
    """Link each agent CLI's skill folders to ~/.hq/skills."""
    targets = skill_targets(skip)
    notes = fill_central(link) if targets else clear_central()
    placed = core.installed()
    for name, skill, target in targets:
        ours, source = str(target) in placed, central() / skill.name
        current = target.is_symlink() and target.resolve() == source.resolve()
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
        target.symlink_to(source, target_is_directory=True)
        core.record_installed(target, f"hq setup ({name})")
        notes.append(f"{target}: linked to {source} ({name})")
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


def register_mcp(force: bool, skip: set[str] = frozenset()) -> list[str]:
    notes, placed = [], core.installed()
    for a in mcp_harnesses():
        if a.name in skip:
            continue
        key, ours = f"mcp:{a.name}:{MCP_NAME}", f"mcp:{a.name}:{MCP_NAME}" in placed
        if mcp_registered(a):
            if ours or not force:
                notes.append(f"{a.name}: MCP server {MCP_NAME!r} " + ("up to date" if ours else
                             "already registered, not by hq; left as it is (--force replaces it)"))
                continue
            a.run("mcp_remove", name=MCP_NAME)
        try:
            a.run("mcp_add", name=MCP_NAME, server=mcp_server())
        except HQError as exc:      # one CLI failing leaves the rest of setup standing; doctor names it
            notes.append(f"{a.name}: could not register MCP server {MCP_NAME!r} ({str(exc)[:160]}); "
                         f"`hq setup --yes` tries again, `hq doctor` checks it")
            continue
        core.record_installed(key, "hq setup")
        notes.append(f"{a.name}: registered MCP server {MCP_NAME!r} ({' '.join(mcp_server())})")
    return notes


def take_back(names: set[str]) -> list[str]:
    """hq's own skill copies and MCP registration in CLIs the plugin now serves: one of each is enough."""
    notes = []
    for owner, _, target in skill_targets():
        if owner in names and str(target) in core.installed():
            _remove_path(target)
            core.record_installed(target, None)
            notes.append(f"{target}: removed hq's copy; the hq plugin has it")
    for name in sorted(names):
        key = f"mcp:{name}:{MCP_NAME}"
        if key in core.installed():
            try:
                harness.adapter(name).run("mcp_remove", name=MCP_NAME)
                core.record_installed(key, None)
                notes.append(f"{name}: unregistered hq's own MCP server {MCP_NAME!r}; the hq plugin has one")
            except HQError as exc:
                notes.append(f"{name}: could not unregister {MCP_NAME!r}: {exc}")
    return notes


def setup(yes: bool = False, link: bool = False, force: bool = False, config_only: bool = False) -> list[str]:
    notes = []
    path = core.home() / config.FILE
    if not path.exists():
        found = found_harnesses()
        if not found:
            notes.append(f"no agent CLI found on PATH (hq knows: {', '.join(harness.profiles())})")
        path.write_text(starter_config(found or [harness.default()]))
        notes.append(f"wrote {path}")
    else:
        notes.append(f"{path} is there; left as it is")
    if not config_only:
        absent, served = set(missing_harnesses()), plugin_harnesses()
        notes += [f"{n}: not installed, so nothing placed for it; run `hq setup` again once it is" for n in sorted(absent)]
        notes += [f"{n}: skills and MCP come from the hq plugin" for n in sorted(served)]
        notes += take_back(served)
        notes += place_skills(link, force, served | absent)
        notes += register_mcp(force, served | absent)
    notes.append("the cockpit starts with `hq desk`; intake with `hq service start listen`")
    return notes


def _remove_path(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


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
        _remove_path(Path(path))
        core.record_installed(path, None)
        notes.append(f"removed {path} ({by})")
    notes.append(f"kept {core.home()} and the package (`uv tool uninstall hq` removes it)")
    return notes


# ----- update ---------------------------------------------------------------------------------------

INSTALL = "https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh"


def checkout() -> str | None:
    """The folder of the checkout this hq runs from, when it is an editable install."""
    try:
        info = json.loads(importlib.metadata.distribution("hq").read_text("direct_url.json") or "{}")
    except importlib.metadata.PackageNotFoundError:
        return str(Path(__file__).parent.parent)          # run from source, not installed
    if info.get("dir_info", {}).get("editable"):
        return info.get("url", "").removeprefix("file://")
    return None


def update(ref: str | None = None) -> None:
    """Reinstall hq from the latest release (or `ref`) with the extras it has now, then setup again."""
    where = checkout()
    if where:
        raise HQError(f"this hq runs from a checkout ({where}): `git pull` there updates it.")
    flags = ["--yes"] + (["--voice"] if extra_installed("cactus") else []) + (["--ref", ref] if ref else [])
    run = subprocess.run(["sh", "-c", f'curl -LsSf "{INSTALL}" | sh -s -- "$@"', "install.sh", *flags])
    if run.returncode:
        raise HQError(f"the installer exited {run.returncode}")
    for line in update_plugins() + restart_desk():
        print(line)


# The hq plugin in each agent CLI that has one, brought up to the release: (CLI, command). Codex refreshes
# its marketplaces on start by itself.
PLUGIN_UPDATES = {
    "claude": ["claude", "plugin", "update", "hq@hq"],
    "cursor": ["cursor-agent", "plugin", "marketplace", "update", "https://github.com/Mvp2o-ai/hq"],
}


def update_plugins() -> list[str]:
    notes = []
    for name, argv in PLUGIN_UPDATES.items():
        if not shutil.which(argv[0]) or (name == "claude" and name not in plugin_harnesses()):
            continue
        try:
            ok = subprocess.run(argv, capture_output=True, text=True, timeout=90,
                                stdin=subprocess.DEVNULL).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        notes.append(f"{name}: hq plugin updated; new sessions get it" if ok else
                     f"{name}: could not update the hq plugin; run `{' '.join(argv)}`")
    return notes


def restart_desk() -> list[str]:
    """A running cockpit restarts on the new hq (the installed one, not this process's old code)."""
    if not any(r["on"] for r in service.status(["desk"])):
        return []
    hq = shutil.which("hq") or str(Path.home() / ".local" / "bin" / "hq")
    run = subprocess.run([hq, "service", "restart", "desk"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return ["cockpit restarted on the new version" if run.returncode == 0 else
            f"cockpit: restart it with `hq service restart desk` ({(run.stderr or run.stdout).strip()[:200]})"]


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
    served = plugin_harnesses()
    for name in sorted(served):
        out.append(result(f"plugin ({name})", "ok", "skills and MCP come from the hq plugin"))
    for name, skill, target in skill_targets(served):
        if not target.exists():
            out.append(result(f"skill {skill.name} ({name})", "fail", f"missing at {target}",
                              "hq setup, or install the hq plugin"))
        elif same_tree(skill, target):
            out.append(result(f"skill {skill.name} ({name})", "ok", f"{target} -> {target.resolve()}"))
        else:
            out.append(result(f"skill {skill.name} ({name})", "warn", f"{target} differs from hq {__version__}'s",
                              "hq setup" + ("" if str(target) in core.installed() else " --force")))
    for a in mcp_harnesses():
        if a.name in served:
            continue
        if mcp_registered(a):
            out.append(result(f"mcp ({a.name})", "ok", f"`hq mcp` is registered as {MCP_NAME!r}"))
        else:
            out.append(result(f"mcp ({a.name})", "fail", f"{a.name} has no MCP server {MCP_NAME!r}",
                              "hq setup, or install the hq plugin"))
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
