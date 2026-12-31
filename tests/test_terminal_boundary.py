"""Startup, windows, dashboard and help name no terminal of their own. Only the adapters know one."""
import ast
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "eng"
sys.path.insert(0, str(ROOT))
from agents import terminal
from agents.terminal_launch import TmuxLaunch, own_program
from agents.terminal_launch_zellij import ZellijLaunch

CALLERS = ("team_launch.py", "team_start.py", "team_resize.py", "engine/team_add.py", "team_windows.py", "window.py", "dash.py", "cli/help_text.py")
DRIVER = re.compile("tmux|zellij", re.I)


def concrete(source):
    """Imports of a driver, use of the raw selection, and text that names a driver, with their lines."""
    tree = ast.parse(source)
    docs = {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and ast.get_docstring(node) is not None}
    found = []
    for node in ast.walk(tree):
        names = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [getattr(node, "module", None) or "", *(alias.name for alias in node.names)]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            names = [node.value]
        if any(DRIVER.search(name) for name in names) or isinstance(node, ast.ImportFrom) and "selection" in names:
            found.append(node.lineno)
    return found


class Boundary(unittest.TestCase):
    def test_startup_loads_alone(self):
        """The supervisor pane runs team_start.py as a program, with nothing loaded before it."""
        for name in ("team_start", "team_resize", "agents.terminal_launch", "agents.tmux"):
            with self.subTest(name):
                p = subprocess.run([sys.executable, "-B", "-c", f"import {name}"], cwd=ROOT, capture_output=True, text=True, timeout=20)
                self.assertEqual(p.returncode, 0, p.stderr)

    def test_current_pane_inside_tmux(self):
        with patch.dict("os.environ", TMUX="/nowhere/socket,1,0", TMUX_PANE="%1"), \
                patch("agents.tmux.Tmux.current_pane", return_value="%1"):
            self.assertEqual(terminal.current_pane({"meta": {}}), "%1")

    def test_callers_name_no_driver(self):
        for name in CALLERS:
            with self.subTest(name):
                self.assertEqual(concrete((ROOT / name).read_text()), [])
        self.assertIsNone(DRIVER.search((ROOT / "cli/help_text.py").read_text()))        # its docstring is the help

    def test_the_check_sees_each_way_to_name_one(self):
        for source in ("from agents.tmux import Tmux", "from agents import zellij", "import agents.terminal_windows_tmux",
                       "from domain.terminal import selection", "if kind == 'tmux': pass", "x = {'zellij': 1}", "f'in tmux {x}'"):
            with self.subTest(source):
                self.assertEqual(concrete(source), [1])
        self.assertEqual(concrete('"""Runs in tmux."""\nwindow.tmux(cfg)'), [])

    def test_adapters_decide_the_reserved_session_and_the_protected_image(self):
        self.assertEqual([(kind.name, kind.reserved(None, "aem-one")) for kind in (TmuxLaunch, ZellijLaunch)],
                         [("tmux", "aem-one"), ("zellij", None)])
        for image, own in (("/usr/bin/env", True), ("/opt/bin/tmux", True), ("zellij", True), ("/bin/zsh", False), ("/opt/tmux/codex", False)):
            with self.subTest(image):
                self.assertEqual(own_program(image), own)


if __name__ == "__main__":
    unittest.main()
