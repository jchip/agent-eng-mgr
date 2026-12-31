"""Exercise installed commands in two sample projects that share one temporary home."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.integration_setup import configure


EVENTS = {"claude": ("SessionStart", "UserPromptSubmit", "Stop"),
          "agy": ("SessionStart", "PreInvocation", "Stop"),
          "codex": ("SessionStart", "UserPromptSubmit", "Stop")}
SESSION = "sample-session"
OTHER_EVENT = {"claude": "Notification", "agy": "PostInvocation", "codex": "PreCompact"}


class IntegrationFlow(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / "sample home"
        codex_home = self.home / "codex settings"
        env = patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(codex_home),
                                      "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
                                      "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.hooks = {"claude": self.home / ".claude/settings.json", "codex": codex_home / "hooks.json",
                      "agy": self.home / ".gemini/config/hooks.json"}
        self.lines = {"claude": self.hooks["claude"], "agy": self.home / ".gemini/antigravity-cli/settings.json"}
        self.toml = codex_home / "config.toml"
        self.toml_bytes = b'# sample formatting\n[tui]\nstatus_line = [ "model", "thread-id" ]\n'
        self.status_command = shlex.join([sys.executable, "-c", "import sys; "
                                        "sys.stdout.buffer.write(sys.stdin.buffer.read()); "
                                        "sys.stderr.write('sample footer\\n'); sys.exit(17)"])
        self.existing_hook = {"type": "command", "command": "printf '%s\\n' '{}'"}
        self.original = self.make_settings()
        self.toml.write_bytes(self.toml_bytes)
        self.projects = [root / name for name in ("first project", "second project")]
        for project in self.projects:
            (project / ".git").mkdir(parents=True)
            (project / ".temp/eng-mgr").mkdir(parents=True)
            (project / ".temp/eng-mgr/team.json").write_text("{}", encoding="utf-8")

    @staticmethod
    def group(agent):
        return "aem" if agent == "agy" else "hooks"

    def make_settings(self):
        data = {}
        for agent, path in self.hooks.items():
            entry = self.existing_hook if agent == "agy" else {"hooks": [self.existing_hook]}
            data[path] = {self.group(agent): {"Stop": [entry], OTHER_EVENT[agent]: []},
                          "sample": {"nested": [False, "é"]}}
        for path in self.lines.values():
            data.setdefault(path, {})["statusLine"] = {"type": "command", "command": self.status_command, "padding": 2}
        for path, config in data.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(config, ensure_ascii=False) + "\n", encoding="utf-8")
        return data

    def run_command(self, command, data, cwd):
        result = subprocess.run(["/bin/sh", "-c", command], input=data, cwd=cwd,
                                capture_output=True, timeout=10)
        return result.returncode, result.stdout, result.stderr

    def configured_hooks(self, agent):
        path = self.hooks[agent]
        groups = json.loads(path.read_bytes())[self.group(agent)]
        self.assertEqual(set(groups), {*EVENTS[agent], OTHER_EVENT[agent], "PreToolUse"})
        self.assertEqual(groups[OTHER_EVENT[agent]], [])
        commands = {}
        for event in EVENTS[agent]:
            entries = groups[event]
            user_entries = self.original[path][self.group(agent)].get(event, [])
            self.assertEqual(entries[:-1], user_entries)
            if agent != "agy":
                self.assertEqual(len(entries[-1]["hooks"]), 1)
            command = entries[-1] if agent == "agy" else entries[-1]["hooks"][0]
            self.assertEqual(command["type"], "command")
            commands[event] = command["command"]
        return commands

    def hook_payload(self, agent, event, project, index):
        payload = {"cwd": str(project)}
        event_data = {"session_id": SESSION, "event": event}
        if agent == "agy":
            payload.update(hookEventName=event, conversationId=SESSION, rootConversationId=SESSION,
                           workspacePaths=[str(project)], lastUserInput="sample input")
            if event == "Stop":
                payload["fullyIdle"] = event_data["fully_idle"] = bool(index)
        else:
            payload.update(hook_event_name=event, session_id=SESSION)
            if event != "SessionStart":
                payload["turn_id"] = event_data["turn_id"] = f"sample-turn-{index}"
            if event == "UserPromptSubmit":
                payload["prompt"] = "sample prompt"
            if event == "Stop":
                payload["last_assistant_message"] = "sample reply"
                if agent == "claude":
                    payload.update(background_tasks=[{"command": "sample command"}], session_crons=[])
                    event_data.update(background_task_count=1, session_cron_count=0)
        return json.dumps(payload).encode(), event_data

    def test_installed_status_and_lifecycle_commands_keep_projects_and_signals_separate(self):
        expected = {}
        for agent, events in EVENTS.items():
            self.assertEqual(configure(agent, apply=True)[0], "changed")
            commands = self.configured_hooks(agent)
            for index, project in enumerate(self.projects):
                with self.subTest(agent=agent, project=project.name):
                    status = project / ".temp/eng-mgr/status"
                    other = self.projects[1 - index]
                    if agent in self.lines:
                        command = json.loads(self.lines[agent].read_bytes())["statusLine"]["command"]
                        keys = {"claude": "session_id", "agy": "conversation_id"}
                        payload = {keys[agent]: SESSION, "workspace": {"project_dir": str(project)}, "model": f"sample-{index}"}
                        data = b" \r\n" + json.dumps(payload).encode() + b"\n"
                        self.assertEqual(self.run_command(command, data, other), (17, data, b"sample footer\n"))
                        expected[status / f"{agent}-{SESSION}.json"] = data
                    event_path = status / f"{agent}-{SESSION}.event.json"
                    for event in events:
                        data, event_data = self.hook_payload(agent, event, project, index)
                        self.assertEqual(self.run_command(commands[event], data, other), (0, b"{}\n", b""))
                        self.assertTrue(event_path.is_file())
                        saved = event_path.read_bytes()
                        record = json.loads(saved)
                        self.assertIs(type(record.pop("at")), int)
                        self.assertEqual(record, event_data)
                    expected[event_path] = saved
        files = {path: path.read_bytes() for project in self.projects
                 for path in (project / ".temp/eng-mgr/status").iterdir()}
        self.assertEqual(files, expected)
        self.assertEqual(self.toml.read_bytes(), self.toml_bytes)

    def test_preview_repeat_install_and_restore_preserve_settings(self):
        paths = (*self.original, self.toml)
        before = {path: path.read_bytes() for path in paths}
        for agent in EVENTS:
            self.assertEqual(configure(agent)[0], "change")
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        for agent in EVENTS:
            self.assertEqual(configure(agent, apply=True)[0], "changed")
        self.assertEqual(self.toml.read_bytes(), self.toml_bytes)
        installed = {path: (path.stat().st_ino, path.read_bytes()) for path in paths}
        for agent in EVENTS:
            self.assertEqual(configure(agent, apply=True)[0], "ready")
            self.assertEqual(configure(agent, restore=True)[0], "change")
        self.assertEqual({path: (path.stat().st_ino, path.read_bytes()) for path in paths}, installed)

        for path in self.original:
            data = json.loads(path.read_bytes())
            data["later"] = {"sample": [1, True]}
            path.write_text(json.dumps(data), encoding="utf-8")
        for agent in EVENTS:
            self.assertEqual(configure(agent, apply=True, restore=True)[0], "changed")
            self.assertEqual(configure(agent, apply=True, restore=True)[0], "absent")
        for path, data in self.original.items():
            self.assertEqual(json.loads(path.read_bytes()), {**data, "later": {"sample": [1, True]}})
        self.assertEqual(self.toml.read_bytes(), self.toml_bytes)
