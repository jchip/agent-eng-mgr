"""Run only a copy of the helper, with a fake shared script, in temporary homes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "statusline_setup.py"
FILES = {"claude": ".claude/settings.json", "agy": ".gemini/antigravity-cli/settings.json"}
FAKE = """
import subprocess, sys
print(sys.argv[1], len(sys.argv), flush=True)
if len(sys.argv) > 2:
    sys.exit(subprocess.run(["sh", "-c", sys.argv[2]]).returncode)
"""
TRICKY = "~/'my line' --sep \"a  b\" 'é$HOME' `echo x` \\\n | cat; printf '%s' \"$HOME\""


class Setup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.files = {name: self.home / file for name, file in FILES.items()}
        for file in self.files.values():
            file.parent.mkdir(parents=True)
        self.helper = self.copy("it's a repo")

    def copy(self, name):
        helper = self.root / name / "examples" / EXAMPLE.name
        script = self.root / name / "eng" / "agents" / "statusline.py"
        for file in (helper, script):
            file.parent.mkdir(parents=True)
        shutil.copyfile(EXAMPLE, helper)
        script.write_text(FAKE)
        return helper

    def write(self, name, line=None, **more):
        data = {"model": "é", **more, **({} if line is None else {"statusLine": line})}
        self.files[name].write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return self.files[name].read_bytes()

    def line(self, name):
        return json.loads(self.files[name].read_text(encoding="utf-8")).get("statusLine")

    def run_helper(self, action, name, helper=None):
        return subprocess.run([sys.executable, "-I", str(helper or self.helper), action, name],
                              env={**os.environ, "HOME": str(self.home)}, capture_output=True, text=True, timeout=10)

    def ok(self, *args):
        result = self.run_helper(*args)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def refused(self, action, name):
        file = self.files[name]
        before = file.read_bytes() if file.exists() else None
        result = self.run_helper(action, name)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(file.read_bytes() if file.exists() else None, before)

    def shown(self, command):
        return subprocess.run(["sh", "-c", command], env={**os.environ, "HOME": str(self.home)},
                              capture_output=True, text=True, timeout=10).stdout

    def test_wraps_the_exact_command_and_restores_the_file(self):
        tool = self.home / "my line"
        tool.write_text("#!/bin/sh\nprintf '<%s>' \"$@\"\n")
        tool.chmod(0o700)
        for name in FILES:
            with self.subTest(name=name):
                line = {"type": "command", "command": TRICKY, "padding": 2}
                before = self.write(name, line, other={"keep": [1, None]})
                self.files[name].chmod(0o640)
                self.ok("install", name)
                installed = self.line(name)
                self.assertEqual({**installed, "command": TRICKY}, line)
                self.assertEqual(self.shown(installed["command"]), f"{name} 3\n" + self.shown(TRICKY))
                self.assertEqual(self.files[name].stat().st_mode & 0o777, 0o640)
                once = self.files[name].read_bytes()
                self.ok("install", name)
                self.assertEqual(self.files[name].read_bytes(), once)
                self.ok("restore", name)
                self.assertEqual(self.files[name].read_bytes(), before)
                self.refused("restore", name)

    def test_no_custom_line(self):
        for name, extra in (("claude", {}), ("agy", {"stack_with_default": True})):
            with self.subTest(name=name):
                before = self.write(name)
                self.ok("install", name)
                line = self.line(name)
                self.assertEqual(self.shown(line.pop("command")), f"{name} 2\n")
                self.assertEqual(line, {"type": "command", **extra})
                self.ok("restore", name)
                self.assertEqual(self.files[name].read_bytes(), before)

    def test_missing_settings_file(self):
        self.ok("install", "claude")
        self.assertEqual(self.files["claude"].stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.files["agy"].exists())
        self.ok("restore", "claude")
        self.assertIsNone(self.line("claude"))
        self.files["agy"].parent.rmdir()
        self.refused("install", "agy")

    def test_restore_keeps_later_edits(self):
        self.write("agy", {"type": "command", "command": "mine"})
        self.ok("install", "agy")
        self.write("agy", {**self.line("agy"), "enabled": False}, added=1)
        self.ok("restore", "agy")
        self.assertEqual(self.line("agy"), {"type": "command", "command": "mine", "enabled": False})
        self.assertEqual(json.loads(self.files["agy"].read_text())["added"], 1)

    def test_another_checkout_replaces_the_path_without_nesting(self):
        self.write("claude", {"type": "command", "command": "echo mine"})
        self.ok("install", "claude")
        self.ok("install", "claude", self.copy("second"))
        command = self.line("claude")["command"]
        self.assertIn("/second/eng/agents/statusline.py", command)
        self.assertEqual(self.shown(command), "claude 3\nmine\n")
        self.ok("restore", "claude")
        self.assertEqual(self.line("claude")["command"], "echo mine")

    def test_settings_link_stays_a_link(self):
        self.write("claude")
        real = self.root / "dotfile.json"
        self.files["claude"].rename(real)
        self.files["claude"].symlink_to(real)
        self.ok("install", "claude")
        self.assertTrue(self.files["claude"].is_symlink())
        self.assertIn("statusLine", json.loads(real.read_text()))

    def test_refuses_what_it_cannot_wrap(self):
        for line in ({"type": "command", "command": "mine", "enabled": False}, {"enabled": False}, {"padding": 1},
                     {"type": "other", "command": "mine"}, {"type": "command", "command": ""}, False, [], "mine"):
            with self.subTest(line=line):
                self.write("agy", line)
                self.refused("install", "agy")
        self.write("claude", {"type": "command", "command": "mine"})
        self.ok("install", "claude")
        self.write("claude", {"type": "command", "command": self.line("claude")["command"] + " | cat"})
        self.refused("install", "claude")
        self.refused("restore", "claude")
        for text in ("{", "[]", "null"):
            self.files["claude"].write_text(text)
            self.refused("install", "claude")
        self.write("claude")
        (self.helper.parents[1] / "eng" / "agents" / "statusline.py").unlink()
        self.refused("install", "claude")


if __name__ == "__main__":
    unittest.main()
