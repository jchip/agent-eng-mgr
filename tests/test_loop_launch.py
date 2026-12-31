"""The loop's pane starts with the final image of this Python, so its launcher cannot change under the ownership check."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_team_launch
from test_eng import Case, ROOT, eng
from test_mixed_team import FAKE
import team_launch

IMAGE = team_launch._executable(os.getpid())
FRAMEWORK = IMAGE.endswith("/Python.app/Contents/MacOS/Python")
# aem start by a Python whose launcher is this file.
START = """
import runpy, sys
sys.executable, sys.argv = sys.argv[1], sys.argv[2:]
sys.path.insert(0, sys.argv[0].rpartition("/")[0])
runpy.run_path(sys.argv[0], run_name="__main__")
"""
WHO = f"""
import json, os, sys
sys.path.insert(0, {str(Path(ROOT, "eng"))!r})
import team_launch
print(json.dumps([sys.executable, sys.prefix, sys.version, team_launch._executable(os.getpid()),
                  "__PYVENV_LAUNCHER__" in os.environ, team_launch.interpreter()]))
"""


class Interpreter(unittest.TestCase):
    def who(self, *start):
        p = subprocess.run(["/usr/bin/env", *start, "-B", "-c", WHO], text=True, capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_only_a_framework_launcher_is_skipped(self):
        framework = "/x/Python.app/Contents/MacOS/Python"
        for platform, image, expected in (("darwin", framework, ["__PYVENV_LAUNCHER__=/v/python3", framework]),
                                          ("darwin", "/x/bin/python3.9", ["/v/python3"]), ("linux", framework, ["/v/python3"]),
                                          ("darwin", OSError(), ["/v/python3"])):
            with self.subTest(platform=platform, image=image), patch("sys.platform", platform), \
                    patch("sys.executable", "/v/python3"), patch("agents.shell._executable", side_effect=[image]):
                self.assertEqual(team_launch.interpreter(), expected)

    def test_the_runtime_is_the_same_also_in_a_virtual_environment(self):
        with tempfile.TemporaryDirectory() as home:
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", home], check=True, timeout=30)
            for python in (sys.executable, str(Path(home, "bin", "python3"))):
                with self.subTest(python=python):
                    seen = self.who(python)
                    self.assertEqual(self.who(*seen[-1]), seen)
                    self.assertFalse(seen[4])                       # its children don't inherit the launcher
                    self.assertEqual(seen[-1][-1], seen[3] if FRAMEWORK else python)
            self.assertEqual(os.path.realpath(seen[1]), os.path.realpath(home))


@unittest.skipUnless(FRAMEWORK, "this Python has no launcher that execs another image")
class SlowLauncher(Case):
    tmux, cleanup_team, until, own_tmux = (
        getattr(test_team_launch.Startup, name) for name in ("tmux", "cleanup_team", "until", "own_tmux"))

    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        # It changes its image long after two equal looks, and before the last check.
        for name, text in (("claude", FAKE), ("launcher", f'#!/bin/bash\nsleep 1.5\nexec "{IMAGE}" "$@"\n')):
            exe = self.root / name
            exe.write_text(text)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        for name in ("TMUX", "TMUX_PANE", "ENG_MEMBER"):
            os.environ.pop(name, None)
        self.addCleanup(env.stop)
        cfg = eng.team()
        cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"))
        cfg["members"] = {"one": dict(name="worker", group="group", levels=cfg["levels"])}
        Path(self.team, "team.json").write_text(json.dumps(cfg))
        self.own_tmux()
        self.addCleanup(self.cleanup_team)

    def start(self):
        return subprocess.run([IMAGE, "-B", "-c", START, str(self.root / "launcher"), str(Path(ROOT, "eng", "eng.py")), "start", "--dir", self.team],
                              text=True, capture_output=True, timeout=40)

    def test_the_loop_and_a_new_dashboard_start_behind_a_slow_launcher(self):
        p = self.start()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(team_launch.records()["panes"][team_launch.LOOP]["image"], IMAGE)
        pane = eng.team()["meta"]["loop_pane"]
        self.tmux("kill-pane", "-t", pane)
        p = self.start()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotEqual(eng.team()["meta"]["loop_pane"], pane)
        self.assertEqual(team_launch.records()["panes"][team_launch.LOOP]["image"], IMAGE)

    def test_a_loop_that_does_change_its_image_is_still_refused(self):
        cfg = eng.team()
        fake = self.root / "launcher"
        fake.write_text(f'#!/bin/bash\nwhile [ ! -e switch ]; do sleep .1; done\nexec "{IMAGE}" -c "input()"\n')
        with patch("agents.shell.interpreter", return_value=[str(fake)]):
            args = team_launch.shell.loop_command(team_launch.folder(), False)
            pane = team_launch._spawn(cfg, team_launch.LOOP, None, args)
        self.assertTrue(team_launch.owned(cfg, team_launch.LOOP, pane))
        (self.root / "switch").touch()
        self.until(lambda: not team_launch.owned(cfg, team_launch.LOOP, pane))
        self.assertEqual(self.tmux("display-message", "-pt", pane, "#{pane_dead}").strip(), "0")


if __name__ == "__main__":
    unittest.main()
