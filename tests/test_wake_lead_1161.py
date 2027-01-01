"""1161 Part A: eng reaches the lead itself via LeadWake, dashboard status, thin-queue alert, and real tmux tests."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop
from test_window import Windows
import dash, lead_wake, loop, window

MIN = 60


class PartALeadWakeUnit(Loop):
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

    def add_lead_notice(self, key, ago=10, mark="NOW", text="something needs the lead", types=None, told=None):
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

    def test_rule1_types_notices_command_at_once_and_does_not_mark_told(self):
        self.add_lead_notice("n1", ago=10)
        self.run_round()
        expected = f"Run: {eng.command('notices', 'lead')}"
        self.assertEqual(self.typed, [(self.lead_pane, expected)])
        self.assertIn(expected, self.log())
        # Notice must NOT be marked told just because the line was typed.
        with eng.data() as db:
            told = eng.col(db, "SELECT told FROM notice WHERE key = 'n1'")[0]
        self.assertIsNone(told)

    def test_rule1_eng_notices_prints_waiting_marks_told_and_ends_at_once(self):
        self.add_lead_notice("n1", ago=10, text="task 1 needs decision")
        self.run_round()
        self.assertEqual(len(self.typed), 1)
        # Running `eng notices` prints the notice, marks it told, and resets tries.
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"), "notices", "--dir", self.team, "--from", "lead"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("task 1 needs decision", p.stdout)
        with eng.data() as db:
            self.assertIsNotNone(eng.col(db, "SELECT told FROM notice WHERE key = 'n1'")[0])
            self.assertEqual(lead_wake.LeadWake.status(db, self.now)["tries"], 0)
        # Second call prints nothing waiting and exits cleanly.
        p2 = subprocess.run(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"), "notices", "--dir", self.team, "--from", "lead"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("nothing waiting", p2.stdout)

    def test_rule1_live_eng_wait_gets_notices_and_nothing_is_typed(self):
        with eng.data() as db:
            loop.value(db, "waiter", "live-proc")
            loop.value(db, "waiter_live", {"id": "live-proc", "pid": os.getpid(), "at": self.now - 2, "every": 5})
        self.add_lead_notice("n1", ago=6 * MIN)
        self.run_round()
        self.assertEqual(self.typed, [])

    def test_rule1_dead_waiter_is_recognized(self):
        # Stored waiter alone is no proof it lives.
        with eng.data() as db:
            loop.value(db, "waiter", "stale-only")
        self.add_lead_notice("n1", ago=10)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_rule1_real_eng_wait_subprocess_alive_then_sigkill(self):
        p = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"), "wait", "--dir", self.team, "--from", "lead"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait(timeout=5)))
        end = time.monotonic() + 10
        alive = False
        while time.monotonic() < end:
            with eng.data() as db:
                if lead_wake.LeadWake.waiter_alive(db, time.time()):
                    alive = True
                    break
            time.sleep(0.05)
        self.assertTrue(alive, "real eng wait did not register as alive")
        p.kill()
        p.wait(timeout=5)
        with eng.data() as db:
            self.assertFalse(lead_wake.LeadWake.waiter_alive(db, time.time()))
        self.add_lead_notice("n1", ago=10)
        self.run_round()
        self.assertEqual(len(self.typed), 1)

    def test_rule2_dialog_and_draft_retry_next_round_while_busy_and_shell_type(self):
        self.add_lead_notice("n1", ago=10)
        # Open dialog (waiting) -> refused, does not count as a try.
        self.lead_state["state"] = "waiting"
        self.run_round()
        self.assertEqual(self.typed, [])
        # Busy with half-typed text in input line -> refused, does not count as a try.
        self.lead_state["state"] = "busy"
        self.run_round(60, type_why="a text stands in its input line")
        self.assertEqual(self.typed, [])
        with eng.data() as db:
            st = lead_wake.LeadWake.status(db, self.now)
            self.assertEqual(st["tries"], 0)
            self.assertEqual(st["blocked_why"], "a text stands in its input line")
        # Next round: still busy, empty prompt -> types immediately!
        self.run_round(60)
        self.assertEqual(len(self.typed), 1)
        # Shell state with empty prompt also types on retry.
        self.lead_state["state"] = "shell"
        self.run_round(5 * MIN)
        self.assertEqual(len(self.typed), 2)

    def test_1173_real_three_session_pane_old_busy_types(self):
        # Exact real shape from 12-29 23:07: 3 sessions in pane %0, two busy with hours-old timestamps.
        self.lead_pane = "%0"
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": self.lead_pane}
        with mock.patch("window.server", return_value=["1234", "1000"]):
            eng.config("lead", json.dumps(cfg))
        self.add_lead_notice("n-3sess", ago=10)
        three_sessions = [
            ("%0", 1, dict(pid=101, sessionId="sess-tlm", name="tech-lead-manager", status="busy", statusUpdatedAt=1798594004799)),
            ("%0", 4, dict(pid=102, sessionId="sess-other", name="other", status="idle", statusUpdatedAt=1798590000000)),
            ("%0", 4, dict(pid=103, sessionId="sess-real", name="lead-real", status="busy", statusUpdatedAt=1798600408254)),
        ]

        def fake_type(cfg_, pane, text, before_enter=None, prompt=window.PROMPT):
            if before_enter:
                before_enter()
            self.typed.append((pane, text))
            return None

        with mock.patch("loop.sessions", side_effect=lambda seat: iter(three_sessions)), \
             mock.patch("window.type_line", side_effect=fake_type), \
             mock.patch("window.server", return_value=["1234", "1000"]), \
             mock.patch("window.seats", return_value=lambda pid: (None, 0)):
            loop.one_round()
        expected = f"Run: {eng.command('notices', 'lead')}"
        self.assertEqual(self.typed, [("%0", expected)])

    def test_1173_blocked_10_minutes_shows_red_on_dashboard_with_reason(self):
        self.add_lead_notice("n-blk", ago=10)
        self.lead_state["state"] = "busy"
        # Blocked by owner's half-typed text at t=0.
        self.run_round(0, type_why="a text stands in its input line")
        self.assertEqual(self.typed, [])
        # At 9 min: not red yet.
        self.run_round(9 * MIN, type_why="a text stands in its input line")
        with eng.data() as db:
            self.assertFalse(lead_wake.LeadWake.status(db, self.now)["blocked"])
        # At 10 min: dashboard shows red with the reason.
        self.run_round(1 * MIN, type_why="a text stands in its input line")
        with eng.data() as db:
            st = lead_wake.LeadWake.status(db, self.now)
            self.assertTrue(st["blocked"])
            self.assertEqual(st["blocked_why"], "a text stands in its input line")
            self.assertEqual(st["tries"], 0)
        lines = dash.picture(dash.snapshot(), 140, 30, self.now)
        red_texts = [t for row in lines for t, c in row if c == "red"]
        self.assertTrue(any("a text stands in its input line" in t for t in red_texts), red_texts)
        # Next round: prompt clears -> types and clears blocked alarm.
        self.run_round(60)
        self.assertEqual(len(self.typed), 1)
        with eng.data() as db:
            self.assertFalse(lead_wake.LeadWake.status(db, self.now)["blocked"])
        lines_ok = dash.picture(dash.snapshot(), 140, 30, self.now)
        flat_ok = "\n".join("".join(t for t, _ in row) for row in lines_ok)
        self.assertNotIn("can't wake lead", flat_ok.lower())

        # Also test blocked by open dialog (waiting) for 10 min.
        self.lead_state["state"] = "waiting"
        self.run_round(5 * MIN)
        self.run_round(10 * MIN)
        lines_dlg = dash.picture(dash.snapshot(), 140, 30, self.now)
        red_dlg = [t for row in lines_dlg for t, c in row if c == "red"]
        self.assertTrue(any("open dialog" in t for t in red_dlg), red_dlg)

    def test_rule3_retry_schedule_5m_then_10m_and_dashboard_red_after_3_tries(self):
        self.add_lead_notice("n1", ago=10)
        # Try 1: immediate
        self.run_round()
        self.assertEqual(len(self.typed), 1)
        # Under 5 min: no retry
        self.run_round(4 * MIN)
        self.assertEqual(len(self.typed), 1)
        # At 5 min: try 2
        self.run_round(1 * MIN)
        self.assertEqual(len(self.typed), 2)
        # Dashboard not yet "doesn't answer" after 2 tries
        flat2 = "\n".join("".join(t for t, _ in row) for row in dash.picture(dash.snapshot(), 120, 30, self.now))
        self.assertNotIn("doesn't answer", flat2.lower())
        # Under 10 min after try 2: no retry
        self.run_round(9 * MIN)
        self.assertEqual(len(self.typed), 2)
        # At 10 min after try 2: try 3
        self.run_round(1 * MIN)
        self.assertEqual(len(self.typed), 3)
        # After 3 tries: dashboard says in red that the lead doesn't answer
        lines3 = dash.picture(dash.snapshot(), 120, 30, self.now)
        red_texts = [t for row in lines3 for t, c in row if c == "red"]
        self.assertTrue(any("doesn't answer" in t.lower() for t in red_texts), red_texts)
        # Try 4 is 10 min after try 3
        self.run_round(9 * MIN)
        self.assertEqual(len(self.typed), 3)
        self.run_round(1 * MIN)
        self.assertEqual(len(self.typed), 4)

    def test_rule4_fewer_ready_than_free_notifies_at_once_before_queue_empty(self):
        # 1 assignable READY task, 2 free members -> READY (1) < free (2) notifies at once before queue is empty.
        self.add("high only", level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        self.assertIn("thin list: 1 READY for 2 free", got[0][3])

    def test_rule5_lead_pane_gone_logs_shows_on_dash_keeps_handing_out_tasks_and_recovers(self):
        # Lead pane is gone, and a task fits ada.
        a = self.add("work for ada", only=["ada"])
        self.set("ada", "idle", 130, session="sess-ada")
        self.lead_state = dict(state="gone", since=None, used=0)
        self.run_round()
        # Member still got her task handed out!
        self.assertEqual(self.typed, [("%1", loop.line("next", "ada"))])
        # Logged once and shown in red on dashboard.
        self.assertIn("LEAD-GONE", self.log())
        lines = dash.picture(dash.snapshot(), 120, 30, self.now)
        red_texts = [t for row in lines for t, c in row if c == "red"]
        self.assertTrue(any("gone" in t.lower() for t in red_texts), red_texts)
        # Does not spam LEAD-GONE on the next round.
        self.run_round(60)
        self.assertEqual(self.log().count("LEAD-GONE"), 1)
        # Lead pane comes back with a waiting notice -> logs LEAD-BACK and wakes lead automatically!
        self.add_lead_notice("n1", ago=10)
        self.lead_state = dict(state="idle", since=self.now - 30, used=0, session="sess-lead-2", name="lead")
        self.run_round(60)
        self.assertIn("LEAD-BACK", self.log())
        self.assertIn((self.lead_pane, f"Run: {eng.command('notices', 'lead')}"), self.typed)
        lines_back = dash.picture(dash.snapshot(), 120, 30, self.now)
        flat_back = "\n".join("".join(t for t, _ in row) for row in lines_back)
        self.assertNotIn("is gone", flat_back.lower())

    def test_guards_dry_mode_member_session_tmux_restart_no_panes(self):
        self.add_lead_notice("n1", ago=10)
        # Dry mode
        with eng.data() as db:
            loop.value(db, "mode", "dry")
        self.run_round()
        self.assertEqual(self.typed, [])
        with eng.data() as db:
            loop.value(db, "mode", "live")
        # Member session in lead pane
        self.lead_state["name"] = "ada"
        self.run_round()
        self.assertEqual(self.typed, [])
        self.lead_state["name"] = "lead"
        # tmux restarted (before try_panes and mid-delivery inside try_panes)
        self.run_round(server=("9999", "2000"))
        self.assertEqual(self.typed, [])
        with eng.data() as db:
            why = (loop.value(db, "lead_wake") or {}).get("blocked_why", "")
            loop.value(db, "lead_wake", {})
        for text in ("tmux restarted", "aem start --from LEAD", "aem config"):
            self.assertIn(text, why)
        servers = iter([["1234", "1000"], ["9999", "2000"]])
        with mock.patch("lead_wake._cache_step", return_value=False), \
             mock.patch("loop.claude", return_value=dict(self.lead_state)), \
             mock.patch("window.server", side_effect=lambda *a: next(servers)), \
             mock.patch("window.seats", return_value=lambda pid: (None, 0)):
            self.assertFalse(loop.lead_wake.LeadWake().step(eng.team(), lambda pid: (None, 0), self.now))
        with eng.data() as db:
            why2 = (loop.value(db, "lead_wake") or {}).get("blocked_why", "")
        for text in ("tmux restarted", "aem start --from LEAD", "aem config"):
            self.assertIn(text, why2)


class PartARealTmux(Windows):
    """End-to-end Part A tests on an isolated tmux server with real fake_member.py panes."""

    def setUp(self):
        super().setUp()
        self.lead_pane = self.window("lead")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": self.lead_pane}))
        eng.mode("lead", "live") if hasattr(eng, "mode") else loop.mode("lead", "live")

    def add_lead_notice(self, key, text="needs lead"):
        with eng.data() as db:
            db.execute(
                "INSERT INTO notice (at, mark, key, member, task, text, helper) VALUES (?,?,?,?,?,?,?)",
                (time.time() - 10, "NOW", key, None, None, text, "lead"),
            )

    def lead_got(self, who="lead"):
        time.sleep(0.1)
        path = os.path.join(self.dir, f"{who}.got")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def set_lead_status(self, pane, status):
        seat = window.seats(eng.team())
        for at, _, s in loop.sessions(seat):
            if at == pane:
                path = os.path.join(self.dir, ".claude", "sessions", f"{s['pid']}.json")
                s = dict(s, status=status, statusUpdatedAt=int(time.time() * 1000))
                with open(path, "w") as f:
                    json.dump(s, f)
                return
        self.fail(f"no session found for pane {pane}")

    def test_real_tmux_types_notices_into_forever_busy_lead_and_refuses_draft_and_dialog(self):
        self.add_lead_notice("n1", "please decide")
        # 1. Draft text in input line: nothing typed, draft preserved.
        draft_pane = self.window("lead_draft", "-e", "DRAFT=my draft")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": draft_pane}))
        self.until(lambda: window.input_line(eng.team(), draft_pane) == "mydraft")
        loop.one_round()
        self.assertEqual(window.input_line(eng.team(), draft_pane), "mydraft")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "lead_draft.got")))

        # 2. Open dialog on screen: nothing typed.
        self.how("dialog", "lead_draft")
        self.tmux("send-keys", "-t", draft_pane, "x")
        self.until(lambda: window.input_line(eng.team(), draft_pane) is None)
        loop.one_round()
        self.assertFalse(os.path.exists(os.path.join(self.dir, "lead_draft.got")))

        # 3. Real tmux pane whose fake agent stays 'busy' forever (hours-old timestamp): line must arrive!
        self.how("busy", "lead_busy")
        old_ms = str(int((time.time() - 3 * 3600) * 1000))
        busy_pane = self.window("lead_busy", "-e", f"STATUS_AT={old_ms}", "-e", "SESSION_NAME=tech-lead-manager")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": busy_pane}))
        self.until(lambda: loop.claude(busy_pane, window.seats(eng.team()))["state"] == "busy")
        loop.one_round()
        expected = f"Run: {eng.command('notices', 'lead')}"
        self.until(lambda: expected in self.lead_got("lead_busy"))
        # Agent stays busy after receiving the line too.
        self.assertEqual(loop.claude(busy_pane, window.seats(eng.team()))["state"], "busy")

    def test_real_tmux_lead_pane_killed_logs_and_recovers_when_recreated(self):
        self.tmux("kill-pane", "-t", self.lead_pane)
        self.until(lambda: loop.claude(self.lead_pane, window.seats(eng.team()))["state"] == "gone")
        loop.one_round()
        with open(os.path.join(self.team, "loop.log")) as f:
            self.assertIn("LEAD-GONE", f.read())
        # Recreate lead pane and point meta.lead_panes at it -> recovers and types waiting notice.
        new_pane = self.window("lead")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": new_pane}))
        self.add_lead_notice("n2", "back online")
        loop.one_round()
        expected = f"Run: {eng.command('notices', 'lead')}"
        self.until(lambda: expected in self.lead_got())
        with open(os.path.join(self.team, "loop.log")) as f:
            self.assertIn("LEAD-BACK", f.read())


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

        self.now += loop.LEAD_QUIET + 10
        self.set("ada", "idle", 10 * MIN, used=160_000, session="sess-ada")
        with eng.data() as db:
            free, _ = loop.free_members_info(db, eng.team(), {"ada": self.states["%1"]}, self.now)
            self.assertEqual([f["who"] for f in free], [])
            self.assertNotIn("free", loop.plain(db, eng.team(), "ada", self.states["%1"], self.now))

        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada")])
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=self.now + 10, file=self.file, session="sess-ada")})
        self.now += 20
        self.set("ada", "idle", 5, used=165_000, asked=self.now - 15, session="sess-ada")
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada"), "/clear"])

        self.now += 150
        self.set("ada", "idle", 130, used=0, session="sess-ada-2")
        with eng.data() as db:
            free, _ = loop.free_members_info(db, eng.team(), {"ada": self.states["%1"]}, self.now)
            self.assertEqual([f["who"] for f in free], [])
            self.assertNotIn("free", loop.plain(db, eng.team(), "ada", self.states["%1"], self.now))
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("save", "ada"), "/clear", loop.line("next", "ada")])

        out = eng.next_task("ada")
        self.assertIn("Your context was cleared", out)
        self.assertIn(f"Task {s} ", out)
        self.assertIn("Start now, don't ask first.", out)
        self.assertNotIn("NO TASK FITS", out)

    def test_waiting_side_task_still_allows_fitting_main_task(self):
        s = self.add("watch logs", side=True, only=["ada"])
        self.gets("ada", s)
        eng.until("ada", s, self.file, ["finished"], time.strftime("%H:%M", time.localtime(self.now + 20 * MIN)))
        m = self.add("main work", only=["ada"])
        self.set("ada", "idle", 130, used=0, session="sess-ada")
        self.run_live()
        self.assertEqual([t for _, t in self.typed], [loop.line("next", "ada")])
        out = eng.next_task("ada")
        self.assertIn(f"Task {m} ", out)
        self.assertIn(f"Side task {s} ", out)


if __name__ == "__main__":
    unittest.main()
