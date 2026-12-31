"""Check the lead's hosting guidance through the real integration CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eng"))
from domain.job_gate import job_enforcement_enabled, jobs_enabled


class JobGate(unittest.TestCase):
    def test_requires_valid_wrapper_arguments(self):
        for gate in (None, [], "/sample/wrapper", ["wrapper"], ["/sample/wrapper", None],
                     ["/sample/wrapper", "  "], ["/sample/wrapper\0"]):
            with self.subTest(gate=gate):
                self.assertFalse(jobs_enabled({"meta": {"shell_gate": gate}}))
        for cfg in ({}, {"meta": []}, None):
            with self.subTest(cfg=cfg):
                self.assertFalse(jobs_enabled(cfg))

    def test_enforcement_requires_valid_gate_and_explicit_true(self):
        for gate in (["/sample/bin/python3", "-I", "/sample/ticket_poll.py"], ["/sample/bin/wrapper"]):
            with self.subTest(gate=gate):
                cfg = {"meta": {"shell_gate": gate}}
                self.assertTrue(jobs_enabled(cfg))
                self.assertFalse(job_enforcement_enabled(cfg))
                for value, enabled in ((False, False), (1, False), ("true", False), (True, True)):
                    cfg["meta"]["job_hosting"] = value
                    self.assertIs(job_enforcement_enabled(cfg), enabled)
        self.assertFalse(job_enforcement_enabled({"meta": {"job_hosting": True}}))


class JobHostingIntegration(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.team = root / "team"
        self.team.mkdir()
        home = root / "home"
        self.settings = home / ".claude/settings.json"
        self.settings.parent.mkdir(parents=True)
        self.original = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]},
                         "sample": {"keep": True}}
        self.settings.write_text(json.dumps(self.original))
        # No assistants are running in this fixture. Don't read the host process table.
        empty_ps = root / "ps"
        empty_ps.write_text("#!/bin/sh\nexit 0\n")
        empty_ps.chmod(0o700)
        self.env = {"HOME": str(home), "TMUX_TMPDIR": str(root), "PATH": os.pathsep.join((str(root), os.defpath)),
                    "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.cfg = {"meta": {"project": "sample", "lead": ["lead"], "tmux": str(root / "socket")},
                    "levels": ["low"], "kinds": {"look": {"level": "low", "helper": "lead"}}, "members": {}}

    def integrate(self, *options, error=None):
        config = self.team / "team.json"
        config.write_text(json.dumps(self.cfg))
        before = config.read_bytes()
        run = subprocess.run([sys.executable, str(ROOT / "aem"), "team", "integrate", *options,
                              "--dir", str(self.team), "--from", "lead"], cwd=self.team, env=self.env,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(config.read_bytes(), before)
        if error:
            self.assertNotEqual(run.returncode, 0, run.stdout)
            self.assertIn(error, run.stderr)
        else:
            self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_reports_disabled_and_preserves_user_hooks(self):
        before = self.settings.read_bytes()
        plan = self.integrate()
        self.assertIn("Hosted jobs are off", plan)
        self.assertIn("meta.shell_gate", plan)
        self.assertIn("aem config FILE --from LEAD", plan)
        self.assertEqual(self.settings.read_bytes(), before)

        self.assertIn("Hosted jobs are off", self.integrate("--apply"))
        installed = json.loads(self.settings.read_bytes())
        self.assertEqual(installed["sample"], self.original["sample"])
        self.assertEqual(installed["hooks"]["Stop"][:1], self.original["hooks"]["Stop"])
        self.assertGreater(len(installed["hooks"]["Stop"]), 1)
        self.integrate("--apply", "--restore")
        self.assertEqual(json.loads(self.settings.read_bytes()), self.original)

    def test_installed_hooks_follow_this_teams_opt_in_and_restore(self):
        home = Path(self.env["HOME"])
        (home / ".codex").mkdir()
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        files = {"claude": self.settings, "codex": home / ".codex/hooks.json", "agy": home / ".gemini/config/hooks.json"}
        meta = self.cfg["meta"]
        meta.update(shell_gate=["/sample/wrapper"], job_hosting=True)
        self.env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), self.env["PATH"]))

        def run(command, payload):
            request = dict(who="lead", command=command, entry={}, shell=False, env={}, payload=payload,
                           launch=dict(project=meta["project"], server=meta["tmux"]))
            result = subprocess.run([sys.executable, str(ROOT / "tests/test_job_hook.py"), "assistant"],
                                    input=json.dumps(request), text=True, capture_output=True, cwd=self.team, timeout=10,
                                    env=dict(self.env, ENG_DIR=str(self.team.resolve()), ENG_MEMBER="", ENG_LAUNCH="1" * 32))
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        for agent, path in files.items():
            with self.subTest(agent):
                meta["lead_agents"] = {"lead": agent}
                self.integrate("--apply")
                group = "aem" if agent == "agy" else "hooks"
                command = json.loads(path.read_bytes())[group]["PreToolUse"][0]["hooks"][0]["command"]
                payload = dict(hook_event_name="PreToolUse", session_id="sample", tool_name="Bash", tool_input={"command": "work &"})
                if agent == "agy":
                    payload = dict(hookEventName="PreToolUse", conversationId="sample",
                                   toolCall=dict(name="run_command", args={"CommandLine": "work &"}))
                self.assertIn("aem job run --eta", json.dumps(run(command, payload)))
                self.integrate("--apply", "--restore")
                self.assertEqual(run(command, payload), {})

    def test_renamed_monitor_only_wrapper_is_left_to_its_own_policy(self):
        wrapper = self.team / "project-check"
        marker = self.team / "ran"
        wrapper.write_text('#!/bin/sh\ntouch ran\n[ "$#" = 1 ] && [ "$1" = "sample-poll" ] || exit 126\n')
        wrapper.chmod(0o700)
        self.cfg["meta"]["shell_gate"] = [str(wrapper)]
        for options in ((), ("--apply",)):
            with self.subTest(options=options):
                output = self.integrate(*options)
                self.assertIn("Hosted jobs are in wrapper-only mode", output)
                self.assertIn("may allow only command monitors", output)
                self.assertIn("Background-work enforcement is off", output)
                self.assertIn("After a successful test job", output)
                self.assertFalse(marker.exists())
        for request, expected in (("sample-poll", 0), ("sample-job", 126)):
            result = subprocess.run([str(wrapper), request], cwd=self.team, env=self.env, timeout=10)
            self.assertEqual(result.returncode, expected)
        self.assertTrue(marker.exists())

    def test_reports_opt_in_only_with_a_wrapper(self):
        self.cfg["meta"]["job_hosting"] = True
        self.assertIn("Hosted jobs are off", self.integrate())
        self.cfg["meta"]["shell_gate"] = ["/sample/bin/job-wrapper"]
        self.assertIn("The lead opted in to background-work enforcement", self.integrate())
        self.cfg["meta"]["job_hosting"] = False
        self.assertIn("Background-work enforcement is off", self.integrate())

    def test_config_rejects_non_boolean_opt_in(self):
        for value in ("true", 1):
            with self.subTest(value=value):
                self.cfg["meta"]["job_hosting"] = value
                self.integrate(error="meta.job_hosting: must be true or false")
