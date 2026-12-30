"""Guard the new packages while the original CLI and loop move into them."""
import ast
from pathlib import Path
import re
import sys
import sysconfig
import unittest

ROOT = Path(__file__).resolve().parents[1] / "eng"
LAYERS = {
    "domain": set(),
    "agents": {"domain"}, "store": {"domain"}, "rules": {"domain"},
    "views": {"domain", "rules"},
    "plugins": {"domain", "rules", "views", "agents"},
    "engine": {"plugins", "agents", "rules", "views", "domain", "store"},
    "cli": {"domain", "store", "agents", "engine", "views", "plugins", "rules"},
}
LEGACY = {"eng", "loop", "lead_wake", "dash", "shuffle", "window", "type_line"}
SQL = re.compile(r"\b(SELECT\b.+\bFROM|INSERT\b.+\bINTO|UPDATE\b.+\bSET|DELETE FROM|CREATE TABLE|ALTER TABLE|PRAGMA)\b", re.I | re.S)


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        if isinstance(node, ast.ImportFrom):
            yield "." * node.level + (node.module or "")


class Architecture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {p.relative_to(ROOT): p.read_text() for p in ROOT.rglob("*.py")}
        cls.trees = {p: ast.parse(s) for p, s in cls.sources.items()}

    def test_stdlib_only(self):
        stdlib = getattr(sys, "stdlib_module_names", None)
        if stdlib is None:  # Python 3.9
            root = Path(sysconfig.get_path("stdlib"))
            stdlib = set(sys.builtin_module_names) | {p.stem for p in root.iterdir()}
            stdlib.update(p.name.split(".")[0] for p in (root / "lib-dynload").glob("*.so"))
        for path, tree in self.trees.items():
            for name in imports(tree):
                self.assertIn(name.partition(".")[0], set(stdlib) | LEGACY | LAYERS.keys() | {""}, path)

    def test_layers_and_purity(self):
        for path, tree in self.trees.items():
            layer = path.parts[0]
            if len(path.parts) == 1:
                self.assertIn(path.stem, LEGACY)
                continue
            allowed = LAYERS[layer] | {layer}
            for name in imports(tree):
                dep = name.partition(".")[0]
                if dep in LAYERS or dep in LEGACY:
                    self.assertIn(dep, allowed, (path, name))
                if layer in ("domain", "rules"):
                    self.assertNotIn(dep, {"os", "sys", "sqlite3", "time", "subprocess", "pathlib", "glob", "fcntl", "termios"}, path)
                if layer != "store":
                    self.assertNotEqual(dep, "sqlite3", path)
            for node in ast.walk(tree):
                if layer in ("domain", "rules") and isinstance(node, ast.Call):
                    self.assertNotIn(ast.unparse(node.func), {"open", "time.time", "datetime.now"}, path)
                if layer != "store" and isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(SQL.search(node.value), (path, node.lineno))

    def test_caps_on_new_modules(self):
        for path, tree in self.trees.items():
            if len(path.parts) > 1:
                self.assertLessEqual(len(self.sources[path].splitlines()), 350, path)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        start = node.body[0].end_lineno + 1 if ast.get_docstring(node) else node.lineno
                        self.assertLessEqual(node.end_lineno - start + 1, 50, (path, node.name))

    def test_only_guard_sends_keys(self):
        sites = {str(path) for path, tree in self.trees.items() for node in ast.walk(tree)
                 if isinstance(node, ast.Constant) and node.value == "send-keys"}
        self.assertEqual(sites, {"agents/guard.py"})
