"""Count only valid project snapshots and lifecycle events in temporary folders."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import integration_check


NOW = 2_000_000_000
RECENT = NOW - 5
THREAD = "12345678-1234-1234-1234-123456789012"
OTHER_THREAD = "87654321-4321-4321-4321-210987654321"
AWAITING = "status awaiting, hooks awaiting"


class IntegrationCheck(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "sample project"
        self.other = self.root / "other project"
        self.team = self.make_team(self.project)
        self.other_team = self.make_team(self.other)
        stamp = patch.object(integration_check, "time")
        stamp.start().time.return_value = NOW
        self.addCleanup(stamp.stop)

    def make_team(self, project):
        team = project / ".temp/eng-mgr"
        (team / "status").mkdir(parents=True)
        (project / ".git").mkdir()
        self.write(team / "team.json", {"members": {"worker": {"agent": "codex"}, "other": {"agent": "agy"}},
                                        "meta": {"lead": ["lead"], "lead_agents": {"lead": "codex"}}})
        return team

    def write(self, path, payload, mtime=RECENT, mode=0o600):
        path.write_bytes(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        path.chmod(mode)
        os.utime(path, (mtime, mtime))
        return path

    def show(self, agent="claude", since=0, folder=None):
        return integration_check.summary(agent, self.team if folder is None else folder, since=since)

    def status_payload(self, agent, session, project=None):
        key = "session_id" if agent == "claude" else "conversation_id"
        return {key: session, "workspace": {"project_dir": str(self.project if project is None else project)},
                "model": "sample private value"}

    def event(self, session, event="Stop", **extra):
        return {"session_id": session, "event": event, "at": RECENT, **extra}

    def test_status_and_hooks_count_separately_and_leave_files_unchanged(self):
        for name in ("session-a", "session-b"):
            self.write(self.team / f"status/claude-{name}.json", self.status_payload("claude", name))
        event = self.event("session-a", turn_id="sample-turn", background_task_count=1, session_cron_count=0)
        self.write(self.team / "status/claude-session-a.event.json", event)
        self.write(self.team / "status/agy-session-a.json", self.status_payload("agy", "session-a"))
        self.write(self.team / "status/agy-session-a.event.json", self.event("session-a", "PreInvocation", at=RECENT - 1))
        self.write(self.team / "status/agy-session-b.event.json", self.event("session-b", fully_idle=False))
        self.write(self.other_team / "status/claude-session-c.json", self.status_payload("claude", "session-c", self.other))
        files = set(self.root.rglob("*.json"))
        original = {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in files}
        self.assertEqual(self.show(), "status 2 sessions, hooks 1 session (Stop)")
        self.assertEqual(self.show("agy"), "status 1 session, hooks 2 sessions (Stop)")
        self.assertEqual(self.show("claude", folder=self.other_team), "status 1 session, hooks awaiting")
        self.assertEqual(set(self.root.rglob("*.json")), files)
        self.assertEqual({file: (file.read_bytes(), file.stat().st_mtime_ns) for file in files}, original)

    def test_status_workspace_matches_nearest_team_without_crossing_git_or_links(self):
        child = self.project / "source"
        child.mkdir()
        file = self.team / "status/claude-sample.json"
        self.write(file, self.status_payload("claude", "sample", child))
        self.assertEqual(self.show(), "status 1 session, hooks awaiting")
        (child / ".git").write_text("gitdir: sample\n", encoding="utf-8")
        self.assertEqual(self.show(), AWAITING)
        (child / ".git").unlink()
        self.make_team(child)
        (child / ".git").rmdir()
        self.assertEqual(self.show(), AWAITING)

        link = self.root / "sample link"
        link.symlink_to(self.project, target_is_directory=True)
        for path in (self.other, link, child / "absent", ".", f"{child}/.."):
            with self.subTest(path=path):
                self.write(file, self.status_payload("claude", "sample", path))
                self.assertEqual(self.show(), AWAITING)

    def test_filters_mtime_and_event_time_separately(self):
        status = self.team / "status/claude-sample.json"
        hooks = self.team / "status/claude-sample.event.json"
        for mtime in (RECENT - 1, NOW + 1):
            self.write(status, self.status_payload("claude", "sample"), mtime)
            self.write(hooks, self.event("sample"), mtime)
            self.assertEqual(self.show(since=RECENT), AWAITING)
        self.write(status, self.status_payload("claude", "sample"))
        for at in (RECENT - 1, RECENT + 1, NOW + 1, True, float("nan"), "old"):
            self.write(hooks, self.event("sample", at=at))
            self.assertEqual(self.show(since=RECENT), "status 1 session, hooks awaiting")
        self.write(status, self.status_payload("claude", "sample"), RECENT + 0.75)
        self.write(hooks, self.event("sample"), RECENT + 0.75)
        self.assertEqual(self.show(since=RECENT + 0.5), "status 1 session, hooks 1 session (Stop)")

    def test_ignores_unsafe_files_and_malformed_payloads(self):
        folder = self.team / "status"
        valid = self.status_payload("claude", "sample")
        foreign = self.write(folder / "claude-foreign.json", self.status_payload("claude", "foreign"))
        inode = foreign.stat().st_ino
        fstat = os.fstat

        def foreign_owner(fd):
            info = fstat(fd)
            if info.st_ino == inode:
                values = list(info)
                values[4] = os.geteuid() + 1
                return os.stat_result(values)
            return info

        outside = self.write(self.root / "private file", valid)
        (folder / "claude-sample.json").symlink_to(outside)
        hard = self.write(self.root / "shared file", self.event("shared"))
        os.link(hard, folder / "claude-shared.event.json")
        os.mkfifo(folder / "claude-pipe.event.json")
        self.write(folder / "claude-writable.event.json", self.event("writable"), mode=0o620)
        self.write(folder / "claude-wrong.json", valid)
        self.write(folder / "claude-with space.event.json", self.event("with space"))
        self.write(folder / "claude-big.event.json", json.dumps(self.event("big")).encode() + b" " * 65536)
        self.write(folder / "claude-dup.event.json", b'{"session_id":"dup","session_id":"dup","event":"Stop","at":1999999995}')
        self.write(folder / "claude-bad.event.json", b"[")
        for i, extra in enumerate(({"event": "PreInvocation"}, {"event": ["Stop"]}, {"turn_id": "sample text"},
                                   {"fully_idle": 1}, {"background_task_count": -1}, {"prompt": "sample text"},
                                   {"session_id": "another"})):
            name = f"event-{i}"
            self.write(folder / f"claude-{name}.event.json", self.event(name) | extra)
        with patch.object(integration_check.os, "fstat", side_effect=foreign_owner):
            self.assertEqual(self.show(), AWAITING)

    def test_missing_and_unsafe_status_directories(self):
        status = self.team / "status"
        status.rmdir()
        self.assertEqual(self.show(), AWAITING)
        self.assertFalse(status.exists())
        status.symlink_to(self.other_team / "status", target_is_directory=True)
        self.assertEqual(self.show(), "status unavailable, hooks unavailable")
        status.unlink()
        status.mkdir(mode=0o770)
        status.chmod(0o770)
        self.assertEqual(self.show(), "status unavailable, hooks unavailable")

    def test_requires_owned_team_metadata_even_for_project_local_events(self):
        self.write(self.team / "status/claude-sample.event.json", self.event("sample"))
        config = self.team / "team.json"
        config.unlink()
        self.assertEqual(self.show(), AWAITING)
        config.symlink_to(self.other_team / "team.json")
        self.assertEqual(self.show(), "status unavailable, hooks unavailable")

    def test_codex_counts_valid_distinct_threads_for_team_ids_and_optional_provider(self):
        def snapshot(thread):
            return {"thread": {"id": thread, "model": {"display_name": "Sample Model"},
                               "usage": {"context": {}}, "agent": {"state": "ready"}}}

        status = self.team / "status"
        self.assertEqual(self.show("codex"), "status provider snapshot absent (optional), hooks awaiting")
        self.write(status / "unknown.json", snapshot(OTHER_THREAD))
        self.write(status / "other.json", snapshot(OTHER_THREAD))
        self.write(status / "worker.json", snapshot("invalid"))
        self.write(status / "codex-sample.event.json", self.event("sample", "UserPromptSubmit", turn_id="sample-turn"))
        hooks = "hooks 1 session (UserPromptSubmit)"
        self.assertEqual(self.show("codex"), "status provider snapshot absent (optional), " + hooks)
        self.write(status / "worker.json", snapshot(THREAD))
        self.write(status / "lead.json", snapshot(THREAD))
        self.assertEqual(self.show("codex"), "status 1 session, " + hooks)
        self.write(status / "lead.json", snapshot(OTHER_THREAD))
        self.assertEqual(self.show("codex"), "status 2 sessions, " + hooks)
