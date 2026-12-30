"""A deliberate READY transition gives a finished task a new delivery."""
import json
from unittest.mock import patch

from agents.session_delivery import UNCERTAIN
from store import loop_notices
from test_eng import eng
import loop
import test_loop
import test_window


class Reopened(test_loop.Loop):
    def setUp(self):
        super().setUp()
        self.lines = []
        self.uncertain = False

        def type_line(cfg, pane, line, before_enter):
            before_enter()
            self.lines.append(line)
            return UNCERTAIN if self.uncertain else None

        for name, kwargs in (("window.server", {"return_value": ["123", "1"]}),
                             ("window.type_line", {"side_effect": type_line})):
            mocked = patch(name, **kwargs)
            mocked.start()
            self.addCleanup(mocked.stop)
        for who, member in eng.team()["members"].items():
            if who != "ada" and member.get("pane"):
                self.set(who, "busy")
        self.set("ada", ago=400, session="same")
        loop.mode("lead", "live")

    def finish_and_reopen(self, prior, result):
        self.gets("ada", prior)
        self.done("ada", prior, result)
        intervening = self.add(only=["ada"])
        self.gets("ada", intervening)
        self.done("ada", intervening)
        self.edit(prior, state="READY")
        self.assertEqual(self.task(prior)["state"], "READY")

    def test_red_reopen_wakes_once_in_the_same_idle_episode_despite_uncertainty(self):
        no = self.add(only=["ada"])
        self.round()
        self.assertEqual(self.lines, [loop.line("next", "ada")])
        self.finish_and_reopen(no, "RED")
        self.uncertain = True
        self.round()   # Same observation and clock as the first handout.
        self.assertEqual(self.lines, [loop.line("next", "ada")] * 2)
        self.edit(no, state="READY", title="Still the same run")
        self.round(40)
        self.set("ada", ago=400, session="same")
        self.round(40)
        self.assertEqual(self.lines, [loop.line("next", "ada")] * 2)
        self.assertEqual(self.task(no)["state"], "READY")

    def test_nogo_reopen_wakes_again_after_intervening_work(self):
        no = self.add(kind="look", only=["ada"])
        self.round()
        self.assertEqual(len(self.lines), 1)
        self.finish_and_reopen(no, "NOGO")
        self.set("ada", ago=300, session="same")
        self.round()
        self.assertEqual(len(self.lines), 2)
        self.round(600)
        self.assertEqual(len(self.lines), 2)
        self.finish_and_reopen(no, "NOGO")
        self.round()
        self.assertEqual(len(self.lines), 3)

    def test_planned_wake_from_the_previous_run_is_stale(self):
        no = self.add(only=["ada"])
        key = f"next ada old {no}"
        pending = loop.notice("ACT", key, "ada", no, "work fits", "", "next")
        with eng.data() as db:
            loop.keep(db, [pending], self.now)
        self.finish_and_reopen(no, "RED")
        cfg = loop.placed(eng.team())
        state = self.states[cfg["members"]["ada"]["pane"]]
        with eng.data() as db:
            loop.act(db, cfg, None, state, key)
            self.assertIsNone(loop_notices.typed_at(db, key))
        self.assertEqual(self.lines, [])
        self.round()
        self.assertEqual(len(self.lines), 1)

    def test_send_discards_an_old_job_and_invokes_the_new_wake_once(self):
        cfg = eng.team()
        cfg["members"]["ada"]["send"] = ["send"]
        eng.config("lead", json.dumps(cfg))
        no = self.add(only=["ada"])
        with patch("loop.run_send") as queued:
            self.round()
        queued.assert_called_once()
        job = queued.call_args.args[0]
        self.finish_and_reopen(no, "RED")
        placed = loop.placed(eng.team())
        state = self.states[placed["members"]["ada"]["pane"]]
        with eng.data() as db:
            self.assertEqual(loop.prepare_send(db, placed, state, job["key"]), (None, []))
        with patch("loop.invoke_send", return_value=(True, "received")) as invoke:
            loop.run_send(job, self.now)
            invoke.assert_not_called()
            self.round()
            self.round(600)
            invoke.assert_called_once_with(["send"], loop.line("next", "ada"), retry_busy=False)


class PrivateTmux(test_window.Windows):
    def test_reopened_task_gets_one_fresh_next_in_the_same_session(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(
            pane=self.window("ada", "-e", "CLAUDE_TOKENS=0")))
        self.live()
        no = self.add(only=["ada"])
        self.round(200)
        self.assertEqual(self.got(), [self.line("next")])
        self.gets("ada", no)
        self.done("ada", no, "RED")
        other = self.add(only=["ada"])
        self.gets("ada", other)
        self.done("ada", other)
        self.edit(no, state="READY")
        self.round(200)
        self.assertEqual(self.got(), [self.line("next")] * 2)
        self.round(400)
        self.assertEqual(self.got(), [self.line("next")] * 2)
