"""1161: eng wakes a lead that doesn't listen, dashboard red indicator, and side-task context-clear repair."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop
import dash, loop, window

MIN = 60


class WakeLead(Loop):
    def setUp(self):
        super().setUp()
        self.lead_pane = "%99"
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": self.lead_pane}
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.value(db, "tmux", ["1234", "1000"])
        self.lead_state = dict(state="idle", since=self.now - 600, used=0, session="sess-lead", name="lead")
        self.typed = []

    def add_lead_notice(self, key, ago=6 * MIN, mark="NOW", text="something needs the lead", types=None, told=None):
        with eng.data() as db:
            db.execute(
                "INSERT INTO notice (at, mark, key, member, task, text, helper, types, told) VALUES (?,?,?,?,?,?,?,?,?)",
                (self.now - ago, mark, key, None, None, text, "lead", types, told),
            )

    def run_round(self, later=0, type_why=None, server=("1234", "1000")):
        self.now += later

        def fake_type(cfg, pane, text, before_enter=None, prompt=window.PROMPT):
            if type_why is not None:
                return type_why
            if before_enter:
                before_enter()
            self.typed.append((pane, text))
            return None

        with mock.patch("loop.claude", side_effect=lambda pane, seat: dict(self.lead_state) if pane == self.lead_pane else dict(state="gone", since=None, used=0)), \
             mock.patch("window.type_line", side_effect=fake_type), \
             mock.patch("window.server", return_value=list(server) if server else None), \
             mock.patch("window.seats", return_value=lambda pid: (None, 0)):
            loop.one_round()

    def test_wakes_lead_when_notice_older_than_5m_and_no_waiter(self):
        self.add_lead_notice("n1", ago=6 * MIN)
        self.add_lead_notice("n2", ago=2 * MIN)
        self.run_round()
        expected = f"eng: 2 notices wait, no eng wait is running. Run: {eng.command('wait', 'lead')}"
        self.assertEqual(self.typed, [(self.lead_pane, expected)])
        self.assertIn(expected, self.log())

    def test_rate_limited_to_once_every_10_minutes(self):
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(len(self.typed), 1)
        # 5 min and 9 min later: must not type again
        self.run_round(5 * MIN)
        self.run_round(4 * MIN)
        self.assertEqual(len(self.typed), 1)
        # At 10 min after first wake: types again
        self.run_round(1 * MIN)
        self.assertEqual(len(self.typed), 2)

    def test_stored_waiter_alone_is_not_proof_it_lives(self):
        with eng.data() as db:
            loop.value(db, "waiter", "stale-waiter-uuid")
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_dead_pid_in_waiter_live_is_recognized_as_dead(self):
        # Spawn and immediately finish a real process to obtain a guaranteed-dead PID.
        p = subprocess.Popen([sys.executable, "-c", ""])
        p.wait(timeout=5)
        with eng.data() as db:
            loop.value(db, "waiter", "dead-proc")
            loop.value(db, "waiter_live", {"id": "dead-proc", "pid": p.pid, "at": self.now - 2, "every": 5})
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_stale_heartbeat_in_waiter_live_is_recognized_as_dead(self):
        with eng.data() as db:
            loop.value(db, "waiter", "hung-proc")
            loop.value(db, "waiter_live", {"id": "hung-proc", "pid": os.getpid(), "at": self.now - 120, "every": 5})
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_live_waiter_blocks_waking_lead(self):
        with eng.data() as db:
            loop.value(db, "waiter", "live-proc")
            loop.value(db, "waiter_live", {"id": "live-proc", "pid": os.getpid(), "at": self.now - 2, "every": 5})
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_exited_eng_wait_clears_waiter_live(self):
        # Real loop.wait() returns when a notice is ready and must clear waiter_live on exit.
        self.add_lead_notice("n1", ago=6 * MIN)
        got = loop.wait("lead", hours=1, every=1)
        self.assertEqual(len(got), 1)
        with eng.data() as db:
            self.assertFalse(loop.waiter_alive(db, self.now))
        # Notice was not marked told() yet -> loop must wake lead
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_real_eng_wait_subprocess_alive_then_sigkill_detected(self):
        # Real producer test: launch actual `eng wait` subprocess, verify live, then SIGKILL it.
        p = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"), "wait", "--dir", self.team, "--from", "lead"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait(timeout=5)))
        end = time.monotonic() + 10
        alive = False
        while time.monotonic() < end:
            with eng.data() as db:
                if loop.waiter_alive(db, time.time()):
                    alive = True
                    break
            time.sleep(0.05)
        self.assertTrue(alive, "real eng wait did not register as alive")
        # SIGKILL skips finally: waiter_live remains in DB, but dead PID must be detected immediately.
        p.kill()
        p.wait(timeout=5)
        with eng.data() as db:
            self.assertFalse(loop.waiter_alive(db, time.time()))
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_no_wake_when_notice_under_5_minutes_old(self):
        self.add_lead_notice("n1", ago=4 * MIN + 50)
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_no_wake_for_told_or_act_or_young_later_notices(self):
        self.add_lead_notice("told1", ago=10 * MIN, told=self.now - 9 * MIN)
        self.add_lead_notice("act1", ago=10 * MIN, mark="ACT", types="next")
        self.add_lead_notice("later1", ago=10 * MIN, mark="LATER")
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_no_wake_in_dry_mode(self):
        with eng.data() as db:
            loop.value(db, "mode", "dry")
        self.add_lead_notice("n1", ago=10 * MIN)
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_no_wake_when_lead_panes_missing(self):
        cfg = eng.team()
        cfg["meta"].pop("lead_panes", None)
        eng.config("lead", json.dumps(cfg))
        self.add_lead_notice("n1", ago=10 * MIN)
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_no_wake_when_lead_pane_not_idle(self):
        self.add_lead_notice("n1", ago=10 * MIN)
        for st in ("busy", "waiting", "shell", "gone", "unknown", "unreadable"):
            with self.subTest(state=st):
                self.lead_state = dict(state=st, since=self.now - 600, used=0, session="sess-lead", name="lead")
                self.run_round()
                self.assertEqual(self.typed, [])

    def test_no_wake_when_lead_pane_holds_member_session(self):
        self.add_lead_notice("n1", ago=10 * MIN)
        self.lead_state = dict(state="idle", since=self.now - 600, used=0, session="sess-ada", name="ada")
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_no_wake_after_tmux_restart(self):
        self.add_lead_notice("n1", ago=10 * MIN)
        self.run_round(server=("9999", "2000"))
        self.assertEqual(self.typed, [])

    def test_no_wake_when_text_in_input_line_and_retries_once_empty(self):
        self.add_lead_notice("n1", ago=10 * MIN)
        # Real window.type_line with a prompt that has text being typed -> must NOT send keys or consume cooldown
        rule = "─" * 20
        typing_screen = f"{rule}\n❯ half typed text\n{rule}"
        sent = []

        def fake_tmux_typing(cfg, *words):
            if words[0] == "display-message":
                return "1 0"
            if words[0] == "capture-pane":
                return typing_screen
            if words[0] == "send-keys":
                sent.append(words)
                return ""
            return None

        with mock.patch("loop.claude", return_value=dict(self.lead_state)), \
             mock.patch("window.tmux", side_effect=fake_tmux_typing), \
             mock.patch("window.server", return_value=["1234", "1000"]), \
             mock.patch("window.seats", return_value=lambda pid: (None, 0)):
            loop.one_round()
        self.assertEqual(sent, [])
        # Cooldown was NOT consumed, so once input line is empty it wakes on the very next round
        self.run_round(1 * MIN)
        self.assertEqual(len(self.typed), 1)

    def test_no_wake_when_no_input_line_or_copy_mode(self):
        self.add_lead_notice("n1", ago=10 * MIN)
        sent = []

        def fake_tmux_scroll(cfg, *words):
            if words[0] == "display-message":
                return "1 1"  # pane_in_mode == 1 (scrolling)
            if words[0] == "capture-pane":
                return "─" * 20 + "\n❯ \n" + "─" * 20
            if words[0] == "send-keys":
                sent.append(words)
                return ""
            return None

        with mock.patch("loop.claude", return_value=dict(self.lead_state)), \
             mock.patch("window.tmux", side_effect=fake_tmux_scroll), \
             mock.patch("window.server", return_value=["1234", "1000"]), \
             mock.patch("window.seats", return_value=lambda pid: (None, 0)):
            loop.one_round()
        self.assertEqual(sent, [])


class DashboardLeadListening(Loop):
    def add_lead_notice(self, key, ago=6 * MIN):
        with eng.data() as db:
            db.execute(
                "INSERT INTO notice (at, mark, key, member, task, text, helper) VALUES (?,?,?,?,?,?,?)",
                (self.now - ago, "NOW", key, None, None, "lead needed", "lead"),
            )

    def test_dashboard_shows_red_when_lead_not_listening(self):
        self.add_lead_notice("n1", ago=6 * MIN)
        lines = dash.picture(dash.snapshot(), 120, 30, self.now)
        flat = "\n".join("".join(t for t, _ in row) for row in lines)
        self.assertIn("NEEDS THE LEAD", flat)
        self.assertIn("not listening", flat.lower())
        # Must be rendered in red
        red_texts = [t for row in lines for t, c in row if c == "red"]
        self.assertTrue(any("not listening" in t.lower() for t in red_texts), red_texts)

    def test_dashboard_hides_not_listening_when_waiter_is_alive(self):
        self.add_lead_notice("n1", ago=6 * MIN)
        with eng.data() as db:
            loop.value(db, "waiter", "live-1")
            loop.value(db, "waiter_live", {"id": "live-1", "pid": os.getpid(), "at": self.now - 2, "every": 5})
        lines = dash.picture(dash.snapshot(), 120, 30, self.now)
        flat = "\n".join("".join(t for t, _ in row) for row in lines)
        self.assertNotIn("not listening", flat.lower())

    def test_dashboard_shows_not_listening_when_waiter_is_dead(self):
        self.add_lead_notice("n1", ago=6 * MIN)
        with eng.data() as db:
            loop.value(db, "waiter", "old-only")
        lines = dash.picture(dash.snapshot(), 120, 30, self.now)
        flat = "\n".join("".join(t for t, _ in row) for row in lines)
        self.assertIn("not listening", flat.lower())


class SideTaskAfterClear(Loop):
    def setUp(self):
        super().setUp()
        self.typed = []
        self.fake_server = ["1234", "1000"]
        for target, new in (
            ("window.server", lambda cfg: self.fake_server),
            ("window.seats", lambda cfg: (lambda pid: (None, 0))),
            ("window.type_line", self._type_line),
        ):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.value(db, "tmux", self.fake_server)

    def _type_line(self, cfg, pane, text, before_enter=None, prompt=window.PROMPT):
        if before_enter:
            before_enter()
        self.typed.append((pane, text))
        return None

    def run_live(self, later=0):
        self.now += later
        loop.one_round()

    def test_member_with_running_side_task_not_shown_as_free_and_gets_task_back_after_clear(self):
        cfg = eng.team()
        cfg["members"]["ada"]["context"] = 150_000
        eng.config("lead", json.dumps(cfg))
        s = self.add("watch logs", side=True, only=["ada"])
        self.gets("ada", s)

        # Idle with running side task and high context -> save (must NOT be reported as free)
        self.now += loop.LEAD_QUIET + 10
        self.set("ada", "idle", 10 * MIN, used=160_000, session="sess-ada")
        with eng.data() as db:
            free, _ = loop.free_members_info(db, eng.team(), {"ada": self.states["%1"]}, self.now)
            self.assertEqual([f["who"] for f in free], [])
            self.assertNotIn("free", loop.plain(db, eng.team(), "ada", self.states["%1"], self.now))

        # Context limit triggers save -> handoff saved -> /clear
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada")])
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=self.now + 10, file=self.file, session="sess-ada")})
        self.now += 20
        self.set("ada", "idle", 5, used=165_000, asked=self.now - 15, session="sess-ada")
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada"), "/clear"])

        # After /clear: ada is idle with 0 context and still has running side task s.
        # Must NOT be shown as free, and loop must type `eng next` to give her task back!
        self.now += 150
        self.set("ada", "idle", 130, used=0, session="sess-ada-2")
        with eng.data() as db:
            free, _ = loop.free_members_info(db, eng.team(), {"ada": self.states["%1"]}, self.now)
            self.assertEqual([f["who"] for f in free], [])
            self.assertNotIn("free", loop.plain(db, eng.team(), "ada", self.states["%1"], self.now))
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada"), "/clear", loop.line("next", "ada")])

        # Running `eng next` gives her the running side task back (with cleared message & report command)
        out = eng.next_task("ada")
        self.assertIn("Your context was cleared", out)
        self.assertIn(f"Task {s} ", out)
        self.assertIn("Start now, don't ask first.", out)
        self.assertNotIn("NO TASK FITS", out)

    def test_running_side_task_still_allows_fitting_main_task(self):
        s = self.add("watch logs", side=True, only=["ada"])
        self.gets("ada", s)
        m = self.add("main work", only=["ada"])
        self.set("ada", "idle", 130, used=0, session="sess-ada")
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("next", "ada")])
        out = eng.next_task("ada")
        self.assertIn(f"Task {m} ", out)
        self.assertIn(f"Side task {s} ", out)


if __name__ == "__main__":
    unittest.main()
