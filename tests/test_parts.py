"""The package's shape: the core never imports its parts, and a part costs nothing until it is used.

Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_hq  # noqa: E402,F401  (first: it sets the tests' person before hq loads)
from hq import parts, service  # noqa: E402
from hq.cli import build_parser  # noqa: E402

PKG = ROOT / "hq"
OPTIONAL = {"desk", "voice"}            # parts with packages of their own (hq[desk], hq[voice])


def imports(path: Path, top_level_only: bool = False) -> set[str]:
    """Every module a file imports, as a dotted name under hq where relative."""
    package = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])
    tree = ast.parse(path.read_text())
    nodes = tree.body if top_level_only else list(ast.walk(tree))
    out = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join(anchor + ([base] if base else []))
            out.add(base)
            out |= {f"{base}.{a.name}" for a in node.names}
    return out


class Shape(unittest.TestCase):
    def test_the_core_never_imports_a_part_with_packages_of_its_own(self):
        for path in PKG.glob("*.py"):
            bad = {m for m in imports(path) if m.split(".")[:2] in (["hq", p] for p in OPTIONAL)}
            self.assertEqual(bad, set(), f"{path.name} imports {bad}; go through hq/parts.py")

    def test_a_part_module_loads_only_the_standard_library_and_the_core(self):
        for name in parts.PARTS:
            path = ROOT / (name.replace(".", "/") + ".py")
            for m in imports(path, top_level_only=True):
                if m.startswith("hq"):
                    self.assertFalse(any(m.startswith(f"hq.{p}.") and m != name for p in OPTIONAL),
                                     f"{name} imports {m} at load; import it inside the command")
                else:
                    self.assertIn(m.split(".")[0], sys.stdlib_module_names, f"{name} imports {m} at load")

    def test_the_desk_reaches_voice_only_when_a_page_uses_it(self):
        for path in (PKG / "desk").glob("*.py"):
            self.assertFalse({m for m in imports(path, True) if m.startswith("hq.voice")}, path.name)


class Registry(unittest.TestCase):
    def test_parts_bring_their_commands_and_jobs(self):
        self.assertEqual(set(service.jobs()), {"desk", "listen", "housekeep", "mcp"})
        commands = build_parser()._subparsers._group_actions[0].choices
        self.assertIn("desk", commands)
        self.assertIn("learn", commands)


if __name__ == "__main__":
    unittest.main()
