"""The public executable and the legacy script share one CLI."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "eng" / "eng.py"
LEGACY = (sys.executable, PROGRAM)
PUBLIC = (ROOT / "aem",)


class AemCli(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name)
        self.team = self.cwd / "team data"
        self.env = dict(os.environ, ENG_DIR=str(self.team), TMUX_TMPDIR=str(self.cwd),
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("TMUX", "TMUX_PANE", "PYTHONPATH"):
            self.env.pop(key, None)

    def cli(self, entry, *args, status=0):
        result = subprocess.run([*entry, *args], cwd=self.cwd, env=self.env, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout if status == 0 else result.stderr

    def configure(self):
        self.cli(LEGACY, "init")
        self.cli(LEGACY, "config", ROOT / "team.example.json")

    def test_help_uses_aem_for_both_entry_points(self):
        for entry in (LEGACY, PUBLIC):
            with self.subTest(entry=entry):
                help_text = self.cli(entry, "--help")
                self.assertTrue(help_text.startswith("usage: aem "))
                self.assertIn("AEM ", help_text)
                self.assertIn("  aem team set --count N --model MODEL", help_text)
                self.assertIn("  aem team add MEMBER --agent ASSISTANT --model MODEL", help_text)
                self.assertIn("Use aem run --stop", help_text)
                self.assertNotRegex(help_text, r"\beng ")
                self.assertTrue(self.cli(entry, "report", "--help").startswith("usage: aem report "))

    def test_argument_errors_use_aem(self):
        error = self.cli(PUBLIC, "report", status=2)
        self.assertTrue(error.startswith("usage: aem report "))
        self.assertIn("\naem report: error:", error)

    def test_dispatch_errors_show_aem_commands(self):
        self.configure()
        for args, message in (
            (("team", "set"), "aem team set needs --count"),
            (("team", "back", "--model", "sample"), "Use --model and --agent with team set or add."),
            (("team", "reshuffle", "sample"), "aem team reshuffle takes no FILE"),
            (("team", "back", "--apply"), "only for aem team reshuffle"),
            (("team", "plan"), "aem team plan needs a FILE"),
            (("free", "1"), 'aem free TASK "WHY" needs a reason'),
        ):
            with self.subTest(args=args):
                self.assertIn(message, self.cli(PUBLIC, *args, "--from", "lead", status=1))

    def test_edit_refuses_a_busy_replacement_without_recording_a_hold(self):
        self.configure()
        for entry, title, machine, member in ((PUBLIC, "First task", "bench", "m1"),
                                               (LEGACY, "Second task", "vm-1", "m2")):
            self.cli(entry, "add", title, "--kind", "read", "--machines", machine,
                     "--only", member, "--from", "lead")
            self.assertIn("YOUR TASK", self.cli(entry, "next", "--from", member))
        before = self.cli(PUBLIC, "show", "1")

        failed = self.cli(PUBLIC, "edit", "1", "--title", "Changed", "--hold", "pause",
                          "--machines", "vm-1", "--from", "lead", status=1)
        self.assertIn("vm-1 belongs to task 2", failed)
        self.assertEqual(self.cli(LEGACY, "show", "1"), before)
        machines = json.loads(self.cli(LEGACY, "status", "--json"))["machines"]
        self.assertEqual((machines["bench"]["task"], machines["vm-1"]["task"]), (1, 2))

        self.cli(LEGACY, "edit", "1", "--hold", "pause", "--from", "lead")
        self.assertIn("confirm", self.cli(PUBLIC, "stop", "--from", "m1"))

    def test_symlink_and_legacy_share_team_data_and_lock(self):
        link = self.cwd / "local launcher"
        link.symlink_to(PUBLIC[0])
        self.configure()
        self.cli(LEGACY, "add", "Example task", "--kind", "read", "--from", "lead", "--only", "m1")
        out = self.cli((link,), "next", "--from", "m1", "--dir", self.team.name)
        self.assertIn("Task 1 ", out)
        self.assertIn(f"Report: python3 {shlex.quote(str(PROGRAM))} report", out)
        self.assertIn("RUNNING", self.cli(LEGACY, "show", "1"))

        with (self.team / "loop.lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for entry in (LEGACY, (link,)):
                with self.subTest(entry=entry):
                    error = self.cli(entry, "run", "--rounds", "0", status=1)
                    self.assertIn("the loop of this team runs already", error)
        self.cli((link,), "run", "--rounds", "0")
