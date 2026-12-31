"""Exact resume plans, run by stand-in assistants and judged on fixture session records."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import test_eng
from agents import adapters, agy_snapshot, codex_layout, resume, shell
from domain.errors import No, ValidationError

OLD, NEW = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
ME = (4242, "birth")


class Resume(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home, self.bin, self.folder, self.repo = (self.root / n for n in ("home", "bin", "team", "repo"))
        for path in (self.home, self.bin, self.folder, self.folder / "status", self.repo):
            path.mkdir(mode=0o700)
        for name in ("claude", "codex", "agy"):
            stand_in = self.bin / name
            stand_in.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            stand_in.chmod(0o700)
        env = patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{self.bin}{os.pathsep}/bin",
                                      "CODEX_HOME": str(self.home / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = {"meta": {"repo": str(self.repo), "lead": ["lead"], "lead_agents": {"lead": "codex"}},
                    "members": {name: {"name": name, "agent": name, "model": name + "-model-high"}
                                for name in ("claude", "codex", "agy")}}

    def plan(self, who, before=OLD, after=NEW):
        return resume.plan(self.cfg, who, str(self.folder), before, after, ME)

    def ran(self, who, plan):
        """What the assistant receives from the line that the validator builds."""
        line = shell.LaunchLine(self.cfg, who, str(self.folder), plan.args, resume=plan.session)
        return subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, check=True).stdout.splitlines()

    # fixtures of what each assistant leaves on disk
    def transcript(self, *kinds, session=NEW):
        rows = {"mode": {"type": "mode"},
                "clear": {"type": "user", "message": {"content": "<command-name>/clear</command-name>"}},
                "prompt": {"type": "user", "message": {"content": "hello"}},
                "local": {"type": "system", "subtype": "local_command"}}
        file = self.home / ".claude/projects/-sample" / f"{NEW}.jsonl"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("".join(json.dumps({**rows[kind], "sessionId": session}) + "\n" for kind in kinds))
        file.chmod(0o600)

    def rollout(self, session=NEW, text="{}\n"):
        file = self.home / ".codex/sessions/2030/01/02" / f"rollout-2030-01-02T03-04-05-{session}.jsonl"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def owner(self, pid, session=NEW, birth="birth", **more):
        file = self.folder / "status" / f"agy-{pid}.owner.json"
        file.write_text(json.dumps({"conversation_id": session, "birth": birth, **more}))
        file.chmod(0o600)

    def test_claude_needs_the_records_of_the_clear(self):
        for kinds in ((), ("mode",), ("clear",), ("local",), ("prompt", "local")):
            if kinds:
                self.transcript(*kinds)
            self.assertIsNone(self.plan("claude").args, kinds)
        self.transcript("clear", "local", session=OLD)
        self.assertIn("records of the clear", self.plan("claude").reason)
        self.transcript("mode", "clear", "local")
        self.assertEqual(self.ran("claude", self.plan("claude")),
                         ["--name", "claude", "--model", "claude-model-high", "--resume", NEW])

    def test_codex_needs_the_saved_thread(self):
        for session, text in ((None, ""), (OLD, "{}\n"), (NEW, "")):
            if session:
                self.rollout(session, text)
            plan = self.plan("codex")
            self.assertEqual((plan.session, plan.args, plan.reason), (NEW, None, "codex: the cleared thread is not saved"))
        self.rollout()
        args = self.ran("codex", self.plan("codex"))
        start = args.index("resume")
        self.assertEqual(args[start:], ["resume", "-C", str(self.repo), "--model", "codex-model-high", NEW])
        fresh = shell.command(self.cfg, "codex", str(self.folder))[1:]
        self.assertEqual(args[:start] + args[start + 3:-1], fresh)         # the same settings, then the resume

    def test_codex_resume_keeps_a_recognised_layout(self):
        self.rollout()
        tail = self.plan("codex").args[1:]
        for index, value in enumerate(tail):
            if value == codex_layout.LAUNCH_OPTIONS[1]:
                tail = tail[index + 1:]
        scope = {"ENG_DIR": [str(self.folder)], "ENG_MEMBER": ["codex"]}
        self.assertTrue(codex_layout._launch_tail(tail, scope, {}))
        for other in (tail[:-1], tail[:-1] + ["--last"], tail + ["prompt"], ["resume", "-C", "relative", NEW],
                      ["resume", "--last", str(self.repo), NEW], tail[:3] + ["--model", "bad model", NEW]):
            self.assertFalse(codex_layout._launch_tail(other, scope, {}), other)
        lead = {**scope, "ENG_MEMBER": [""]}
        line = shell.command(self.cfg, "lead", str(self.folder))[-1]
        self.assertTrue(codex_layout._launch_tail([line], lead, {}))
        self.assertFalse(codex_layout._launch_tail(["resume", "-C", str(self.repo), line, NEW], lead, {}))

    def test_codex_resume_binds_only_the_art_free_startup_to_the_launch_thread(self):
        from agents import codex
        from test_codex_startup_art import ready_frame

        self.cfg["meta"]["lead_models"] = {"lead": "gpt-0.1-sample"}
        self.rollout()
        args = self.ran("lead", self.plan("lead"))
        self.assertTrue(codex_layout.builtin(args))
        self.assertEqual(args[-6:], ["resume", "-C", str(self.repo), "--model", "gpt-0.1-sample", NEW])
        env = {"HOME": str(self.home), "CODEX_HOME": os.environ["CODEX_HOME"]}
        entries = [os.fsencode(f"{key}={val}") for key, val in env.items()]
        entries += [os.fsencode(f"ENG_DIR={self.folder}"), b"ENG_MEMBER="]
        with patch.object(codex_layout, "_invocation", return_value=(list(map(os.fsencode, ["codex", *args])), entries)):
            def shown(thread, *, art=False):
                frame = ready_frame(thread, art=art)._replace(layout=None)
                return codex_layout.verified_frame(frame, lambda: codex_layout.declared(1, env))

            resumed = shown(NEW)
            self.assertEqual(resumed.idle().thread_id, NEW)
            self.assertTrue(codex._identity(resumed, "idle", 0)["reset_blank"])
            other = "33333333-3333-3333-3333-333333333333"
            mismatch = shown(other)
            self.assertEqual(mismatch.idle().thread_id, other)
            self.assertFalse(codex._identity(mismatch, "idle", 0)["reset_blank"])
            cleared = shown(other, art=True)
            self.assertEqual(cleared.idle().thread_id, other)
            self.assertTrue(cleared.cleared(resumed))
            self.assertTrue(codex._identity(cleared, "idle", 0)["reset_blank"])

    def test_agy_needs_a_verified_conversation_of_its_own_process(self):
        refused = lambda: self.assertEqual(self.plan("agy").reason, "agy: the cleared conversation is not verified")
        refused()
        for more in ({"session": OLD}, {"birth": "another"}, {"starting": True}):
            self.owner(ME[0], **more)
            refused()
        self.owner(ME[0])
        self.owner(7)
        with patch.object(agy_snapshot, "process_started", return_value="birth"):
            refused()                                                       # two live processes on one conversation
        with patch.object(agy_snapshot, "process_started", return_value=None):
            self.assertEqual(self.ran("agy", self.plan("agy")),
                             ["--model", "agy-model-high", "--conversation", NEW])

    def test_a_lead_resumes_without_replaying_its_notices(self):
        self.rollout()
        plan = self.plan("lead")
        self.assertFalse([word for word in plan.args if " notices " in word])
        self.assertEqual(self.ran("lead", plan)[-4:], ["resume", "-C", str(self.repo), NEW])

    def test_only_two_distinct_session_ids_make_a_plan(self):
        for before, after in ((NEW, NEW), (OLD, "--last"), (OLD, None), (OLD, ""), ("latest", NEW), (OLD, NEW + " x")):
            with self.assertRaises(No, msg=(before, after)):
                self.plan("claude", before, after)

    def test_the_validator_accepts_only_the_generated_command(self):
        self.transcript("clear", "local")
        args = self.plan("claude").args
        folder = str(self.folder)
        for bad, ident in ((args + ["--continue"], NEW), (args[:-1] + [OLD], NEW), (args, OLD), (args, None),
                           (args, "latest")):
            with self.assertRaises(No, msg=(bad, ident)):
                shell.LaunchLine(self.cfg, "claude", folder, bad, resume=ident)
        with self.assertRaises(No):
            shell.command(self.cfg, "claude", folder, resume="latest")

    def test_an_adapter_registers_both_halves_of_a_resume(self):
        for half in ("resume", "unsaved"):
            with patch.dict(adapters.ADAPTERS, {"agy": replace(adapters.ADAPTERS["agy"], **{half: None})}):
                with self.assertRaises(ValidationError):
                    adapters.adapter("agy")


if __name__ == "__main__":
    unittest.main()
