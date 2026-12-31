"""A waiting member is compacted once, at three quarters of its cache time: real CLI, real rounds, simulated time."""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_eng import ROOT, eng
from test_ctx import FakeLive
import loop

MIN = 60
CLAUDE = 45 * MIN
COMPACT = "/compact"
# A round in a new interpreter: nothing of the loop survives but what it stored.
RESTARTED = """
import json, sys
from unittest import mock
sys.path.insert(0, sys.argv[1])
import eng, loop
now, states, server = json.loads(sys.argv[2])
typed = []
def type_line(cfg, pane, text, before_enter=None):
    before_enter and before_enter()
    typed.append([pane, text])
with mock.patch("loop.look", lambda member, seat: states.get(member["pane"])), \\
     mock.patch("loop.signs", return_value=({}, {})), mock.patch("window.server", lambda cfg: server), \\
     mock.patch("window.seats", lambda cfg: lambda pid: (None, 0)), mock.patch("window.type_line", type_line), \\
     mock.patch("time.time", lambda: now), mock.patch("time.monotonic", lambda: now):
    loop.one_round()
print(json.dumps(typed))
"""


class Waits(FakeLive):
    def setUp(self):
        super().setUp()
        self.carriers = {}
        fake = patch("loop.signs", lambda *a: ({}, self.carriers))
        fake.start()
        self.addCleanup(fake.stop)

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            eng.main([str(a) for a in args])
        return out.getvalue()

    def working(self, who="ada"):
        task = self.add(only=[who])
        self.gets(who, task)
        return task

    def idle(self, who="ada", state="idle", **more):
        more = {"used": 120000, "user_prompt": True, **more}
        self.set(who, state, **more)

    def question(self, who="ada", *flags, line="which format?"):
        task = self.working(who)
        self.cli("report", task, "QUESTION", line, "--from", who, *flags)
        self.idle(who)
        return task

    def at(self, seconds):
        return time.strftime("%H:%M", time.localtime(self.now + seconds))

    def until_log(self, who="ada", *flags):
        task = self.working(who)
        log = Path(self.dir, who + ".log")
        log.write_text("")
        self.cli("until", task, "--file", log, "--match", "finished", "--by", self.at(180 * MIN), "--from", who, *flags)
        self.idle(who)
        return task, log

    def compacts(self, who="ada"):
        return self.typed_to(who).count(COMPACT)

    def cross(self, threshold, who="ada", count=None):
        """Nothing a second before the threshold, one compact at it."""
        count = count or (lambda: self.compacts(who))
        self.round(threshold - 1)
        self.assertEqual(count(), 0, "compacted before the threshold")
        self.round(1)
        self.assertEqual(count(), 1, "not compacted at the threshold")


class Native(Waits):
    def test_a_question_is_compacted_once_at_the_threshold(self):
        self.question()
        self.cross(CLAUDE)
        for later in (15, MIN, 5 * MIN):
            self.round(later)
        self.assertEqual(self.compacts(), 1)

    def test_a_timed_wait_and_a_log_wait_are_compacted(self):
        for who, wait in (("ada", lambda: self.question("ada", line=f"WAIT {self.at(180 * MIN)} a build")),
                          ("ben", lambda: self.until_log("ben"))):
            with self.subTest(who=who):
                wait()
                self.cross(CLAUDE, who)

    def test_the_groups_cache_time_and_an_earlier_observed_end_count(self):
        self.set_cache({"red": 20})
        self.question()
        self.cross(15 * MIN)
        self.question("ben")
        self.idle("ben", cache_ends=self.now + 8 * MIN)
        self.cross(6 * MIN, "ben")

    def set_cache(self, minutes):
        cfg = eng.team()
        cfg.setdefault("limits", {})["cache_minutes"] = minutes
        eng.config("lead", json.dumps(cfg))

    def test_observed_wait_compacts_once_despite_its_own_busy_cycle(self):
        task = self.working()
        self.idle(state="waiting")
        self.round()
        self.round(CLAUDE)
        self.assertEqual(self.compacts(), 0)
        self.idle()
        self.round(1)
        self.assertEqual(self.compacts(), 1)
        self.idle(state="busy")
        self.round(30)
        self.idle(used=20000, cache_ends=self.now + 60 * MIN)
        self.round(30)
        self.round(CLAUDE)
        self.assertEqual(self.compacts(), 1)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_ordinary_pause_on_a_running_task_is_not_a_wait(self):
        task = self.working()
        self.idle()
        self.round()
        self.round(CLAUDE)
        self.assertEqual(self.compacts(), 0)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_the_compact_itself_and_a_restart_do_not_repeat_it(self):
        task = self.question()
        self.cross(CLAUDE)
        self.idle(state="busy")                     # the compact runs
        self.round(30)
        self.idle(used=20000, cache_ends=self.now + 60 * MIN)
        self.round(30)
        self.assertEqual(self.compacts(), 1)
        self.assertEqual(self.task(task)["state"], "WAITS")
        for later in (MIN, 46 * MIN):
            self.now += later
            self.assertNotIn(COMPACT, [text for _, text in self.restarted_round()])

    def test_a_restart_before_the_threshold_keeps_the_wait(self):
        self.question()
        self.now += CLAUDE - 1
        self.assertNotIn(COMPACT, [text for _, text in self.restarted_round()])
        self.now += 1
        self.assertEqual([text for _, text in self.restarted_round()].count(COMPACT), 1)
        self.round(15)
        self.assertEqual(self.compacts(), 0, "the next process sent it again")

    def restarted_round(self):
        out = subprocess.run([sys.executable, "-c", RESTARTED, os.path.join(ROOT, "eng"),
                              json.dumps([self.now, self.states, self.fake_server])],
                             capture_output=True, text=True, timeout=30, check=True).stdout
        return json.loads(out.splitlines()[-1])


class Excluded(Waits):
    def test_opting_out_covers_only_that_members_current_wait(self):
        first = self.question("ada", "--no-compact")
        self.until_log("ben")
        self.round(CLAUDE)
        self.assertEqual((self.compacts("ada"), self.compacts("ben")), (0, 1))
        self.cli("answer", first, "json", "--from", "lead")
        self.idle(state="busy")
        self.round(15)
        self.gets("ada", first)
        self.cli("report", first, "QUESTION", "which schema?", "--from", "ada")
        self.idle()
        self.cross(CLAUDE)

    def test_a_log_wait_can_opt_out(self):
        self.until_log("ada", "--no-compact")
        self.round(CLAUDE)
        self.assertEqual(self.compacts(), 0)

    def test_a_free_member_is_never_compacted(self):
        self.idle()
        for later in (CLAUDE, MIN, 14 * MIN):
            self.round(later)
        self.assertEqual(self.compacts(), 0)

    def test_nothing_is_sent_into_a_session_that_is_not_safely_idle(self):
        unsafe = {"busy": dict(state="busy"), "dialog": dict(state="waiting"), "draft": dict(draft=True),
                  "fresh": dict(user_prompt=False, used=0), "no quota": dict(quota=0)}
        for name, state in unsafe.items():
            with self.subTest(name):
                self.new_case(name)
                self.question()
                self.idle(**state)
                self.round(CLAUDE)
                self.assertEqual(self.compacts(), 0)

    def new_case(self, name):
        self.team = self.new_team("case-" + name.replace(" ", "-"))
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)
            loop.value(db, "mode", "live")
        self.typed.clear()
        self.states.clear()

    def test_an_answered_wait_is_over(self):
        task = self.question()
        self.round(CLAUDE - MIN)
        self.cli("answer", task, "json", "--from", "lead")
        self.round(MIN)
        self.round(MIN)
        self.assertEqual(self.compacts(), 0)

    def test_a_matched_log_wait_is_over(self):
        _, log = self.until_log()
        self.round(CLAUDE - MIN)
        log.write_text("finished\n")
        self.round(MIN)
        self.round(MIN)
        self.assertEqual(self.compacts(), 0)

    def test_an_expired_cache_is_left_alone(self):
        self.question()
        self.round(61 * MIN)
        self.assertEqual(self.compacts(), 0)


class Managed(Waits):
    """Codex and agy get the same fixed line through their own answer command."""

    def manage(self, agent):
        self.sent = Path(self.dir, agent + ".sent")
        record = [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.stdin.read())",
                  str(self.sent), "{pane}"]
        cfg = eng.team()
        cfg["members"]["ben"].update(agent=agent, manage_context=True, send=record, answer_send=record)
        eng.config("lead", json.dumps(cfg))
        self.carriers[eng.team()["members"]["ben"]["pane"]] = {"ben"}

        probe = patch(f"loop.{agent}_state", lambda cfg, pane: self.states.get(pane))     # read again before a send
        probe.start()
        self.addCleanup(probe.stop)

    def delivered(self):
        return self.sent.read_text().splitlines().count(COMPACT) if self.sent.exists() else 0

    def run_agent(self, agent, threshold):
        self.manage(agent)
        self.question("ben")
        self.idle("ben", agent=agent)
        self.cross(threshold, "ben", self.delivered)
        self.round(15)
        self.assertEqual(self.delivered(), 1)
        self.assertEqual(self.compacts("ben"), 0, "a managed member got typed into its pane")

    def ordinary_pause(self, agent, threshold):
        self.manage(agent)
        task = self.working("ben")
        self.idle("ben", agent=agent)
        self.round()
        self.round(threshold)
        self.assertEqual(self.delivered(), 0)
        self.assertEqual(self.compacts("ben"), 0)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_codex_ordinary_pause(self):
        self.ordinary_pause("codex", 22 * MIN + 30)

    def test_agy_ordinary_pause(self):
        self.ordinary_pause("agy", 3 * MIN)

    def test_codex_at_22_and_a_half_minutes(self):
        self.run_agent("codex", 22 * MIN + 30)

    def test_agy_at_three_minutes(self):
        self.run_agent("agy", 3 * MIN)


if __name__ == "__main__":
    unittest.main()
