"""Pair lifecycle evidence with a synthetic or private native foreground Codex process."""
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from private_tmux import PrivateTmux
from agents import codex, codex_hook, codex_layout, lifecycle, member_probe
from engine.team_observation import display_reading
import window


ENG = Path(codex_hook.__file__).parents[1]
THREAD = "01901234-5678-7abc-8def-0123456789ab"
OTHER = "01901234-5678-7abc-8def-0123456789ac"
PID, BIRTH = 4200, [1, 0]
ID = (PID, BIRTH)
SPOT = (ID, (["100", "1", "4201", "0", "/dev/pts/9"], [2, 0], ()))
SCREEN = "›\n\n  gpt-0.1-sample · Context 20% left\n  ? for shortcuts"
PROGRAM = r"""
#include <fcntl.h>
#include <stdio.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    sleep(2);
    pid_t child = fork();
    if (child < 0) return 3;
    if (child == 0) {
        int input = open(argv[3], O_RDONLY);
        if (input < 0 || dup2(input, STDIN_FILENO) < 0) _exit(4);
        close(input);
        execl("/bin/sh", "sh", "-c", "\"$1\" \"$2\" codex; code=$?; exit \"$code\"",
              "sh", argv[1], argv[2], (char *)0);
        _exit(5);
    }
    int status;
    if (waitpid(child, &status, 0) != child || status != 0) return 6;
    fputs("\033[2J\033[H›\r\n\r\n  gpt-0.1-sample · Context 20% left\r\n  ? for shortcuts\033[1;3H", stdout);
    fflush(stdout);
    sleep(60);
    return 0;
}
"""


class Project(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.team = self.root / ".temp" / "eng-mgr"
        self.team.mkdir(parents=True)
        (self.team / "team.json").write_text("{}")
        self.file = self.team / "status" / codex_hook._filename(PID)

    def signal(self, name, *, thread=THREAD, turn=None, when=None, identity=ID):
        event = dict(session_id=thread, event=name, at=0)
        if turn:
            event["turn_id"] = turn
        with patch.object(codex_hook, "owner", return_value=identity):
            codex_hook.capture(self.root, event, when if when is not None else time.time_ns())

    def saved(self):
        return json.loads(self.file.read_text())

    def screen(self, screen=SCREEN, y=0, x=2, mode=0, changed=None):
        """A stand-in pane. `changed` is what every capture after the first shows."""
        reads = 0

        def tmux(cfg, command, *args):
            if command == "display-message":
                return f"{y} {x} {mode} 0 120 0"
            self.assertEqual(command, "capture-pane")
            nonlocal reads
            reads += 1
            return changed if reads > 1 and changed is not None else screen

        return tmux

    def observe(self, screen=SCREEN, y=0, x=2, mode=0, *, changed=None, identity=SPOT, frame=None, metrics=None):
        tmux = self.screen(screen, y, x, mode, changed)
        with patch.object(codex_hook, "_foreground", return_value=identity):
            return codex.codex_state(tmux, {}, "%1", folder=lambda: self.team, observe_frame=lambda *args: frame,
                                     metrics=metrics, hook_observer=codex_hook.observed)

    def test_member_and_lead_reads_get_the_hook_from_the_registered_adapter(self):
        self.signal("UserPromptSubmit")
        with patch.object(codex_hook, "_foreground", return_value=SPOT):
            def read(screen=SCREEN, **folder):
                return member_probe.codex_state(self.screen(screen), {"meta": {}}, "%1", **folder)

            self.assertEqual(read(folder=self.team)["hook_state"], "busy")          # members, and the loop's reads of a lead
            self.assertNotIn("hook_state", read())                                  # a lead wake names no folder
            self.assertNotIn("hook_state", read(SCREEN.replace("›", "› draft"), folder=self.team))
            self.assertNotIn("hook_state", codex.codex_state(self.screen(), {"meta": {}}, "%1", folder=self.team,
                                                             observe_frame=lambda *args: None))

    def test_latest_start_and_prompt_fence_late_events(self):
        self.signal("SessionStart")
        self.assertEqual(self.saved()["event"]["event"], "SessionStart")
        self.assertNotIn("hook_state", self.observe())
        self.signal("UserPromptSubmit", turn="turn-2")
        prior = self.saved()
        self.signal("Stop", turn="turn-1")
        self.assertEqual(self.saved(), prior)
        self.assertEqual(self.observe()["hook_state"], "busy")
        self.signal("Stop", turn="turn-2")
        self.assertEqual(self.observe()["hook_state"], "idle")
        old = self.saved()["when"]
        self.signal("SessionStart", thread=OTHER)
        self.signal("Stop", when=old, thread=OTHER)
        self.signal("Stop", thread=THREAD)
        self.assertEqual((self.saved()["event"]["session_id"], self.saved()["event"]["event"]), (OTHER, "SessionStart"))
        self.assertNotIn("hook_state", self.observe())

    def test_bad_thread_or_a_replaced_owner_does_not_publish(self):
        self.signal("Stop", thread="ordinary-id")
        self.assertFalse(self.file.exists())
        with patch.object(codex_hook, "owner", side_effect=[ID, (PID, [2, 0])]):
            codex_hook.capture(self.root, dict(session_id=THREAD, event="Stop", at=0), time.time_ns())
        self.assertFalse(self.file.exists())

    def test_owner_accepts_a_native_parent_or_one_shell_hop(self):
        shell, second = PID + 1, PID + 2
        processes = {PID: ("codex", 1), shell: ("sh", PID), second: ("sh", shell)}
        with patch.object(codex_hook.agy_owner, "process", processes.__getitem__), \
                patch.object(codex_hook, "_native", side_effect=lambda pid: pid == PID), \
                patch.object(codex_hook, "process_started", return_value=BIRTH):
            for parent, expected in ((PID, ID), (shell, ID), (second, None)):
                with self.subTest(parent=parent), patch.object(os, "getppid", return_value=parent):
                    self.assertEqual(codex_hook.owner(), expected)

    def test_the_hook_state_is_only_visible_in_display_and_never_sets_session(self):
        self.signal("UserPromptSubmit")
        seen = self.observe()
        self.assertEqual(seen["state"], "idle")
        self.assertNotIn("session", seen)
        self.assertEqual(display_reading(seen)["state"], "busy")
        self.signal("Stop")
        self.assertEqual(self.observe()["hook_state"], "idle")

    def test_stop_respects_existing_blocks_other_threads_and_more_recent_prompts(self):
        self.signal("Stop")
        for screen, extras in ((SCREEN.replace("›", "› draft"), dict(x=7)),
                               (SCREEN.replace("? for shortcuts", "esc to interrupt"), {}),
                               ("› 1. Yes, proceed\n2. No, cancel\nPress Enter to confirm or Esc to cancel", {}),
                               (SCREEN, dict(mode=1)), (f"› A newer prompt\n\n{SCREEN}", dict(y=2)),
                               (SCREEN.replace("Context 20% left", f"Context 20% left · {OTHER}"), {}),
                               (SCREEN, dict(changed=SCREEN + "\nchanged")),
                               (SCREEN, dict(metrics=lambda *args: {"state": "busy"}))):
            with self.subTest(screen=screen, extras=extras):
                self.assertNotIn("hook_state", self.observe(screen, **extras))
        self.assertNotIn("hook_state", self.observe(metrics=lambda *args: {"session": THREAD}))
        frame = Mock()
        frame.footer.return_value.thread_id = THREAD
        frame.idle.return_value = True
        self.assertNotIn("hook_state", self.observe(frame=frame))
        self.assertNotIn("hook_state", self.observe(identity=((PID, [2, 0]), SPOT[1])))

    def test_a_newer_unpaired_prompt_can_only_block(self):
        self.signal("Stop")
        self.assertEqual(self.observe()["hook_state"], "idle")
        with patch.object(codex_hook, "owner", return_value=None):
            lifecycle.capture("codex", json.dumps({"session_id": THREAD, "hook_event_name": "UserPromptSubmit",
                                                    "cwd": str(self.root)}).encode())
        self.assertNotIn("hook_state", self.observe())

    def test_a_replaced_foreground_or_hook_during_observation_is_ignored(self):
        self.signal("Stop")
        different = (ID, (["100", "1", "4201", "0", "/dev/pts/10"], [2, 0], ()))
        with patch.object(codex_hook, "_foreground", side_effect=(SPOT, different)):
            self.assertEqual(codex_hook.observed(None, {}, "%1", self.team, "", allow_stop=True, same_screen=lambda: True), {})

        def newer_prompt():
            self.signal("UserPromptSubmit")
            return True

        with patch.object(codex_hook, "_foreground", return_value=SPOT):
            self.assertEqual(codex_hook.observed(None, {}, "%1", self.team, "", allow_stop=True, same_screen=newer_prompt), {})

    def test_expired_and_untrusted_records_are_ignored(self):
        self.signal("Stop", when=time.time_ns() - 60 * 10**9)
        self.assertNotIn("hook_state", self.observe())
        self.signal("Stop")
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        real = self.file.rename(self.file.with_name("elsewhere.json"))
        self.file.symlink_to(real)
        self.assertNotIn("hook_state", self.observe())

    @unittest.skipUnless(shutil.which("tmux") and shutil.which("cc"), "needs tmux and a native stand-in")
    def test_native_hook_under_a_shell_reaches_the_private_panes_status_view(self):
        binary, payload = self.root / "codex", self.root / "event.json"
        subprocess.run(["cc", "-x", "c", "-", "-o", str(binary)], input=PROGRAM, text=True,
                       capture_output=True, check=True, timeout=20)
        payload.write_text(json.dumps({"session_id": THREAD, "hook_event_name": "UserPromptSubmit", "cwd": str(self.root)}))
        server = PrivateTmux(env={"HOME": self.root, "ENG_DIR": None, "ENG_MEMBER": None})
        self.addCleanup(server.close)
        tmux = server.run
        pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-c", str(self.root),
                    "/bin/bash", "--noprofile", "--norc", "-i").strip()
        words = (str(binary), sys.executable, str(ENG / "agents" / "lifecycle.py"), str(payload))
        tmux("send-keys", "-t", pane, "-l", shlex.join(words))
        tmux("send-keys", "-t", pane, "Enter")
        deadline = time.monotonic() + 8
        while "? for shortcuts" not in tmux("capture-pane", "-pt", pane):
            self.assertLess(time.monotonic(), deadline, "the stand-in did not draw its composer")
            time.sleep(.03)
        cfg = {"meta": {"tmux": server.socket}}
        root = int(tmux("display-message", "-pt", pane, "#{pane_pid}"))
        pid, birth = codex_hook._foreground(window.tmux, cfg, pane)[0]
        self.assertNotEqual(pid, root)
        _, entries = codex_layout._invocation(pid)
        self.assertFalse(any(entry.startswith((b"ENG_DIR=", b"ENG_MEMBER=")) for entry in entries))
        saved = self.team / "status" / codex_hook._filename(pid)
        self.assertEqual(json.loads(saved.read_text())["birth"], birth)
        seen = member_probe.codex_state(window.tmux, cfg, pane, folder=self.team)
        self.assertEqual((seen["state"], seen["hook_state"], display_reading(seen)["state"]), ("idle", "busy", "busy"))
        self.assertNotIn("session", seen)

    def test_verified_relay_metrics_beats_no_footer_owner_hook(self):
        self.signal("UserPromptSubmit", thread=OTHER, when=time.time_ns() - 5 * 10**9)
        seen = self.observe(metrics=lambda *a: {"state": "idle", "model": "gpt-0.1-sample", "context_left": 20})
        self.assertEqual(seen["state"], "idle")
        self.assertNotIn("hook_state", seen)
        self.assertEqual(display_reading(seen)["state"], "idle")

    def test_manual_stop_overrides_stale_working_text_for_display_only_with_clean_composer(self):
        self.signal("Stop")
        stale = "• Working (3s • esc to interrupt)\n" + SCREEN
        seen = self.observe(stale, y=1, x=2)
        self.assertEqual(seen["state"], "busy")
        self.assertEqual(seen["hook_state"], "idle")
        self.assertEqual(display_reading(seen)["state"], "idle")

        # Draft in composer, unanswered prompt, copy mode, and approval dialog keep busy/refused.
        draft_screen = "• Working (3s • esc to interrupt)\n› draft\n\n  gpt-0.1-sample · Context 20% left\n  ? for shortcuts"
        self.assertNotIn("hook_state", self.observe(draft_screen, y=1, x=7))
        unanswered = "› do work\n" + SCREEN
        self.assertNotIn("hook_state", self.observe(unanswered, y=1, x=2))
        self.assertNotIn("hook_state", self.observe(stale, y=1, x=2, mode=1))
        confirm = "›\n  1. Yes\n  2. No\n  enter to confirm"
        self.assertNotIn("hook_state", self.observe(confirm, y=0, x=2))
