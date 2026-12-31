"""Exercise passive lifecycle recording with isolated project directories."""

import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest


HOOK = Path(__file__).resolve().parents[1] / "eng/agents/lifecycle.py"
SESSION = "sample-session_1"


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "sample project"
        self.other = root / "other project"
        for project in (self.project, self.other):
            team = project / ".temp/eng-mgr"
            team.mkdir(parents=True)
            (team / "team.json").write_text("{}", encoding="utf-8")
            (project / ".git").mkdir()

    def payload(self, assistant, event="Stop", **fields):
        keys = ("conversationId", "hookEventName") if assistant == "agy" else ("session_id", "hook_event_name")
        return {keys[0]: SESSION, keys[1]: event, "cwd": str(self.project), **fields}

    def path(self, assistant, project=None, session=SESSION):
        team = (project or self.project) / ".temp/eng-mgr"
        return team / "status" / f"{assistant}-{session}.event.json"

    def invoke(self, assistant, payload, *args, harness=()):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        env = {"ENG_DIR": str(self.other / ".temp/eng-mgr"), "TMUX": "unrelated", "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, *harness, str(HOOK), assistant, *args],
                                input=data, cwd=self.other, env=env, capture_output=True, timeout=5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"{}\n", b""))

    def check_event(self, path, event, session=SESSION, **fields):
        self.assertTrue(path.is_file(), f"missing lifecycle record {path.name}")
        record = json.loads(path.read_bytes())
        self.assertIn("at", record)
        at = record.pop("at")
        self.assertIs(type(at), int)
        self.assertLessEqual(abs(time.time() - at), 10)
        self.assertEqual(record, {"session_id": session, "event": event, **fields})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_records_each_assistants_lifecycle_and_keeps_sessions_and_projects_separate(self):
        for assistant, active in (("claude", "UserPromptSubmit"), ("codex", "UserPromptSubmit"), ("agy", "PreInvocation")):
            for event in ("SessionStart", active, "Stop"):
                with self.subTest(assistant=assistant, event=event):
                    self.invoke(assistant, self.payload(assistant, event, at=0))
                    self.check_event(self.path(assistant), event)

        self.invoke("codex", self.payload("codex", "SessionStart", session_id="another-session"))
        self.invoke("claude", self.payload("claude", "UserPromptSubmit", cwd=str(self.other)))
        self.check_event(self.path("codex", session="another-session"), "SessionStart", session="another-session")
        self.check_event(self.path("claude", self.other), "UserPromptSubmit")
        self.check_event(self.path("claude"), "Stop")
        self.check_event(self.path("codex"), "Stop")
        self.check_event(self.path("agy"), "Stop")
        self.assertEqual(stat.S_IMODE(self.path("agy").parent.stat().st_mode), 0o700)

    def test_saves_only_allowed_metadata(self):
        private = {"prompt": "sample prompt", "last_assistant_message": "sample reply", "lastUserInput": "sample input",
                   "terminationReason": "sample error", "decision": "block", "command": "touch unexpected-marker",
                   "secret": "sample secret", "transcript_path": "/sample/transcript"}
        self.invoke("claude", self.payload("claude", turn_id="turn-1", background_tasks=[private],
                                           session_crons=[], agent_type="sample-profile", **private))
        self.check_event(self.path("claude"), "Stop", turn_id="turn-1", background_task_count=1, session_cron_count=0)
        self.invoke("codex", self.payload("codex", "UserPromptSubmit", turn_id="turn-2", **private))
        self.check_event(self.path("codex"), "UserPromptSubmit", turn_id="turn-2")
        self.invoke("agy", self.payload("agy", fullyIdle=False, rootConversationId=SESSION, **private))
        self.check_event(self.path("agy"), "Stop", fully_idle=False)
        self.invoke("agy", self.payload("agy", fullyIdle=True, **private))
        self.check_event(self.path("agy"), "Stop", fully_idle=True)
        for project in (self.project, self.other):
            self.assertFalse((project / "unexpected-marker").exists())

    def test_agy_accepts_one_workspace_or_uses_cwd_to_select_a_workspace(self):
        self.invoke("agy", self.payload("agy", cwd="", workspacePaths=[str(self.project)]))
        self.check_event(self.path("agy"), "Stop")
        workspace_only = self.payload("agy", "SessionStart", workspacePaths=[str(self.project)])
        del workspace_only["cwd"]
        self.invoke("agy", workspace_only)
        self.check_event(self.path("agy"), "SessionStart")
        nested = self.other / "source"
        nested.mkdir()
        payload = self.payload("agy", "PreInvocation", cwd=str(nested), workspacePaths=[str(self.project), str(self.other)])
        self.invoke("agy", payload)
        self.check_event(self.path("agy", self.other), "PreInvocation")

    def test_invalid_or_ambiguous_payloads_leave_no_snapshot(self):
        no_cwd = self.payload("codex", workspacePaths=[str(self.project)])
        del no_cwd["cwd"]
        duplicate = json.dumps(self.payload("claude")).replace('"session_id"', '"session_id": "another", "session_id"')
        invalid = [b"", b"{", b"[]", b"null", b"\xff", b"[" * 2000, duplicate.encode(),
                   self.payload("claude", secret=float("nan")), self.payload("claude", "Unexpected"),
                   self.payload("claude", "PreInvocation"), self.payload("claude", []),
                   self.payload("claude", session_id="../unsafe"), self.payload("claude", session_id="x" * 129),
                   self.payload("claude", turn_id="sample text"), self.payload("claude", turn_id=7),
                   self.payload("claude", background_tasks={}), self.payload("claude", session_crons=["sample"]),
                   self.payload("claude", cwd="."), self.payload("claude", cwd=f"{self.other}/../{self.project.name}"),
                   self.payload("claude", cwd=str(self.project / "absent"))]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.invoke("claude", payload)
        self.invoke("codex", no_cwd)
        self.invoke("agy", self.payload("agy", "UserPromptSubmit"))
        nested = self.project / "source"
        nested.mkdir()
        for fields in ({"cwd": "", "workspacePaths": [str(self.project), str(self.other)]},
                       {"cwd": str(nested), "workspacePaths": [str(self.project), str(nested)]},
                       {"workspacePaths": [str(self.other)]}, {"workspacePaths": str(self.project)},
                       {"workspacePaths": [str(self.project), "."]}, {"fullyIdle": "true"}, {"fullyIdle": 1}):
            with self.subTest(fields=fields):
                self.invoke("agy", self.payload("agy", **fields))
        self.invoke("unknown", self.payload("claude"))
        self.invoke("claude", self.payload("claude"), "extra")
        for project in (self.project, self.other):
            self.assertFalse(self.path("codex", project).parent.exists())

    def test_known_subagent_input_cannot_replace_main_session_record(self):
        for assistant in ("claude", "codex", "agy"):
            self.invoke(assistant, self.payload(assistant, "SessionStart"))
            self.invoke(assistant, self.payload(assistant, "SubagentStop"))
            variants = ({"rootConversationId": "parent-session"},) if assistant == "agy" else (
                {"agent_id": "other-agent"}, {"agent_transcript_path": "/sample/subagent"})
            if assistant == "codex":
                variants += ({"agent_type": "sample-agent"},)
            for fields in variants:
                with self.subTest(assistant=assistant, fields=fields):
                    self.invoke(assistant, self.payload(assistant, **fields))
            self.check_event(self.path(assistant), "SessionStart")

    def test_uses_nearest_team_and_refuses_git_boundaries_and_symlinks(self):
        nested = self.project / "nested"
        nested.mkdir()
        marker = nested / ".git"
        marker.write_text("gitdir: sample\n", encoding="utf-8")
        payload = self.payload("claude", cwd=str(nested))
        self.invoke("claude", payload)
        self.assertFalse(self.path("claude").exists())
        (nested / ".temp/eng-mgr").mkdir(parents=True)
        (nested / ".temp/eng-mgr/team.json").write_text("{}", encoding="utf-8")
        self.invoke("claude", payload)
        self.check_event(self.path("claude", nested), "Stop")
        self.assertFalse(self.path("claude").exists())

        link = self.project / "linked"
        link.symlink_to(self.other, target_is_directory=True)
        self.invoke("claude", self.payload("claude", cwd=str(link)))
        self.assertFalse(self.path("claude", self.other).exists())
        unsafe = self.path("claude")
        unsafe.parent.symlink_to(self.path("claude", nested).parent, target_is_directory=True)
        self.invoke("claude", self.payload("claude", "SessionStart"))
        self.check_event(self.path("claude", nested), "Stop")

    def test_private_atomic_replacement_preserves_statusline_and_prior_event_on_error(self):
        path = self.path("claude")
        self.invoke("claude", self.payload("claude", "SessionStart"))
        statusline = path.with_name(f"claude-{SESSION}.json")
        statusline.write_bytes(b"sample statusline")
        with path.open("rb") as old:
            self.invoke("claude", self.payload("claude"))
            self.assertEqual(json.load(old)["event"], "SessionStart")
        self.check_event(path, "Stop")
        before = path.read_bytes()
        fail = """
import runpy, sys
from unittest.mock import patch

with patch('os.replace', side_effect=OSError('sample publication failure')):
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        self.invoke("claude", self.payload("claude", "SessionStart"), harness=("-c", fail))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(statusline.read_bytes(), b"sample statusline")
        self.assertEqual(set(path.parent.iterdir()), {path, statusline})


if __name__ == "__main__":
    unittest.main()
