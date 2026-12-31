"""Pair made-up agy status files with a made-up process in temporary team folders."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import adapters, agy, agy_owner, agy_snapshot, codex_input, lifecycle, member_probe
from agents.claude_probe import process_started
from agents.codex_snapshot import _started_at
from domain.idle_cache import large_context
from engine import team_observation
from engine.idle_rotation import measurement
import lead_wake
import loop
import window


PID = 4242
SHELL = 4300
TTY = "pts/9"
process_identity = agy_owner.process
CONTEXT = {"context_window_size": 1048576, "remaining_percentage": 81.9435546875, "used_percentage": 18.0564453125,
           "current_usage": {"input_tokens": 9}}
FOUND = {"context_left": 82, "context_window_size": 1048576}
# A new AEM process, a day after the last status line. Only the pane is made up.
RESTARTED = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
from agents import agy_owner, agy_snapshot
process = agy_owner.process
def fixture(pid):
    name, parent = process(pid)
    return ("agy" if name == "sleep" else name), parent
agy_owner.process = fixture
now = time.time() + 86400
time.time = lambda: now
seen = json.loads(sys.argv[4])
print(json.dumps(agy_snapshot.with_context(lambda *args: seen, lambda *args: sys.argv[3] + " 0 agy /dev/pts/9", {}, "%1", lambda: sys.argv[2])))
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

    def test_exact_totals_are_independent_of_percentages_and_size(self):
        counts = {"total_input_tokens": 2 ** 54 + 1, "total_output_tokens": 0}
        expected = {"context_input_tokens": 2 ** 54 + 1, "context_output_tokens": 0}
        self.assertEqual(agy_snapshot.metrics({"context_window": {**CONTEXT, **counts}}), {**FOUND, **expected})
        self.assertEqual(agy_snapshot.metrics({"context_window": counts}), expected)
        for side in ("input", "output"):
            self.assertEqual(agy_snapshot.metrics({"context_window": {f"total_{side}_tokens": 0}}),
                             {f"context_{side}_tokens": 0})
        for bad in (False, True, -1, 3.0, "9", [], None):
            for side, valid in (("input", "output"), ("output", "input")):
                context = {**counts, f"total_{side}_tokens": bad}
                self.assertEqual(agy_snapshot.metrics({"context_window": context}),
                                 {f"context_{valid}_tokens": counts[f"total_{valid}_tokens"]})

    def test_model_display_and_effort_are_validated_without_requiring_counts(self):
        for label, effort in (("Sample (High)", None), ("Sample", {"level": "high"}), ("Sample", "High")):
            data = {"model": {"display_name": label}, "effort": effort}
            self.assertEqual(agy_snapshot.metrics(data), {"model": "Sample", "effort": "high"})
        conflicting = {"model": {"display_name": "Sample (High)"}, "effort": "low"}
        self.assertEqual(agy_snapshot.metrics(conflicting), {"model": "Sample"})
        for label in ("", "  ", "A\nB", "A\x1b[0m", "x" * 257, 1, [], None):
            data = {"model": {"display_name": label}, "effort": "low", "context_window": CONTEXT}
            self.assertEqual(agy_snapshot.metrics(data), FOUND)
        for bad in ([], {}, "unknown", True, 2):
            data = {"model": {"display_name": "Sample"}, "effort": bad}
            self.assertEqual(agy_snapshot.metrics(data), {"model": "Sample"})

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
        self.processes = {PID: ("agy", 1), 7: ("agy", 1)}
        self.pane = f"{PID} 0 agy /dev/{TTY}"
        self.state = {"state": "busy", "model": "Example", "effort": "high"}
        for target, name, new in ((agy_snapshot, "process_started", lambda pid: self.births.get(pid)),
                                  (agy_owner, "process", self.processes.__getitem__),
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

    def status(self, state, age=10):
        self.save(self.file.name, {**self.payload(), "agent_state": state}, age)

    def event(self, event, age=5, **fields):
        data = {"session_id": "one", "event": event, "at": int(time.time() - age), **fields}
        return self.save("agy-one.event.json", data, age)

    def test_verified_state_precedes_the_screen_and_preserves_metadata(self):
        for state, expected in (("idle", "idle"), ("working", "busy"), ("busy", "busy"),
                                ("thinking", "busy"), ("running", "busy")):
            self.status(state)
            for screen in ("idle", "busy", "unreadable"):
                self.assertEqual(self.seen({**self.state, "state": screen}), {**self.state, **FOUND, "state": expected})
        for unknown in (None, False, "unknown", ["idle"]):
            self.status(unknown)
            self.assertEqual(self.seen(), {**self.state, **FOUND})

    def test_latest_valid_signal_wins_including_background_work(self):
        self.status("idle")
        for name, fields in (("PreInvocation", {}), ("Stop", {"fully_idle": False})):
            self.event(name, **fields)
            self.assertEqual(self.seen({"state": "idle"}), {"state": "busy", **FOUND})
            self.event(name, age=15, **fields)
            self.assertEqual(self.seen()["state"], "idle")
        self.status("working")
        self.event("Stop", fully_idle=True)
        self.assertEqual(self.seen(), {**self.state, **FOUND, "state": "idle"})
        self.event("Stop", at=int(time.time()) - 20, fully_idle=True)
        self.assertEqual(self.seen({"state": "idle"})["state"], "busy")

    def test_busy_wins_exact_time_ties_and_session_start_resets(self):
        for state, idle in (("working", True), ("idle", False)):
            self.status(state)
            event = self.event("Stop", age=10, fully_idle=idle)
            os.utime(self.file, ns=(event.stat().st_mtime_ns,) * 2)
            self.assertEqual(self.seen({"state": "idle"})["state"], "busy")
        event = self.event("SessionStart")
        os.utime(self.file, ns=(event.stat().st_mtime_ns,) * 2)
        self.rejected()
        self.status("idle", age=1)
        self.assertEqual(self.seen()["state"], "idle")

    def test_new_conversation_stops_old_signals_before_the_next_status_line(self):
        self.status("idle")
        self.event("Stop", fully_idle=True)
        record = {"conversationId": "two", "hookEventName": "SessionStart", "cwd": str(self.project)}
        with patch.object(agy_owner, "owner", return_value=(PID, self.birth)):
            lifecycle.capture("agy", json.dumps(record).encode())
        self.rejected()
        lifecycle.capture("agy", json.dumps({**record, "hookEventName": "Stop", "fullyIdle": True}).encode())
        self.assertEqual(self.seen(), {**self.state, "state": "idle"})

    def test_restarting_the_same_conversation_cannot_revive_pre_start_data(self):
        self.status("idle")
        record = {"conversationId": "one", "hookEventName": "SessionStart", "cwd": str(self.project)}
        with patch.object(agy_owner, "owner", return_value=(PID, self.birth)):
            lifecycle.capture("agy", json.dumps(record).encode())
        self.rejected()
        lifecycle.capture("agy", json.dumps({**record, "hookEventName": "Stop"}).encode())
        self.rejected()
        lifecycle.capture("agy", json.dumps({**record, "hookEventName": "PreInvocation"}).encode())
        self.assertEqual(self.seen({"state": "idle"}), {"state": "busy"})
        with patch.object(agy_owner, "owner", return_value=(PID, self.birth)):
            data = {**self.payload(), "agent_state": "idle"}
            agy_snapshot.statusline.capture("agy", json.dumps(data).encode())
        self.assertEqual(self.seen(), {**self.state, **FOUND, "state": "idle"})

    def test_hook_alone_requires_a_unique_current_owner(self):
        self.file.unlink()
        self.event("Stop", fully_idle=True)
        self.assertEqual(self.seen(), {**self.state, "state": "idle"})
        self.births[7] = self.birth
        second = self.save("agy-7.owner.json", {"conversation_id": "one", "birth": self.birth})
        self.rejected()
        second.unlink()
        self.save(self.owner.name, {"conversation_id": "", "birth": self.birth})
        self.rejected()

    def test_invalid_events_cannot_supplant_verified_state(self):
        self.status("working")
        for fields in ({"age": 70}, {"age": -30}, {"session_id": "two"}, {"at": True},
                       {"fully_idle": 1}, {"at": int(time.time()) + 10}, {"extra": "field"}):
            self.event("Stop", **{"fully_idle": True, **fields})
            self.assertEqual(self.seen({"state": "idle"})["state"], "busy")
        self.status("idle")
        self.event("Stop")
        self.assertEqual(self.seen()["state"], "idle")
        self.event("PreInvocation").chmod(0o666)
        self.assertEqual(self.seen()["state"], "idle")

    def test_state_and_hooks_cannot_bypass_workspace_or_process_checks(self):
        self.status("idle")
        self.event("Stop", fully_idle=True)
        with patch.object(agy_snapshot, "_owner", side_effect=(("one", 0), ("two", 0))):
            self.rejected()
        with patch.object(agy_snapshot, "process_started", side_effect=(self.birth, [self.birth[0], 5])):
            self.rejected()
        other, _ = self.make_team("other project")
        self.save(self.file.name, {**self.payload(project=other), "agent_state": "idle"})
        self.rejected()

    def test_verified_idle_cannot_override_input_blocks(self):
        self.status("idle")
        for state in ({"state": "waiting"}, {"state": "waiting", "dialog": "Sample?"}):
            self.assertEqual(self.seen(state), {**state, **FOUND})
        self.assertEqual(self.seen({"state": "gone"}), {"state": "gone"})
        rule = "─" * 70
        draft = f"{rule}\n> draft\n{rule}\n"
        for mode, text, expected in ((1, "unknown", "unreadable"), (0, "unknown", "idle"),
                                     (0, draft + "unknown", "unreadable"),
                                     (0, draft + "esc to interrupt    Example · high", "busy"),
                                     (0, draft + "? for shortcuts    Example · high", "waiting"),
                                     (0, "Requesting permission for: sample\nesc to cancel    Example", "unreadable"),
                                     (0, "sample\nPress Enter to confirm or Esc to cancel", "waiting")):
            def tmux(cfg, verb, *args):
                if verb == "capture-pane":
                    return text
                return self.pane if "pane_pid" in args[-1] else f"1 2 {mode} 0 agy"
            seen = member_probe.agy_state(tmux, {}, "%1", folder=lambda: self.team)
            self.assertEqual(seen["state"], expected, (mode, text))
            self.assertEqual({k: seen[k] for k in FOUND}, FOUND)

    def test_trusted_totals_and_model_follow_the_conversation_and_reset(self):
        data = {**self.payload(), "context_window": {**CONTEXT, "total_input_tokens": 90, "total_output_tokens": 17},
                "model": {"display_name": "Other (Low)"}}
        self.save(self.file.name, data)
        counts = {"context_input_tokens": 90, "context_output_tokens": 17}
        expected = {**self.state, **FOUND, **counts, "model": "Other", "effort": "low"}
        self.assertEqual(self.seen(), expected)
        self.assertEqual(agy._agy_merge({"state": "busy", "used": 7}, self.seen()), {**expected, "used": 7})
        self.save(self.file.name, {**data, "model": {"display_name": "Other"}})
        self.assertNotIn("effort", self.seen())
        self.save(self.file.name, {**data, "model": {"display_name": "Example"}})
        self.assertEqual(self.seen()["effort"], "high")
        self.save(self.file.name, {**data, "conversation_id": "two"})
        self.rejected()
        self.save(self.file.name, data)
        self.event("SessionStart", age=1)
        self.rejected()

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
        self.pane = f"7 0 agy /dev/{TTY}"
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
        pane = f"{PID} 0 agy /dev/{TTY}"
        for other in (pane.replace("agy", "sh"), pane.replace(" 0 ", " 1 "), pane.replace(str(PID), "9"), "", None):
            self.pane = other
            self.rejected()
        for later in (pane.replace(str(PID), "9"), pane.replace(" 0 ", " 1 "), ""):
            answers = iter((pane, later))
            with patch.object(self, "tmux", lambda *args: next(answers)):
                self.rejected()

    def test_a_process_with_the_same_pid_but_another_birth_gives_nothing(self):
        births = iter((self.birth, [self.birth[0], 1]))
        with patch.object(agy_snapshot, "process_started", lambda pid: next(births)):
            self.rejected()

    def test_an_owner_that_changes_during_the_read_gives_nothing(self):
        with patch.object(agy_snapshot, "_owner", side_effect=(("one", 0), ("two", 0))):
            self.rejected()

    def shell_job(self):
        self.pane = f"{SHELL} 0 sh /dev/{TTY}"
        self.births[SHELL] = [self.birth[0] - 60, 0]
        self.processes.update({SHELL: ("sh", 1), PID: ("agy", SHELL)})
        table = {SHELL: (1, SHELL, PID, TTY), PID: (SHELL, PID, PID, TTY)}
        lookup = patch.object(codex_input, "process_table", return_value=table)
        lookup.start()
        self.addCleanup(lookup.stop)
        return table

    def test_shell_uses_the_foreground_agy_even_with_a_wrapper_helper_and_background_agy(self):
        table = self.shell_job()
        wrapper, helper, background = 23, 24, 25
        self.processes.update({wrapper: ("wrapper", SHELL), PID: ("agy", wrapper),
                               helper: ("reader", PID), background: ("agy", SHELL)})
        table.update({wrapper: (SHELL, wrapper, wrapper, TTY), PID: (wrapper, wrapper, wrapper, TTY),
                      SHELL: (1, SHELL, wrapper, TTY), helper: (PID, wrapper, wrapper, TTY),
                      background: (SHELL, background, wrapper, TTY)})
        self.births[background] = self.birth
        self.save(f"agy-{background}.owner.json", {"conversation_id": "two", "birth": self.birth}, age=0)
        self.save("agy-two.json", {**self.payload("two"), "context_window": {"remaining_percentage": 3}}, age=0)
        self.assertEqual(self.seen(), {**self.state, **FOUND})
        self.pane = self.pane.replace(" sh ", " agy ")
        self.assertEqual(self.seen(), {**self.state, **FOUND})

    def test_shell_rejects_missing_wrong_or_ambiguous_foreground_jobs(self):
        table = self.shell_job()
        self.assertEqual(self.seen(), {**self.state, **FOUND})
        self.processes.update({9000: ("agy", PID), 9: ("other", SHELL)})
        for rows in ({PID: None}, {SHELL: (1, SHELL, SHELL, TTY)}, {PID: (SHELL, 21, PID, TTY)},
                     {PID: (SHELL, PID, 21, TTY)}, {PID: (SHELL, PID, PID, "pts/8")},
                     {SHELL: (1, SHELL, PID, "pts/8")}, {9000: (PID, PID, PID, TTY)}, {9: (SHELL, PID, PID, TTY)}):
            with self.subTest(rows=rows), patch.dict(table, rows):
                if table[PID] is None:
                    del table[PID]
                self.rejected()
        with patch.dict(table, {PID: (1, PID, PID, TTY)}), patch.dict(self.processes, {PID: ("agy", 1)}):
            self.rejected()
        self.processes[PID] = ("other", SHELL)
        self.rejected()
        self.processes[PID] = ("agy", 1)
        self.rejected()

    def test_shell_owner_and_snapshot_are_required_and_must_be_current(self):
        self.shell_job()
        self.assertEqual(self.seen(), {**self.state, **FOUND})
        self.owner.unlink()
        shell_owner = self.save(f"agy-{SHELL}.owner.json", {"conversation_id": "one", "birth": self.births[SHELL]})
        self.rejected()
        shell_owner.unlink()
        self.save(self.owner.name, {"conversation_id": "one", "birth": self.births[SHELL]})
        self.rejected()
        self.save(self.owner.name, {"conversation_id": "one", "birth": self.birth})
        self.save(self.file.name, self.payload(), age=70)
        self.rejected()
        self.file.unlink()
        self.rejected()

    def test_shell_rechecks_the_pane_job_ancestry_and_both_births(self):
        table = self.shell_job()
        self.assertEqual(self.seen(), {**self.state, **FOUND})

        def new_group():
            table[SHELL] = (1, SHELL, 23, TTY)
            table[PID] = (SHELL, 23, 23, TTY)

        def new_ancestry():
            self.processes[PID] = ("agy", 23)
            table[23] = (SHELL, SHELL, PID, TTY)
            table[PID] = (23, PID, PID, TTY)

        def change(mutate):
            mutate()
            return self.team

        for mutate in (new_group, new_ancestry, lambda: self.births.update({PID: [self.birth[0], 1]}),
                       lambda: self.births.update({SHELL: [self.birth[0], 1]})):
            with self.subTest(mutate=mutate), patch.dict(table), patch.dict(self.processes), patch.dict(self.births):
                self.assertEqual(self.seen(folder=lambda: change(mutate)), self.state)

    @unittest.skipUnless(shutil.which("tmux"), "tmux is required for terminal fixtures")
    def test_an_interactive_shell_in_private_tmux_pairs_its_actual_foreground_process(self):
        socket = self.root / "socket"
        cfg = {"meta": {"tmux": str(socket)}}

        def tmux(*words):
            return window.tmux(cfg, *words)

        self.addCleanup(tmux, "kill-server")
        pane = tmux("-f", "/dev/null", "new-session", "-d", "-P", "-F", "#{pane_id}",
                    "-e", "ENV=/dev/null", "/bin/sh", "-i").strip()
        root = tmux("display-message", "-p", "-t", pane, "#{pane_pid}").strip()
        tmux("send-keys", "-t", pane, "sleep 60", "Enter")
        deadline = time.monotonic() + 5
        while True:
            ps = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,comm="], capture_output=True, text=True,
                                check=True, timeout=5)
            children = [int(pid) for pid, ppid, name in (row.split(None, 2) for row in ps.stdout.splitlines())
                        if ppid == root and os.path.basename(name) == "sleep"]
            if children:
                break
            self.assertLess(time.monotonic(), deadline, "the shell did not start the fixture")
            time.sleep(0.02)
        [pid] = children
        self.save(f"agy-{pid}.owner.json", {"conversation_id": "one", "birth": process_started(pid)})
        self.save(self.file.name, self.payload(), age=-2 if sys.platform.startswith("linux") else 0)

        def fixture(other):
            # Only the stand-in's name is synthetic. Its birth, parent and foreground job come from the OS.
            name, parent = process_identity(other)
            return ("agy" if other == pid and name == "sleep" else name), parent

        with patch.object(agy_owner, "process", fixture), patch.object(agy_snapshot, "process_started", process_started), \
                patch.object(agy_snapshot, "_started_at", _started_at), patch("time.time", return_value=time.time() + 3):
            self.assertEqual(agy_snapshot.with_context(lambda *args: self.state, window.tmux, cfg, pane, lambda: self.team),
                             {**self.state, **FOUND})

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
            probe = lead.call_args[0][2]
            self.assertEqual(probe({}, "%1"), {**screen, **FOUND})
            screen = {"state": "unreadable"}
            self.status("working")
            for read in (loop.agy_state, probe):
                self.assertEqual(read({}, "%1"), {"state": "busy", **FOUND})
            self.event("Stop", fully_idle=True)
            for read in (loop.agy_state, probe):
                self.assertEqual(read({}, "%1"), {"state": "idle", **FOUND})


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
