"""Structured Claude status before an assistant response."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_claude_effort import answer
from test_eng import eng
from test_window import Windows
from agents import claude_probe
import dash
import loop
import window


def cache_path(path):
    return path.with_suffix(".jsonl.cache.json")


def cache_data(path, model="claude-sample", level="medium"):
    return {"lastModified": path.stat().st_mtime_ns / 1_000_000,
            "statusline-input": {"session_id": path.stem, "transcript_path": str(path),
                                 "model": {"id": model}, "effort": {"level": level}}}


def write_cache(path, data):
    cache_path(path).write_text(json.dumps(data))


class StatusLineCache(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name, ".claude", "projects", "sample")
        self.project.mkdir(parents=True)
        self.path = self.project / "session.jsonl"
        self.path.touch()
        os.utime(self.path, ns=(1_800_000_000_123_456_789,) * 2)

    def read(self, last_step=loop.last_step):
        registration = {"sessionId": self.path.stem, "status": "idle"}
        with patch.dict(os.environ, HOME=str(self.project.parents[2])):
            return claude_probe.claude(lambda _: [("%1", 0, registration)], lambda *_: None,
                                       last_step, "%1", None)

    def assert_no_model_or_effort(self):
        read = self.read()
        self.assertNotIn("model", read)
        self.assertNotIn("effort", read)

    def test_absent_fresh_and_submillisecond_stale(self):
        self.assert_no_model_or_effort()
        fresh = cache_data(self.path)
        fresh["lastModified"] += 0.00025  # producer and reader can round a fractional millisecond differently
        write_cache(self.path, fresh)
        seen = self.read()
        self.assertEqual((seen.get("model"), seen.get("effort")), ("claude-sample", "medium"))
        old = self.path.stat().st_mtime_ns
        os.utime(self.path, ns=(old + 100_000,) * 2)
        self.assert_no_model_or_effort()
        write_cache(self.path, cache_data(self.path))
        self.assertEqual(self.read().get("effort"), "medium")

    def test_only_current_transcript_in_same_session(self):
        write_cache(self.path, cache_data(self.path))
        other = self.project.with_name("other")
        other.mkdir()
        current = other / self.path.name
        current.touch()
        os.utime(current, ns=(self.path.stat().st_mtime_ns + 1_000_000,) * 2)
        self.assert_no_model_or_effort()
        write_cache(current, cache_data(current, "claude-current", "high"))
        seen = self.read()
        self.assertEqual((seen.get("model"), seen.get("effort")), ("claude-current", "high"))
        os.utime(self.path, ns=(current.stat().st_mtime_ns,) * 2)
        find = claude_probe.glob.glob
        with patch.object(claude_probe.glob, "glob", side_effect=lambda pattern: sorted(find(pattern))):
            self.assert_no_model_or_effort()

    def test_transcript_change_during_observation_defers_cache(self):
        def append(file):
            self.path.write_text("\n")
            write_cache(self.path, cache_data(self.path))
            return loop.last_step(file)

        self.assertNotIn("effort", self.read(append))
        self.assertEqual(self.read().get("effort"), "medium")

    def test_bad_cache_metadata_or_payload_falls_back(self):
        for key, value in (("session_id", "another"), ("transcript_path", str(self.path.with_name("another.jsonl"))),
                           ("model", {}), ("model", {"id": 3}), ("model", {"id": ""}),
                           ("model", {"id": "<synthetic>"}), ("model", {"id": "sample\nother"}),
                           ("effort", {}), ("effort", {"level": "auto"}), ("effort", {"level": True})):
            with self.subTest(key=key, value=value):
                data = cache_data(self.path)
                data["statusline-input"][key] = value
                write_cache(self.path, data)
                self.assert_no_model_or_effort()
        for value in (None, True, "1800000000123.4568", float("nan"), float("inf"),
                      self.path.stat().st_mtime_ns / 1_000_000 + 1):
            with self.subTest(lastModified=value):
                write_cache(self.path, {**cache_data(self.path), "lastModified": value})
                self.assert_no_model_or_effort()
        for raw in (b"[", b"\xff", b"[]", b"{}", b" " * (1 << 20) + json.dumps(cache_data(self.path)).encode()):
            with self.subTest(size=len(raw)):
                cache_path(self.path).write_bytes(raw)
                self.assert_no_model_or_effort()
        os.utime(self.path, ns=(1_000_000,) * 2)
        write_cache(self.path, {**cache_data(self.path), "lastModified": True})
        self.assert_no_model_or_effort()

    def test_requires_regular_local_cache(self):
        sidecar = cache_path(self.path)
        sidecar.mkdir()
        self.assert_no_model_or_effort()
        sidecar.rmdir()
        os.mkfifo(sidecar)
        self.assert_no_model_or_effort()
        sidecar.unlink()
        other = sidecar.with_name("other.json")
        other.write_text(json.dumps(cache_data(self.path)))
        sidecar.symlink_to(other)
        self.assert_no_model_or_effort()

    def test_known_turn_effort_wins_and_cache_must_agree_with_turn_model(self):
        self.path.write_text(json.dumps(answer(0, effort="low", perTurnEffort="high")) + "\n")
        write_cache(self.path, cache_data(self.path))
        self.assertEqual(self.read().get("effort"), "high")
        self.path.write_text(json.dumps(answer(1)) + "\n")
        write_cache(self.path, cache_data(self.path, "claude-other"))
        seen = self.read()
        self.assertEqual(seen.get("model"), "claude-sample")
        self.assertNotIn("effort", seen)
        write_cache(self.path, cache_data(self.path))
        self.assertEqual(self.read().get("effort"), "medium")


class DashboardIdleEffort(Windows):
    def test_fresh_transcript_on_start_and_after_clear(self):
        pane = self.pane()

        def session():
            return claude_probe.registration(claude_probe.sessions, pane, window.seats(eng.team()))["sessionId"]

        def fresh_transcript(session_id, model, level):
            project = Path(self.dir, ".claude", "projects", "sample")
            project.mkdir(exist_ok=True)
            path = project / (session_id + ".jsonl")
            path.touch()
            write_cache(path, cache_data(path, model, level))
            self.assertEqual(path.read_bytes(), b"")
            self.round()
            state = eng.status()["states"]["ada"]
            self.assertEqual((state.get("model"), state.get("effort")), (model, level))
            short_model = model.removeprefix("claude-")
            self.assertIn(f"{short_model} ({level})", dash.plain(dash.Screen(False).lines(100, 24)))
            return path

        old = session()
        previous = fresh_transcript(old, "claude-start", "low")
        self.tmux("send-keys", "-t", pane, "/clear", "Enter")
        self.until(lambda: session() != old)
        self.round()
        self.assertNotIn("effort", eng.status()["states"]["ada"])
        fresh_transcript(session(), "claude-current", "medium")
        self.assertTrue(cache_path(previous).exists())
