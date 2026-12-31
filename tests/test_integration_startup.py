"""A supervised live loop repeats the lead's assistant setup once. Setup and restarts are fakes, the home is temporary."""
import io as text_io
import os
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch
import unittest

from test_eng import Case, eng
from engine import integration, loop_runtime
from engine.supervisor import same_lock, team_lock
from store.state import read, value
import loop


class Startup(Case):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        os.environ.update(HOME=self.dir, CODEX_HOME=os.path.join(self.dir, "codex"))
        self.setup_team(one={}, two={"agent": "codex"})
        self.states = dict.fromkeys(("claude", "codex", "agy"), "ready")
        self.calls, self.restarts, self.trace, self.broken, self.answer = [], [], [], set(), "restarted"
        self.io = integration.IntegrationIO(
            eng.team, eng.data, eng.folder, lambda cfg: cfg, lambda: {"panes": dict(self.panes)},
            lambda cfg, who, pane: True, self.restart, self.configure, lambda *a: "none", lambda file: [], lambda pid: True)
        self.real = eng._integration
        made = patch.object(eng, "_integration", lambda: self.io)
        made.start()
        self.addCleanup(made.stop)
        self.mode("live")

    def setup_team(self, **members):
        cfg = eng.team()
        cfg["meta"]["lead"] = ["lead", "other"]
        cfg["members"] = {i: dict(name=i + "-name", levels=["low"], group="workers", pane=f"%{n}", **more)
                          for n, (i, more) in enumerate(members.items(), 1)}
        eng.write(cfg)
        self.panes = {i: dict(pane=m["pane"], pid=n) for n, (i, m) in enumerate(cfg["members"].items(), 100)}

    def configure(self, agent, apply, restore):
        self.calls.append((agent, apply, restore))
        if agent in self.broken:
            raise ValueError("the settings conflict")
        if apply:
            self.states[agent] = "absent" if restore else "ready"
            return "changed", 1.0
        return self.states[agent], 1.0

    def restart(self, who):
        self.restarts.append(who)
        if self.answer == "restarted":
            self.panes[who] = dict(self.panes[who], pid=self.panes[who]["pid"] + 1000)
        return self.answer

    def mode(self, mode):
        with eng.data() as db:
            value(db, "mode", mode)

    def saved(self, name=integration.OPTED):
        with eng.data() as db:
            return read(db, name)

    def notices(self):
        with eng.data() as db:
            return [(r["mark"], r["text"]) for r in db.execute("SELECT mark, text FROM notice ORDER BY id")]

    def lead(self, *options):
        return eng.main(["team", "integrate", *options, "--from", "lead"])

    def opt_in(self):
        with redirect_stdout(text_io.StringIO()):
            self.lead("--apply")
        self.calls.clear()
        self.restarts.clear()

    def start(self, recovery=None):
        """The real engine entry with its lock. Only the endless rounds and the signal handler are replaced."""
        self.trace.clear()
        reader, writer = os.pipe()
        out = text_io.StringIO()
        with team_lock(self.team) as lock, os.fdopen(reader, "rb") as beats, redirect_stdout(out), \
                patch.object(loop_runtime.signal, "signal"), \
                patch("loop.run", lambda *, lock, progress: self.trace.append((same_lock(self.team, lock.fileno()), len(self.calls)))):
            loop.engine_child(os.dup(lock.fileno()), writer, recovery)
            self.beats = beats.read()
        self.assertEqual(len(self.trace), 1, "the loop must start")
        return out.getvalue()

    def untouched(self):
        self.start()
        self.assertEqual((self.calls, self.restarts, self.notices()), ([], [], []))

    def test_nothing_without_opt_in(self):
        self.states["claude"] = "change"
        self.untouched()
        self.assertIsNone(self.saved())
        self.assertFalse(os.path.exists(os.path.join(self.team, "integrate.lock")))

    def test_only_a_successful_apply_opts_in(self):
        with redirect_stdout(text_io.StringIO()):
            self.lead()
        self.assertIsNone(self.saved())
        self.broken = {"codex"}
        with self.assertRaises(SystemExit):
            self.lead("--apply")
        self.assertIsNone(self.saved())
        self.broken = set()
        self.opt_in()
        self.assertEqual((self.saved()["lead"], self.saved()["agents"]), ("lead", ["claude", "codex"]))

    def test_missing_setup_comes_back_before_the_first_round(self):
        self.opt_in()
        self.states["claude"] = "change"
        self.start()
        self.assertEqual(self.calls, [("claude", False, False), ("claude", True, False), ("codex", False, False)])
        self.assertEqual((self.restarts, self.trace), (["one"], [(True, 3)]))
        self.assertEqual(self.notices(), [])
        self.assertIn(b".", self.beats)
        with open(os.path.join(self.team, "loop.log")) as f:
            self.assertIn("one-name (one): restarted", f.read())
        self.start()
        self.assertEqual(self.restarts, ["one"])

    def test_pending_restart_is_tried_again(self):
        self.states["claude"], self.answer = "change", "deferred: it is busy"
        self.opt_in()
        self.start()
        self.assertEqual((self.restarts, set(self.saved(integration.PENDING))), (["one"], {"one"}))
        (mark, text), = self.notices()
        self.assertEqual(mark, "LATER")
        self.assertIn("one-name (one): deferred: it is busy", text)
        self.answer = "restarted"
        self.start()
        self.assertEqual((self.restarts, self.saved(integration.PENDING)), (["one", "one"], {}))
        self.assertEqual(len(self.notices()), 1)
        self.assertNotIn(True, [apply for _, apply, _ in self.calls])

    def test_dry_and_off_touch_nothing(self):
        self.opt_in()
        for mode in ("dry", "off"):
            with self.subTest(mode=mode):
                self.mode(mode)
                self.untouched()

    def test_mode_and_opt_in_are_read_again_under_the_lock(self):
        self.opt_in()
        alone = integration._alone

        def ended(*args):
            with eng.data() as db:
                integration.discard(db, integration.OPTED)
            return alone(*args)

        with patch.object(integration, "_alone", ended):
            self.untouched()

    def test_another_place_or_lead_touches_nothing(self):
        self.opt_in()
        place = self.saved()["place"]
        self.assertEqual(place["checkout"], os.path.dirname(os.path.dirname(os.path.abspath(eng.__file__))))
        for key in place:
            with self.subTest(key=key):
                with patch.object(integration, "_place", return_value={**place, key: "another"}):
                    self.untouched()
        for name in ("HOME", "CODEX_HOME"):
            with self.subTest(name=name), patch.dict(os.environ, {name: os.path.join(self.dir, "other")}):
                self.untouched()
        with patch.object(integration.os, "getuid", return_value=-1):
            self.untouched()
        cfg = eng.team()
        cfg["meta"]["lead"] = ["other"]
        eng.write(cfg)
        self.untouched()

    def test_a_new_kind_of_assistant_waits_for_the_lead(self):
        self.opt_in()
        self.setup_team(one={}, three={"agent": "agy"})
        self.states = dict.fromkeys(self.states, "change")
        self.start()
        self.assertEqual({agent for agent, _, _ in self.calls}, {"claude"})
        self.assertEqual(self.restarts, ["one"])

    def test_restore_ends_it_even_when_refused(self):
        self.opt_in()
        with redirect_stdout(text_io.StringIO()):
            self.lead("--restore")
        self.assertIsNotNone(self.saved())
        self.broken = {"claude"}
        with self.assertRaises(SystemExit):
            self.lead("--restore", "--apply")
        self.assertIsNone(self.saved())
        self.calls.clear()
        self.untouched()

    def test_successful_restore_ends_it(self):
        self.opt_in()
        with redirect_stdout(text_io.StringIO()):
            self.lead("--restore", "--apply")
        self.assertIsNone(self.saved())

    def test_restore_that_crashes_has_ended_it(self):
        self.opt_in()
        with patch.object(integration.Integration, "agents", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            integration.run(self.io, "lead", True, True)
        self.assertIsNone(self.saved())

    def test_failures_reach_the_lead_and_the_loop_starts(self):
        self.opt_in()
        self.broken = {"claude"}
        self.start()
        (mark, text), = self.notices()
        self.assertEqual(mark, "NOW")
        self.assertIn("claude: refused, the settings conflict", text)
        self.assertNotIn("codex", text)
        self.io = replace(self.io, records=lambda: 1 / 0)
        self.start()
        self.assertIn("ZeroDivisionError", self.notices()[1][1])
        with integration._alone(self.team, True):
            self.start()
        self.assertIn("another aem team integrate is running", self.notices()[2][1])

    def test_a_failure_that_cannot_be_kept_does_not_stop_the_loop(self):
        self.opt_in()
        self.broken = {"claude"}
        with patch.object(loop, "keep", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.start())

    def test_not_after_an_engine_failure(self):
        self.opt_in()
        self.start(("sample", "engine heartbeat stalled"))
        self.assertEqual(self.calls, [])

    def test_real_wiring_uses_the_lead_operation(self):
        with patch.object(eng, "_integration", self.real):
            made = loop._source.integration()
        self.assertIsInstance(made, integration.IntegrationIO)
        with patch.object(eng.team_resize, "restart_integration", return_value="restarted", create=True) as restart:
            self.assertEqual(made.restart("one"), "restarted")
        restart.assert_called_once_with("one")


if __name__ == "__main__":
    unittest.main()
