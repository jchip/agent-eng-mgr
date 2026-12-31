"""Adopt a test lead only from its own pane on a private tmux server."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_eng import Case, eng, ROOT
import test_team_launch as fixtures
from domain.errors import No
from engine import supervisor
import loop
import team_launch
import team_start
import window


CALLER = """
import json, os, pathlib, subprocess, sys, time
control, program = pathlib.Path(sys.argv[1]), sys.argv[2:]
request, receipt = control / "request", control / "receipt"
(control / "ready").touch()
while True:
    if request.exists():
        args = json.loads(request.read_text())
        request.unlink()
        result = subprocess.run([*program, *args], capture_output=True, text=True, timeout=20)
        temp = control / "writing"
        temp.write_text(json.dumps([result.returncode, result.stdout, result.stderr]))
        temp.replace(receipt)
    time.sleep(0.02)
"""


class LoopConflict(unittest.TestCase):
    def test_adoption_refuses_an_unrecorded_running_loop_on_the_current_server(self):
        with patch.object(team_start, "supervised", return_value=True), patch("team_windows._running_loop", return_value="%7"):
            with self.assertRaisesRegex(No, "loop outside aem start"):
                team_start._running({}, {"panes": {}}, {}, True)
            self.assertTrue(team_start._running({}, {"panes": {}}, {team_launch.LOOP: "%7"}, True))


class Adoption(Case):
    tmux, cleanup_team = fixtures.Startup.tmux, fixtures.Startup.cleanup_team
    own_tmux = fixtures.Startup.own_tmux
    until, calls, ready = fixtures.Startup.until, fixtures.Startup.calls, fixtures.Startup.ready

    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        self.program = str(Path(ROOT, "eng", "eng.py"))
        self.command = [sys.executable, self.program, "start", "--dir", self.team]
        self.script = self.root / "caller.py"
        self.script.write_text(CALLER)
        self.file = Path(self.team, "team.json")
        self.control = None
        for name in ("codex", "agy"):
            exe = self.root / name
            exe.write_text(f"#!{fixtures.PYTHON}\n" + fixtures.FAKE)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, ZDOTDIR=str(self.root), PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        for key in ("TMUX", "TMUX_PANE", "ENG_MEMBER"):
            os.environ.pop(key, None)
        self.own_tmux()
        self.addCleanup(self.cleanup_team)
        self.cfg = eng.team()
        self.cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"), lead_agents={"lead": "agy"})
        self.cfg["meta"].pop("lead_panes", None)
        self.cfg["members"] = {"one": dict(name="worker", group="group", levels=self.cfg["levels"], agent="codex")}
        self.file.write_text(json.dumps(self.cfg))
        with eng.data() as db:
            loop.value(db, "mode", "off")

    def caller(self, *, new=True, **environment):
        self.control = self.root / ("control" if self.control is None else "next-control")
        self.control.mkdir()
        place = ("-f", "/dev/null", "new-session", "-d", "-s", "work") if new else ("new-window", "-d", "-t", "work:")
        env = [arg for key, value in environment.items() for arg in ("-e", f"{key}={value}")]
        pane = self.tmux(*place, "-P", "-F", "#{pane_id}", *env, fixtures.PYTHON,
                         str(self.script), str(self.control), *self.command)
        self.assertIsNotNone(pane)
        self.until(lambda: (self.control / "ready").exists())
        return pane.strip()

    def from_caller(self, *args):
        receipt = self.control / "receipt"
        receipt.unlink(missing_ok=True)
        temp = self.control / "input"
        temp.write_text(json.dumps(args))
        temp.replace(self.control / "request")
        end = time.monotonic() + 22
        while not receipt.exists():
            self.assertLess(time.monotonic(), end, "the caller produced no result")
            time.sleep(.05)
        return json.loads(receipt.read_text())

    def started(self, pane, *, calls=1):
        code, output, error = self.from_caller("--from", "lead")
        self.assertEqual(code, 0, error)
        self.assertIn(f"pane {pane}", output)
        self.ready(calls)
        cfg = eng.team()
        self.assertEqual(cfg["meta"]["lead_panes"], {"lead": pane})
        state = team_launch.records()
        self.assertEqual(state.get("borrowed", {}).get("lead", {}).get("pane"), pane)
        self.assertNotIn("lead", state["panes"])
        self.assertFalse(team_launch.owned(cfg, "lead", pane))
        self.assertFalse(team_launch.stop_owned(cfg, "lead", pane))
        self.assertTrue(team_launch.owned(cfg, "one", cfg["members"]["one"]["pane"]))
        self.assertTrue(team_launch.owned(cfg, team_launch.LOOP, cfg["meta"]["loop_pane"]))
        with eng.data() as db:
            self.assertEqual(loop.value(db, "tmux"), window.server(cfg))
        return cfg, state

    def panes(self):
        return sorted(team_launch.panes(eng.team()))

    def refused(self, expected, call=None):
        prior = self.panes(), self.file.read_bytes(), team_launch.records()
        code, _, error = (call or (lambda: self.from_caller("--from", "lead")))()
        self.assertNotEqual(code, 0)
        self.assertIn(expected, error)
        self.assertEqual((self.panes(), self.file.read_bytes(), team_launch.records()), prior)
        self.assertFalse(self.calls())

    def test_adopts_an_unconfigured_lead_and_repeats_from_inside_and_outside(self):
        pane = self.caller()
        pid = self.tmux("display-message", "-pt", pane, "#{pane_pid}")
        cfg, state = self.started(pane)
        prior = self.panes()
        result = subprocess.run(self.command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.started(pane), (cfg, state))
        self.assertEqual((self.panes(), self.tmux("display-message", "-pt", pane, "#{pane_pid}")), (prior, pid))

    def test_adopts_the_configured_lead_without_a_launch_record(self):
        pane = self.caller()
        self.cfg["meta"]["lead_panes"] = {"lead": pane}
        self.file.write_text(json.dumps(self.cfg))
        self.started(pane)

    def test_an_actual_caller_without_an_explicit_lead_does_not_adopt(self):
        pane = self.caller()
        code, _, error = self.from_caller()
        self.assertEqual(code, 0, error)
        self.ready(2)
        cfg = eng.team()
        lead = cfg["meta"]["lead_panes"]["lead"]
        self.assertNotEqual(lead, pane)
        self.assertNotIn("borrowed", team_launch.records())
        self.assertTrue(team_launch.owned(cfg, "lead", lead))

    def test_detached_hints_do_not_adopt_a_pane(self):
        pane = self.caller()
        address = self.tmux("display-message", "-pt", pane, "#{socket_path},#{pid},#{session_id}").strip().replace("$", "")

        def detached():
            result = subprocess.run([*self.command, "--from", "lead"], capture_output=True, text=True, timeout=20,
                                    env={**os.environ, "TMUX": address, "TMUX_PANE": pane})
            return result.returncode, result.stdout, result.stderr

        self.refused("did not come from the tmux caller pane", detached)

    def test_refuses_a_conflicting_configured_lead_and_a_split_caller_window(self):
        pane = self.caller()
        spare = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "work:", "cat").strip()
        self.cfg["meta"]["lead_panes"] = {"lead": spare}
        self.file.write_text(json.dumps(self.cfg))
        self.refused("conflicts with a configured pane")
        self.cfg["meta"]["lead_panes"] = {"lead": pane}
        self.file.write_text(json.dumps(self.cfg))
        self.tmux("split-window", "-d", "-t", pane, "cat")
        self.refused("unique live caller pane")

    def test_refuses_a_caller_from_a_different_team(self):
        self.caller(ENG_DIR=str(self.root / "other-team"))
        self.refused("different team")

    def test_refuses_a_caller_with_a_member_identity(self):
        self.caller(ENG_MEMBER="one")
        self.refused("member identity")

    def test_a_stale_pin_keeps_the_verified_launches_already_on_the_current_server(self):
        pane = self.caller()
        before = self.started(pane)
        prior = self.panes()
        with eng.data() as db:
            loop.value(db, "tmux", ["1", "1"])
        self.assertEqual(self.started(pane), before)
        self.assertEqual(self.panes(), prior)

    def test_start_from_the_borrowed_lead_reuses_the_members_returned_shell(self):
        lead = self.caller()
        cfg, before = self.started(lead)
        member = before["panes"]["one"]
        pane, parent = member["pane"], member["shell"]
        self.tmux("send-keys", "-t", pane, "C-c")
        self.until(lambda: team_launch.shell.foreground(parent["pid"], alone=True) == parent["pid"])
        self.assertFalse(team_launch.owned(cfg, "one", pane))

        duplicate = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "work:", "-n", "worker", "cat").strip()
        code, _, error = self.from_caller("--from", "lead")
        self.assertNotEqual(code, 0)
        self.assertIn("window worker already exists", error)
        self.assertEqual(team_launch.records(), before)
        self.ready(1)
        self.tmux("kill-pane", "-t", duplicate)

        current, after = self.started(lead, calls=2)
        relaunched = after["panes"]["one"]
        self.assertEqual(current, cfg)
        self.assertEqual(after["borrowed"], before["borrowed"])
        self.assertEqual(after["panes"][team_launch.LOOP], before["panes"][team_launch.LOOP])
        self.assertEqual((relaunched["pane"], relaunched["shell"]), (pane, parent))
        self.assertNotEqual(relaunched["pid"], member["pid"])
        self.assertEqual(*self.calls())

    def test_a_missing_borrowed_lead_is_replaced_without_claiming_the_old_pane(self):
        pane = self.caller()
        cfg, before = self.started(pane)
        self.tmux("kill-pane", "-t", pane)
        result = subprocess.run(self.command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.ready(2)
        current, state = eng.team(), team_launch.records()
        lead = current["meta"]["lead_panes"]["lead"]
        self.assertNotEqual(lead, pane)
        self.assertNotIn("lead", state.get("borrowed", {}))
        self.assertTrue(team_launch.owned(current, "lead", lead))
        self.assertEqual(state["panes"]["one"], before["panes"]["one"])
        self.assertEqual(current["meta"]["loop_pane"], cfg["meta"]["loop_pane"])

    def test_restart_reuses_numbers_without_reusing_their_roles(self):
        old_lead = self.caller()
        cfg, state = self.started(old_lead)
        old_member, old_loop = cfg["members"]["one"]["pane"], cfg["meta"]["loop_pane"]
        supervisor.request_stop(self.team)
        self.until(lambda: not team_start.supervised())
        self.tmux("kill-server")
        (self.root / "calls").unlink()
        reused = self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "work", "-n", "spare",
                           "-P", "-F", "#{pane_id}", "cat").strip()
        pane = self.caller(new=False)
        spare = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "work:", "cat").strip()
        self.assertEqual((reused, pane, spare), (old_lead, old_member, old_loop))
        prior = {p: self.tmux("display-message", "-pt", p, "#{pane_pid}") for p in (reused, pane, spare)}
        self.refused("recorded server", self.from_caller)
        current, fresh = self.started(pane)
        self.assertNotEqual(fresh["session"][:2], state["session"][:2])
        self.assertNotIn(current["members"]["one"]["pane"], prior)
        self.assertNotIn(current["meta"]["loop_pane"], prior)
        self.assertEqual({p: self.tmux("display-message", "-pt", p, "#{pane_pid}") for p in prior}, prior)
        self.assertEqual(self.started(pane), (current, fresh))
