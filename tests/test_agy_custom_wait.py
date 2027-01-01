"""agy members with their own state command: /compact in a declared wait, on time or late, and the wake at its end."""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from test_eng import ROOT, eng
from domain.idle_cache import compact_gap
from engine import wait_compact
from store.state import read, value
import loop
import shuffle
import test_agy_members as panes
from test_wait_compact_flow import COMPACT, MIN, Waits

ALL = dict(agent="agy", manage_context=True)


class Custom(Waits):
    """The state command gives no session and no start of the idle time. The sender is recorded."""
    def setUp(self):
        super().setUp()
        self.sent, self.result = [], (True, "sent")
        self.pane = eng.team()["members"]["ben"]["pane"]
        self.carriers[self.pane] = {"ben"}

        def send(command, text, **kw):
            self.sent.append((command[0], text))
            return self.result
        for name, fake in (("loop.agy_state", lambda cfg, pane: self.states.get(pane)), ("loop.invoke_send", send)):
            p = patch(name, fake)
            p.start()
            self.addCleanup(p.stop)

    def settings(self, drop=(), **more):
        cfg = eng.team()
        member = cfg["members"]["ben"]
        member.update(dict(state=["probe"], send=["start"], answer_send=["answer"]), **more)
        for key in drop:
            member.pop(key, None)
        return eng.config("lead", json.dumps(cfg))

    def shows(self, state="idle", **more):
        self.states[self.pane] = dict(dict(state=state, since=None, used=250000, quota=90.0), **more)

    def wait(self, *flags):
        self.task_id, self.log = self.until_log("ben", *flags)
        self.shows()

    def go(self, seconds, step=15):
        for _ in range(int(seconds / step)):
            self.round(step)

    def count(self): return [text for _, text in self.sent].count(COMPACT)
    def wakes(self): return [text for _, text in self.sent if " next --dir " in text]

    def rotation(self):
        with eng.data() as db:
            return (read(db, "idle_rotation") or {}).get("ben") or {}

    def ends(self):
        """The log matches. The member gets its one wake and no compact."""
        before = self.count()
        self.log.write_text("finished\n")
        self.go(2 * MIN)
        self.assertEqual((len(self.wakes()), self.count()), (1, before))
        self.assertEqual(self.task(self.task_id)["state"], "RUNNING")

    def shown(self):
        return " ".join(eng.screen(eng.status()).split())


class Compaction(Custom):
    def test_at_three_minutes_once_and_the_end_still_wakes(self):
        self.settings(**ALL)
        self.wait()
        self.round()
        self.cross(3 * MIN, "ben", self.count)
        self.assertEqual(self.sent, [("answer", COMPACT)])
        self.shows("busy")
        self.round(30)
        self.shows(used=20000)
        self.go(30 * MIN, 60)
        self.assertEqual(self.sent, [("answer", COMPACT)])
        self.ends()

    def test_late_when_the_first_time_was_missed(self):
        self.settings(**ALL)
        self.wait()
        self.shows("busy")              # a redraw hides the idle screen until the cache is gone
        self.round()
        self.shows(draft=True)
        self.go(20 * MIN, 60)
        self.assertEqual(self.sent, [])
        self.shows()
        self.round()
        self.go(20 * MIN, 60)
        self.assertEqual(self.sent, [("answer", COMPACT)])
        self.ends()

    def test_a_question_and_a_timed_wait_too(self):
        self.settings(**ALL)
        for line in ("which format?", f"WAIT {self.at(120 * MIN)} a build"):
            with self.subTest(line=line):
                self.sent.clear()
                task = self.question("ben", line=line)
                self.shows(draft=True)
                self.go(10 * MIN, 60)
                self.shows()
                self.go(5 * MIN, 60)
                self.assertEqual(self.count(), 1)
                self.edit(task, state="DROPPED")

    def test_an_observed_expiry_does_not_stop_a_late_one(self):
        self.settings(**ALL)
        self.wait()
        self.shows(draft=True)
        self.go(10 * MIN, 60)
        self.shows(cache_ends=self.now - MIN)
        self.go(MIN)
        self.assertEqual(self.count(), 1)

    def test_what_keeps_it_back(self):
        self.settings(**ALL)
        self.wait()
        self.shows(draft=True)
        self.go(10 * MIN, 60)
        for unsafe in (dict(state="busy"), dict(draft=True), dict(dialog=True), dict(copy_mode=True), dict(state="shell"),
                       dict(timer_end=self.now + 9000), dict(quota=0.0), dict(used=0), dict(used=0, context_unknown=True)):
            with self.subTest(unsafe=unsafe):
                self.shows(**unsafe)
                self.go(MIN)
                self.assertEqual(self.sent, [])
        eng.out("lead", "ben", "away")
        self.shows()
        self.go(MIN)
        self.assertEqual(self.sent, [])
        self.back()
        self.go(2 * MIN)
        self.assertEqual(self.count(), 1)

    def back(self):
        cfg = eng.team()
        cfg["members"]["ben"].pop("out")
        eng.write(cfg)

    def test_no_compact_is_kept_and_status_says_so(self):
        self.settings(**ALL)
        self.wait("--no-compact")
        self.go(20 * MIN, 60)
        self.assertEqual(self.sent, [])
        self.assertIn("It asked for no compact during this wait", self.shown())
        self.shows(cache_ends=self.now + 20 * MIN)      # a save stays possible and shown
        self.round()
        self.assertRegex(self.shown(), "To save it while warm: .* ben It asked for no compact during this wait")
        self.ends()

    def test_uncertain_or_refused_is_not_tried_again(self):
        self.settings(**ALL)
        self.result = (False, "could not send Enter")
        self.wait()
        self.go(60 * MIN, 60)
        self.assertEqual(self.sent, [("answer", COMPACT)])
        self.result = (True, "sent")
        self.ends()

    def test_a_matched_log_goes_before_a_late_compact(self):
        self.settings(**ALL)
        self.wait()
        self.shows(draft=True)
        self.go(10 * MIN, 60)
        self.log.write_text("finished\n")
        self.shows()
        self.go(5 * MIN)
        self.assertEqual((len(self.wakes()), self.count()), (1, 0))

    def test_a_log_that_matches_during_the_compact(self):
        self.settings(**ALL)
        self.wait()
        self.go(3 * MIN + 15)
        self.assertEqual(self.count(), 1)
        self.shows("busy")
        self.log.write_text("finished\n")
        self.go(MIN)
        self.assertEqual(self.wakes(), [])
        self.shows(used=20000)
        self.go(2 * MIN)
        self.assertEqual((len(self.wakes()), self.count()), (1, 1))

    def test_a_known_fresh_session_gets_none(self):
        self.settings(**ALL)
        self.wait()
        with patch("engine.wait_compact.fresh", return_value=True):
            self.go(10 * MIN, 60)
        self.assertEqual(self.sent, [])

    def test_undeclared_idle_time_gets_no_late_compact(self):
        self.settings(**ALL)
        task = self.working("ben")
        self.shows("waiting")
        self.round()
        self.shows("waiting")
        self.go(10 * MIN, 60)
        self.shows()
        self.go(3 * MIN)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_the_other_assistants_get_no_late_compact(self):
        with patch("loop.codex_state", lambda cfg, pane: self.states.get(pane)):
            self.settings(agent="codex", manage_context=True)
            self.wait()
            self.shows(draft=True)
            self.go(40 * MIN, 60)
            self.shows()
            self.go(10 * MIN, 60)
        self.assertEqual(self.count(), 0)


class Settings(Custom):
    def test_enabled_in_the_middle_of_a_wait(self):
        self.settings()
        self.wait()
        self.go(20 * MIN, 60)
        self.assertEqual(self.sent, [])
        self.settings(**ALL)
        self.go(5 * MIN)
        self.assertEqual(self.sent, [("answer", COMPACT)])
        self.assertNotEqual(self.rotation().get("phase"), "blocked")
        self.ends()

    def test_managed_without_agent_keeps_the_wait_and_its_end(self):
        self.assertIn("NOTE: AEM can't compact ben during its waits: it needs agent", self.settings(manage_context=True))
        self.wait()
        self.go(90 * MIN, 60)
        self.assertEqual((self.sent, self.rotation().get("phase")), ([], None))
        self.assertIn("AEM can't compact it during this wait: it needs agent", self.shown())
        self.ends()

    def blocked(self):
        with eng.data() as db:
            value(db, "idle_rotation", {"ben": dict(phase="blocked", at=self.now, session=None, pane=self.pane,
                                                    key="idle-save ben 1 ", why=wait_compact.DEADLINE)})

    def test_a_member_blocked_by_an_older_version_is_freed_in_its_wait(self):
        for more in (ALL, dict(manage_context=True)):
            with self.subTest(more=more):
                self.settings(drop=("agent",), **{k: v for k, v in more.items() if k != "agent"})
                if "agent" in more:
                    self.settings(**more)
                self.wait()
                self.round()
                self.blocked()
                self.go(5 * MIN)
                self.assertNotEqual(self.rotation().get("phase"), "blocked")
                self.assertEqual(self.count(), int("agent" in more))
                self.ends()
                self.edit(self.task_id, state="DROPPED")
                self.sent.clear()

    def test_an_unverified_reset_stays_blocked(self):
        self.settings(**ALL)
        self.wait()
        self.round()
        self.blocked()
        with eng.data() as db:
            value(db, "idle_rotation", {"ben": {**read(db, "idle_rotation")["ben"], "why": "the context reset could not be verified"}})
        self.go(5 * MIN)
        self.assertEqual((self.rotation().get("phase"), self.sent), ("blocked", []))

    def test_a_deadline_without_a_wait_still_blocks(self):
        self.settings(**ALL)
        self.working("ben")
        self.shows()
        self.go(90 * MIN, 60)
        self.assertEqual((self.count(), self.rotation()["phase"]), (0, "blocked"))

    def test_status_names_the_missing_settings(self):
        self.settings(agent="agy")
        self.wait()
        self.go(10 * MIN, 60)
        self.assertIn("AEM can't compact it during this wait: it needs manage_context.", self.shown())
        self.settings(**ALL)
        self.go(MIN)
        self.assertNotIn("can't compact", self.shown())

    def test_the_gap_and_its_note(self):
        full = dict(state=["x"], send=["x"], answer_send=["x"], manage_context=True)
        for member, gap in ((dict(full, agent="agy"), None), (full, 'it needs agent (such as "agy")'), ({}, None),
                            (dict(agent="agy"), "it needs manage_context, send, answer_send"), (dict(full, agent="claude"), None),
                            (dict(send=["x"]), 'it needs agent (such as "agy"), manage_context, answer_send'), (dict(full, remote={}), None)):
            with self.subTest(member=member):
                self.assertEqual(compact_gap(member), gap)
        self.assertNotIn("NOTE", self.settings(**ALL))
        cfg = eng.team()
        del cfg["members"]["ben"]["agent"]
        for change in (shuffle.plan, shuffle.apply):
            self.assertIn("NOTE: AEM can't compact ben", change("lead", json.dumps(cfg)))


class Pane(panes.AgyTmux):
    """The documented settings: the real sender, a real state command, and an agy stand-in in private tmux."""
    locals().update({name: None for name in dir(panes.AgyTmux) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.pane, self.got = self.create_agy(env=True)
        self.sender = [sys.executable, str(Path(ROOT, "eng", "type_line.py")), "--dir", self.team, "--from", "ben", "--prompt", ">"]
        self.member = dict(pane=self.pane, state=[sys.executable, "-c", "print('idle 250000 90')"], send=self.sender, answer_send=self.sender)
        self.settings(lambda cfg: cfg["members"]["ben"].update(self.member))
        self.job = self.add(only=["ben"])
        self.gets("ben", self.job)
        self.log = Path(self.dir, "job.log")
        self.log.write_text("")
        eng.main(["until", str(self.job), "--file", str(self.log), "--match", "finished",
                  "--by", time.strftime("%H:%M", time.localtime(time.time() + 3 * 3600)), "--from", "ben"])
        self.live()

    def test_the_documented_settings_compact_the_pane(self):
        self.settings(lambda cfg: cfg["members"]["ben"].update(ALL))
        self.round()
        self.assertFalse(self.got.exists())
        self.round(181)
        self.until(self.got.exists)
        self.assertEqual(self.got.read_text(), COMPACT + "\n")

    def test_enabled_after_the_cache_is_gone(self):
        self.round()
        self.round(1200)
        self.assertFalse(self.got.exists())
        self.settings(lambda cfg: cfg["members"]["ben"].update(ALL))
        self.round(15)
        self.round(15)
        self.until(self.got.exists)
        self.assertEqual(self.got.read_text(), COMPACT + "\n")


if __name__ == "__main__":
    unittest.main()
