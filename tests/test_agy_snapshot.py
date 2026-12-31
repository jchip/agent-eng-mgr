"""Pair made-up agy status files with a made-up process in temporary team folders."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import adapters, agy, agy_snapshot, member_probe
from agents.claude_probe import process_started
from domain.idle_cache import large_context
from engine import team_observation
from engine.idle_rotation import measurement
import lead_wake
import loop


PID = 4242
CONTEXT = {"context_window_size": 1048576, "remaining_percentage": 81.9435546875, "used_percentage": 18.0564453125,
           "current_usage": {"input_tokens": 9}}
FOUND = {"context_left": 82, "context_window_size": 1048576}
# A new AEM process, a day after the last status line. Only the pane is made up.
RESTARTED = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
from agents import agy_snapshot
now = time.time() + 86400
time.time = lambda: now
seen = json.loads(sys.argv[4])
print(json.dumps(agy_snapshot.with_context(lambda *args: seen, lambda *args: sys.argv[3] + " 0 agy", {}, "%1", lambda: sys.argv[2])))
"""


class Metrics(unittest.TestCase):
    def left(self, **context):
        return agy_snapshot.metrics({"context_window": context}).get("context_left")

    def test_percentages_round_to_the_nearest_integer(self):
        self.assertEqual(agy_snapshot.metrics({"context_window": CONTEXT}), FOUND)
        for value, left in ((0, 0), (0.4, 0), (0.5, 1), (82.5, 83), (99.4, 99), (99.5, 100), (100, 100)):
            self.assertEqual(self.left(remaining_percentage=value, used_percentage=50), left)

    def test_used_replaces_only_an_unusable_remaining(self):
        for bad in (None, "81", True, -1, 100.1, [], 10 ** 400, float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(self.left(remaining_percentage=bad, used_percentage=18.1), 82)
                self.assertIsNone(self.left(remaining_percentage=bad, used_percentage=bad))
        self.assertEqual(self.left(used_percentage=0), 100)
        self.assertIsNone(self.left(total_input_tokens=10, current_usage={"input_tokens": 5}, context_window_size=100))

    def test_a_malformed_size_or_context_is_unknown(self):
        for bad in (None, 0, -1, True, 1.5, "9"):
            self.assertEqual(agy_snapshot.metrics({"context_window": {**CONTEXT, "context_window_size": bad}}), {"context_left": 82})
        for payload in ({}, {"context_window": None}, {"context_window": []}, {"context_window": {}}):
            self.assertEqual(agy_snapshot.metrics(payload), {})


class Paired(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project, self.team = self.make_team("sample project")
        self.birth = [int(time.time()) - 60, 0]
        self.births = {PID: self.birth}
        self.pane = f"{PID} 0 agy"
        self.state = {"state": "busy", "model": "Example", "effort": "high"}
        for target, name, new in ((agy_snapshot, "process_started", lambda pid: self.births.get(pid)),
                                  (agy_snapshot, "_started_at", lambda birth: birth[0])):
            patcher = patch.object(target, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.owner = self.save(f"agy-{PID}.owner.json", {"conversation_id": "one", "birth": self.birth})
        self.file = self.save("agy-one.json", self.payload())

    def make_team(self, name):
        team = self.root / name / ".temp/eng-mgr"
        (team / "status").mkdir(parents=True)
        (self.root / name / ".git").mkdir()
        (team / "team.json").write_text("{}")
        return self.root / name, team

    def payload(self, session="one", project=None):
        return {"conversation_id": session, "workspace": {"project_dir": str(project or self.project)}, "context_window": CONTEXT}

    def save(self, name, data, age=5):
        path = self.team / "status" / name
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        path.chmod(0o600)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def tmux(self, cfg, *words):
        return self.pane

    def seen(self, state=None, folder=None):
        probe = lambda *args: dict(state or self.state)
        return agy_snapshot.with_context(probe, self.tmux, {}, "%1", folder or (lambda: str(self.team)))

    def rejected(self):
        self.assertEqual(self.seen(), self.state)

    def test_metrics_join_every_live_state_and_change_nothing_else(self):
        for state in ({"state": "idle"}, self.state, {"state": "waiting", "dialog": "Sample?"}, {"state": "unreadable"}):
            self.assertEqual(self.seen(state), {**state, **FOUND})
        self.assertEqual(self.seen({"state": "gone"}), {"state": "gone"})

    def test_an_old_file_of_an_idle_process_still_counts(self):
        self.save(self.file.name, self.payload(), age=55)
        self.assertEqual(self.seen(), {**self.state, **FOUND})

    def restarted(self, pid, state):
        words = [sys.executable, "-c", RESTARTED, str(Path(agy_snapshot.__file__).parents[1]), str(self.team), str(pid), json.dumps(state)]
        return json.loads(subprocess.run(words, capture_output=True, text=True, check=True, timeout=30).stdout)

    def test_a_quiet_agy_keeps_its_reading_after_a_day_and_an_aem_restart(self):
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        owner = {"conversation_id": "one", "birth": process_started(process.pid)}
        self.save(f"agy-{process.pid}.owner.json", owner)
        self.save(self.file.name, self.payload(), age=-5)        # Linux rounds the process start up
        for state in ({"state": "waiting", "dialog": "Sample?"}, {"state": "idle"}):
            self.assertEqual(self.restarted(process.pid, state), {**state, **FOUND})
        self.save(f"agy-{process.pid}.owner.json", {**owner, "conversation_id": ""})
        self.assertEqual(self.restarted(process.pid, state), state)
        self.save(f"agy-{process.pid}.owner.json", owner)
        self.assertEqual(self.restarted(process.pid, state), {**state, **FOUND})
        process.kill()
        process.wait()
        self.assertEqual(self.restarted(process.pid, state), state)

    def test_a_cleared_agy_shows_nothing_until_the_new_conversation_reports(self):
        self.save(self.owner.name, {"conversation_id": "", "birth": self.birth})
        self.save("agy-.json", self.payload(""))
        self.rejected()
        self.save(self.owner.name, {"conversation_id": "two", "birth": self.birth})
        self.rejected()
        self.save("agy-two.json", {**self.payload("two"), "context_window": {"remaining_percentage": 99.9}})
        self.assertEqual(self.seen()["context_left"], 100)

    def test_a_file_from_before_the_process_or_the_future_is_stale(self):
        for age in (70, -60):
            self.save(self.file.name, self.payload(), age=age)
            self.rejected()

    def test_the_owner_must_name_this_process_run(self):
        for birth in ([self.birth[0] - 1, 0], None, "x"):
            self.save(self.owner.name, {"conversation_id": "one", "birth": birth})
            self.rejected()
        self.births.clear()
        self.save(self.owner.name, {"conversation_id": "one", "birth": None})
        self.rejected()

    def test_no_owner_means_no_guess_from_the_only_or_latest_file(self):
        self.owner.unlink()
        self.rejected()

    def test_each_process_gets_only_its_own_conversation(self):
        self.births[7] = [self.birth[0], 7]
        self.save("agy-7.owner.json", {"conversation_id": "two", "birth": self.births[7]})
        self.save("agy-two.json", {**self.payload("two"), "context_window": {"remaining_percentage": 3}}, age=0)
        self.assertEqual(self.seen()["context_left"], 82)
        self.pane = "7 0 agy"
        self.assertEqual(self.seen()["context_left"], 3)

    def test_a_conversation_of_two_live_processes_is_ambiguous(self):
        self.save("agy-7.owner.json", {"conversation_id": "one", "birth": [5, 5]})
        self.assertEqual(self.seen(), {**self.state, **FOUND})     # that process is gone
        self.save("agy-8.owner.json", {"conversation_id": "one", "birth": None})
        self.assertEqual(self.seen(), {**self.state, **FOUND})
        self.births[7] = [5, 5]
        self.rejected()

    def test_the_file_must_name_its_conversation_and_this_project(self):
        other, _ = self.make_team("other project")
        nested = self.project / "nested"
        nested.mkdir()
        self.save(self.file.name, self.payload(project=nested))
        self.assertEqual(self.seen(), {**self.state, **FOUND})
        for payload in (self.payload("two"), self.payload(project=other), self.payload(project="relative"),
                        {"conversation_id": "one", "context_window": CONTEXT}):
            self.save(self.file.name, payload)
            self.rejected()

    def test_unsafe_conversation_names_never_become_paths(self):
        for name in ("../status/agy-one", "one.owner", "", 5, None, ["one"]):
            self.save(self.owner.name, {"conversation_id": name, "birth": self.birth})
            if name == "one.owner":
                self.save("agy-one.owner.json", self.payload(name))
            self.rejected()

    def test_a_pane_that_is_replaced_or_not_agy_itself_gives_nothing(self):
        for pane in (f"{PID} 0 sh", f"{PID} 1 agy", "9 0 agy", "", None):
            self.pane = pane
            self.rejected()
        for later in ("9 0 agy", f"{PID} 1 agy", ""):
            answers = iter((f"{PID} 0 agy", later))
            with patch.object(self, "tmux", lambda *args: next(answers)):
                self.rejected()

    def test_a_process_with_the_same_pid_but_another_birth_gives_nothing(self):
        births = iter((self.birth, [self.birth[0], 1]))
        with patch.object(agy_snapshot, "process_started", lambda pid: next(births)):
            self.rejected()

    def test_an_owner_that_changes_during_the_read_gives_nothing(self):
        with patch.object(agy_snapshot, "_owner", side_effect=("one", "two")):
            self.rejected()

    def test_unsafe_files_are_ignored(self):
        for path in (self.owner, self.file):
            good, away = path.read_bytes(), self.root / "away.json"

            def link():
                away.write_bytes(good)
                path.unlink()
                path.symlink_to(away)

            hazards = {"symlink": link, "hard link": lambda: os.link(path, self.root / "second"),
                       "pipe": lambda: (path.unlink(), os.mkfifo(path, 0o600)), "writable": lambda: path.chmod(0o622),
                       "large": lambda: self.save(path.name, good + b" " * (1 << 16)),
                       "duplicate key": lambda: self.save(path.name, b'{"conversation_id": "two", ' + good[1:]),
                       "broken": lambda: self.save(path.name, b"{"), "list": lambda: self.save(path.name, b"[]"),
                       "deep": lambda: self.save(path.name, b"[" * 30000), "missing": path.unlink}
            for name, damage in hazards.items():
                with self.subTest(file=path.name, hazard=name):
                    try:
                        damage()
                        self.rejected()
                    finally:
                        path.unlink(missing_ok=True)
                        (self.root / "second").unlink(missing_ok=True)
                        self.save(path.name, good)
                    self.assertEqual(self.seen(), {**self.state, **FOUND})

    def test_unsafe_or_missing_folders_never_hide_the_state(self):
        def no_team():
            raise agy_snapshot.No("no team")
        link = self.root / "link"
        link.symlink_to(self.team)
        for folder in (no_team, lambda: None, lambda: str(link), lambda: str(self.root), lambda: "relative"):
            self.assertEqual(self.seen(folder=folder), self.state)
        (self.team / "status").chmod(0o777)
        self.rejected()

    def test_live_observers_pass_the_team_folder_without_an_environment(self):
        folder, screen = str(self.team), {"state": "waiting", "dialog": "Sample?"}
        source = type("Source", (), {"folder": staticmethod(lambda: folder), "probe": None})
        with patch.dict(os.environ), patch.object(loop, "_source", source), patch.object(lead_wake, "_source", source), \
                patch.object(lead_wake, "folder", lambda: folder), patch("window.tmux", self.tmux), \
                patch.object(member_probe, "_pane_state", lambda *args: dict(screen)):
            os.environ.pop("ENG_DIR", None)
            self.assertEqual(loop.agy_state({}, "%1"), {**screen, **FOUND})
            with patch.object(team_observation, "lead_agent") as lead:
                lead_wake._observe({}, "lead", "%1", None, [])
            self.assertEqual(lead.call_args[0][2]({}, "%1"), {**screen, **FOUND})


class Decisions(unittest.TestCase):
    """The percentage of agy is for display. Rules that save, clear, warn or wake must not see it."""
    seen = {"state": "idle", "since": 1, "used": 0, **FOUND, "context_left": 5}
    cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%1"}, "lead_agents": {"lead": "agy"}},
           "members": {"ben": {"name": "ben", "group": "one", "agent": "agy"}}}

    def test_member_rules_ignore_it(self):
        member = self.cfg["members"]["ben"]
        self.assertIsNone(measurement(member, self.seen))
        self.assertIsNone(large_context(self.cfg, "ben", self.seen))
        self.assertIs(measurement({**member, "agent": "codex"}, self.seen), True)
        self.assertEqual(large_context(self.cfg, "ben", {**self.seen, "agent": "codex"}), (None, 95))

    def test_a_lead_shows_it_but_its_rules_do_not_get_it(self):
        io = adapters.ProbeIO(None, None, {"agy": lambda cfg, pane: dict(self.seen)})
        shown = team_observation.read_lead_context(lambda *args: {"%1"}, io, self.cfg, ["1", "2"])["panes"]["lead"]
        self.assertEqual({key: shown[key] for key in FOUND}, {**FOUND, "context_left": 5})

        def tmux(cfg, verb, *args):
            return {"list-panes": "1 2 %1 0", "display-message": "9 0 agy 80"}.get(verb, "")
        lead = team_observation.lead_agent(tmux, None, io.pane_probes["agy"], None, lambda pid: [1, 2],
                                           self.cfg, "lead", "%1", None, ["1", "2"])
        self.assertEqual((lead["state"], lead["context_left"]), ("idle", None))

    def test_a_custom_state_keeps_the_metrics_of_the_pane(self):
        merged = agy._agy_merge({"state": "idle", "used": 7, "model": "Custom"}, {"state": "idle", "model": "Other", **FOUND})
        self.assertEqual(merged, {"state": "idle", "used": 7, "model": "Custom", **FOUND})


if __name__ == "__main__":
    unittest.main()
