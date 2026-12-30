"""Guard the architecture across every module."""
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
LEGACY = {"eng", "loop", "lead_wake", "dash", "shuffle", "team_launch", "team_resize", "team_start", "team_windows", "window", "type_line"}
SQL = re.compile(r"\b(SELECT\b.+\bFROM|INSERT\b.+\bINTO|UPDATE\b.+\bSET|DELETE FROM|CREATE TABLE|ALTER TABLE|PRAGMA)\b", re.I | re.S)
SQL_START = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|REPLACE\s+INTO|DROP\s+(?:TABLE|INDEX)|CREATE\s+(?:TABLE|INDEX)|ALTER\s+TABLE|PRAGMA)(?=\s|$)", re.I)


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
            top_level = len(path.parts) == 1
            if top_level:
                self.assertIn(path.stem, LEGACY)
            allowed = (LAYERS[layer] | {layer}) if not top_level else set(LAYERS) | LEGACY
            for name in imports(tree):
                dep = name.partition(".")[0]
                if dep in LAYERS or dep in LEGACY:
                    self.assertIn(dep, allowed, (path, name))
                if layer in ("domain", "rules"):
                    self.assertNotIn(dep, {"os", "sys", "sqlite3", "time", "subprocess", "pathlib", "glob", "fcntl", "termios"}, path)
                if layer != "store":
                    self.assertNotEqual(dep, "sqlite3", path)
            docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                          if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                          and ast.get_docstring(n) is not None}
            for node in ast.walk(tree):
                if layer in ("domain", "rules") and isinstance(node, ast.Call):
                    self.assertNotIn(ast.unparse(node.func), {"open", "time.time", "datetime.now"}, path)
                if (layer != "store" and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"execute", "executemany", "executescript"}):
                    self.fail(f"{path}:{node.lineno}: database execution outside store")
                if layer != "store" and isinstance(node, ast.JoinedStr):
                    self.assertIsNone(SQL.search(ast.unparse(node)), (path, node.lineno))
                if layer != "store" and isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(SQL.search(node.value) or (SQL_START.search(node.value) if id(node) not in docstrings else None), (path, node.lineno))

    def test_eng_uses_store_accessors(self):
        for node in ast.walk(self.trees[Path("eng.py")]):
            if isinstance(node, ast.Call):
                self.assertNotIn(ast.unparse(node.func).split(".")[-1],
                                 {"execute", "executemany", "executescript", "col"}, node.lineno)
            if isinstance(node, ast.JoinedStr):
                self.assertIsNone(SQL.search(ast.unparse(node)), node.lineno)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertIsNone(SQL.search(node.value), node.lineno)
                self.assertNotRegex(node.value, r"(?i)^\s*(SELECT|INSERT|UPDATE|DELETE|REPLACE INTO|DROP TABLE)\b")

    def test_caps_on_all_modules(self):
        for path, tree in self.trees.items():
            with self.subTest(path=path):
                self.assertLessEqual(len(self.sources[path].splitlines()), 350)
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        start = node.body[0].end_lineno + 1 if ast.get_docstring(node) else node.lineno
                        self.assertLessEqual(node.end_lineno - start + 1, 50, node.name)

    def test_top_level_imports_are_acyclic(self):
        trees = {path.stem: tree for path, tree in self.trees.items() if len(path.parts) == 1}
        edges = {name: {dep.lstrip('.').partition('.')[0] for dep in imports(tree)} & trees.keys()
                 for name, tree in trees.items()}

        def visit(name, path):
            self.assertNotIn(name, path, ' -> '.join((*path, name)))
            for child in edges[name]:
                visit(child, (*path, name))

        for name in trees:
            visit(name, ())

    def test_only_guard_sends_keys(self):
        sites = {str(path) for path, tree in self.trees.items() for node in ast.walk(tree)
                 if isinstance(node, ast.Constant) and node.value == "send-keys"}
        self.assertEqual(sites, {"agents/guard.py"})
