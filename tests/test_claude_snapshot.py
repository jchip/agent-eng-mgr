"""Tests for verified Claude statusline snapshot normalization and integration."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_eng  # noqa: F401
import loop
from agents import claude_probe, claude_snapshot


class ClaudeSnapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / "proj"
        self.team = self.project / ".temp" / "eng-mgr"
        self.status = self.team / "status"
        self.status.mkdir(parents=True)
        (self.team / "team.json").write_text("{}", encoding="utf-8")
        self.other_project = self.root / "other"
        (self.other_project / ".git").mkdir(parents=True)
        self.now = int(time.time())

    def write_snapshot(self, session, payload, *, filename=None, mtime=None):
        path = self.status / (filename or f"claude-{session}.json")
        path.write_text(json.dumps(payload), encoding="utf-8")
        ts = self.now - 5 if mtime is None else mtime
        os.utime(path, (ts, ts))
        return path

    def base_payload(self, session="sess-1", project=None):
        return {
            "session_id": session,
            "workspace": {"project_dir": str(project or self.project)},
            "model": {"id": "claude-sonnet-4-6"},
            "effort": {"level": "high"},
            "context_window": {
                "context_window_size": 200000,
                "total_input_tokens": 12000,
                "total_output_tokens": 3400,
                "remaining_percentage": 42.6,
            },
        }

    def probe(self, session_rec, *, step=None, transcript_mtime=None, started=None):
        transcript = self.root / f"{session_rec['sessionId']}.jsonl"
        if step is not None:
            transcript.write_text("\n", encoding="utf-8")
            ts = self.now - 10 if transcript_mtime is None else transcript_mtime
            os.utime(transcript, (ts, ts))
        globs = [str(transcript)] if step is not None else []
        with patch("agents.claude_probe.glob.glob", return_value=globs):
            return claude_probe.claude(
                lambda _: [("%1", 0, session_rec)],
                lambda *_: None,
                lambda *_: dict(step or {}),
                "%1",
                lambda pid: ("%1", 0),
                started=started or (lambda pid: [self.now - 30, 0]),
                folder=lambda: str(self.team),
            )

    def test_metrics_normalizes_and_rejects_invalid_fields(self):
        got = claude_snapshot.metrics(self.base_payload())
        self.assertEqual(got, {
            "context_window_size": 200000,
            "context_input_tokens": 12000,
            "context_output_tokens": 3400,
            "context_left": 43,
            "model": "claude-sonnet-4-6",
            "effort": "high",
        })
        self.assertNotIn("used", got)

        bad = {
            "model": {"id": "<synthetic>"},
            "effort": {"level": "ultra"},
            "context_window": {
                "context_window_size": True,
                "total_input_tokens": -1,
                "total_output_tokens": 1.5,
                "remaining_percentage": 101,
            },
        }
        self.assertEqual(claude_snapshot.metrics(bad), {})

    def test_preserves_native_state_used_and_prefers_newer_structured_data(self):
        self.write_snapshot("sess-1", self.base_payload(), mtime=self.now - 5)
        reg = {"pid": 100, "sessionId": "sess-1", "status": "idle",
               "statusUpdatedAt": (self.now - 2) * 1000, "startedAt": (self.now - 30) * 1000}
        step = {"used": 5000, "model": "claude-old", "effort": "low", "_model_at": self.now - 10}
        got = self.probe(reg, step=step, transcript_mtime=self.now - 10)
        self.assertEqual(got["state"], "idle")
        self.assertEqual(got["used"], 5000)
        self.assertEqual(got["context_window_size"], 200000)
        self.assertEqual(got["context_input_tokens"], 12000)
        self.assertEqual(got["context_output_tokens"], 3400)
        self.assertEqual(got["context_left"], 43)
        self.assertEqual((got["model"], got["effort"]), ("claude-sonnet-4-6", "high"))

        # Transcript strictly newer than snapshot keeps transcript model/effort, fills missing context
        got_older_snap = self.probe(reg, step=step, transcript_mtime=self.now - 2)
        self.assertEqual((got_older_snap["model"], got_older_snap["effort"]), ("claude-old", "low"))
        self.assertEqual(got_older_snap["context_left"], 43)

    def test_rejects_mismatched_stale_symlink_or_unverified_birth(self):
        reg = {"pid": 100, "sessionId": "sess-1", "status": "idle",
               "sessionSince": (self.now - 10) * 1000, "startedAt": (self.now - 30) * 1000}

        # Wrong workspace
        self.write_snapshot("sess-1", self.base_payload(project=self.other_project))
        self.assertNotIn("context_left", self.probe(reg))

        # Wrong session_id
        self.write_snapshot("sess-1", self.base_payload(session="other"))
        self.assertNotIn("context_left", self.probe(reg))

        # Stale before sessionSince
        self.write_snapshot("sess-1", self.base_payload(), mtime=self.now - 20)
        self.assertNotIn("context_left", self.probe(reg))

        # Unverified process birth
        self.write_snapshot("sess-1", self.base_payload(), mtime=self.now - 5)
        self.assertNotIn("context_left", self.probe(reg, started=lambda pid: None))

        # Symlinked snapshot
        real = self.write_snapshot("other", self.base_payload(), mtime=self.now - 5)
        link = self.status / "claude-sess-1.json"
        link.unlink()
        link.symlink_to(real)
        self.assertNotIn("context_left", self.probe(reg))

    def test_cold_import_claude_probe_and_snapshot(self):
        eng_dir = str(Path(__file__).resolve().parents[1] / "eng")
        env = {**os.environ, "PYTHONPATH": eng_dir}
        res = subprocess.run([sys.executable, "-B", "-c", "from agents import claude_probe, claude_snapshot"],
                             env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_linux_birth_and_unsafe_session_id_and_reused_id(self):
        self.write_snapshot("sess-1", self.base_payload(), mtime=self.now - 10)
        reg = {"pid": 100, "sessionId": "sess-1", "status": "idle"}
        proc_stat = f"btime {self.now - 100}\n"
        with patch("agents.claude_probe.sys.platform", "linux"), \
             patch("agents.claude_probe.os.sysconf", return_value=100), \
             patch("builtins.open", return_value=io.StringIO(proc_stat)):
            # Process started at (now - 100) + 1 + 9500/100 = now - 4 -> rejects snapshot at now - 10
            got, _ = claude_snapshot.read_statusline(reg, self.team, started=lambda pid: ["boot", "9500"], now=self.now)
            self.assertEqual(got, {})

        # Requires safe session ID and validated process
        self.assertEqual(claude_snapshot.read_statusline({**reg, "sessionId": "../evil"}, self.team,
                                                         started=lambda pid: [self.now - 30, 0], now=self.now), ({}, None))
        self.assertEqual(claude_snapshot.read_statusline(reg, self.team, started=None, now=self.now), ({}, None))
