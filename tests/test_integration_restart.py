"""One managed member, simulated tmux and launch records, real team database."""
import os
import sqlite3
from unittest.mock import patch

from test_eng import Case, eng
from domain.notice import notice
from engine import idle_rotation, integration, session_activity
from store import loop_notices, reports
from store.state import read, value
from store.timed import TimedRepo
import team_launch, team_resize


class IntegrationRestart(Case):
    def fake(self, target, **options):
        p = patch(target, **options)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.fake("window.tmux", side_effect=AssertionError("unexpected tmux call"))
        self.server = self.fake("window.server", return_value=["10", "20"])
        super().setUp()
        os.environ["HOME"] = self.dir
        self.cfg = eng.team()
        self.cfg["meta"].update(lead_panes={"lead": "%0"}, loop_pane="%2")
        self.row = "10 20 $1 @1 %1 30 0 team".split()
        self.fake("team_launch.panes", return_value=[self.row])
        self.birth = self.fake("team_launch.process_started", return_value=[40, 1])
        self.fake("team_launch._executable", return_value="assistant")
        self.launch = team_launch.session_record(self.cfg, self.row)
        self.launch["panes"]["m1"] = team_launch.identity(self.row)
        team_launch.save(self.launch)
        self.signs = self.fake("loop.signs")
        self.fake("window.seats")
        self.input = self.fake("window.input_line", return_value="")
        self.look = self.fake("loop.look")
        self.restart = self.fake("team_launch.restart_owned", side_effect=self.replace)
        self.configure("agy")
        self.set_state("tmux", self.server.return_value)
        self.set_state("mode", "live")

    def configure(self, agent):
        m = dict(name="worker", name_override="worker", model="small", group="red", levels=self.cfg["levels"],
                 pane="%1", manage_context=True)
        self.look.return_value = dict(state="idle", user_prompt=False)
        if agent == "claude":
            self.signs.return_value = ({"%1": dict(name="worker", pid=int(self.row[5]))}, {})
            self.look.return_value.update(session="new", name="worker",
                                          _model_identity=[int(self.row[5]), [40, 1], None, "%1", "worker"])
        else:
            m.update(agent=agent, send=["send"], answer_send=["answer"])
            self.signs.return_value = ({}, {"%1": {"m1"}})
        self.cfg["members"] = {"m1": m}
        eng.write(self.cfg)

    def set_state(self, name, data):
        with eng.data() as db:
            value(db, name, data)

    def replace(self, old, who, pane, new, *, integration):
        self.assertTrue(integration)
        self.assertEqual((old, who, pane, new), (eng.team(), "m1", "%1", eng.team()))
        with self.assertRaises(eng.No), team_resize._alone():
            self.fail("missing team lock")
        db = sqlite3.connect(os.path.join(self.team, "eng.db"), timeout=0)
        self.addCleanup(db.close)
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            db.execute("BEGIN IMMEDIATE")
        self.row[5] = str(int(self.row[5]) + 1)
        self.launch["panes"][who] = team_launch.identity(self.row)
        team_launch.save(self.launch)
        return pane

    def refuse(self, who="m1"):
        self.assertRegex(team_resize.restart_integration(who), r"^deferred: .+")
        self.restart.assert_not_called()

    def cleared(self, **changes):
        self.look.return_value.pop("user_prompt", None)
        item = dict(phase="cleared", at=100, epoch=100, key="idle-clear m1 90 ", pane="%1",
                    session=self.look.return_value.get("session"))
        self.set_state("idle_rotation", {"m1": {**item, **changes}})

    def test_fresh_restarts_only_this_member_and_fences_old_rounds(self):
        self.set_state("states", {"m1": dict(state="idle"), "m2": dict(state="busy")})
        with patch.object(eng.shuffle, "_configured", wraps=eng.shuffle._configured) as configured:
            self.assertEqual(eng.team_resize.restart_integration("m1"), "restarted")
            configured.assert_called_once()
        self.restart.assert_called_once()
        with eng.data() as db:
            self.assertEqual(read(db, "states"), {"m2": dict(state="busy")})
            self.assertEqual(read(db, "replaced"), {"m1": 1})

    def test_verified_clear_preserves_handoff_and_messages(self):
        saved = {"m1": dict(file=self.file, at=80)}
        self.set_state("saved", saved)
        with eng.data() as db:
            reports.message(db, "m1", "Your context was cleared. Read your handoff first: " + self.file)
            reports.message(db, "m1", "queued")
            messages = reports.messages(db, "m1")
        for agent in ("agy", "codex", "claude"):
            with self.subTest(agent=agent):
                self.configure(agent)
                if agent == "codex":
                    self.look.return_value.update(session="new")
                self.cleared()
                with eng.data() as db:
                    item = idle_rotation.entry(db, "m1")
                self.assertEqual(team_resize.restart_integration("m1"), "restarted")
                with eng.data() as db:
                    self.assertEqual(read(db, "saved"), saved)
                    self.assertEqual(idle_rotation.entry(db, "m1"), item)
                    self.assertEqual(reports.messages(db, "m1"), messages)

    def test_unknown_and_used(self):
        self.look.return_value.pop("user_prompt")
        self.refuse()
        with eng.data() as db:
            session_activity.observe(db, {"m1": dict(agent="agy", user_prompt=True)}, 5)
        self.look.return_value["user_prompt"] = False
        self.refuse()

    def test_clear_follows_prior_work_but_cannot_hide_a_new_prompt(self):
        with eng.data() as db:
            session_activity.observe(db, {"m1": dict(agent="agy", user_prompt=True)}, 90)
        self.cleared()
        self.assertEqual(team_resize.restart_integration("m1"), "restarted")
        self.restart.reset_mock()
        with eng.data() as db:
            session_activity.observe(db, {"m1": dict(agent="agy", user_prompt=True)}, 110)
        self.refuse()

    def test_clear_needs_verified_current_target(self):
        for change in (dict(pane="%3"), dict(key=""), dict(key="idle-clear m2 90 "), dict(epoch=0), dict(session="other")):
            with self.subTest(change=change):
                self.cleared(**change)
                self.refuse()

    def test_pending_reset_even_if_screen_fresh(self):
        for phase in ("saving", "clearing", "blocked"):
            self.set_state("idle_rotation", {"m1": dict(phase=phase)})
            self.refuse()
        self.set_state("idle_rotation", {})
        self.set_state("clear_contexts", {"m1": dict(typed=100)})
        self.refuse()

    def test_screens_and_recorded_activity(self):
        self.cleared()
        for change in (dict(state="busy"), dict(draft="text"), dict(dialog="choice"), dict(user_prompt=True),
                       dict(timer_end=200), dict(asked=101), dict(wrote=101)):
            with self.subTest(change=change):
                seen = {**self.look.return_value, **change}
                with patch("loop.look", return_value=seen):
                    self.refuse()
                self.set_state("states", {"m1": seen})
                self.refuse()
                self.set_state("states", {})

    def test_subsequent_work(self):
        task = self.add()
        self.cleared()
        for name, data in (("busy_after_idle", 101), ("timed_wakes", "wake"), ("ready_assignments", dict(task=1))):
            self.set_state(name, {"m1": data})
            self.refuse()
            self.set_state(name, {})
        with eng.data() as db:
            reports.log_action(db, 101, "m1", task, "answer started")
        self.refuse()

    def test_later_prompt(self):
        self.cleared()
        with eng.data() as db:
            loop_notices.insert(db, 101, notice("ACT", "next m1", "m1", None, "", "", "next"))
            loop_notices.mark_typed(db, loop_notices.by_key(db, "next m1")["id"], 102)
        self.refuse()

    def test_work_and_timers(self):
        task = self.add()
        with eng.data() as db:
            eng.put(db, task, member="m1", state="WAITS")
        self.refuse()
        with eng.data() as db:
            eng.put(db, task, state="DROPPED")
            TimedRepo(db).add("job", "test", "m1", 100, {})
        self.refuse()

    def test_wrong_member_or_placement(self):
        for who in ("lead", "worker", "absent"):
            self.refuse(who)
        for carried in ({}, {"%3": {"m1"}}, {"%1": {"m1"}, "%3": {"m1"}}):
            self.signs.return_value = ({}, carried)
            self.refuse()

    def test_stale_pins(self):
        self.server.return_value = ["11", "20"]
        self.refuse()
        self.server.return_value = ["10", "20"]
        self.birth.return_value = [40, 2]
        self.refuse()
        self.birth.return_value = [40, 1]
        self.set_state("tmux", [])
        self.refuse()

    def test_server_changed_during_checks(self):
        self.server.side_effect = [["10", "20"], ["11", "20"]]
        self.refuse()

    def test_process_replaced_after_probe_with_same_pane_and_stale_record(self):
        def swap(*args):
            self.row[5] = "32"
            return self.look.return_value
        self.look.side_effect = swap
        self.refuse()

    def test_new_handoff_after_clear_is_preserved(self):
        self.cleared()
        saved = {"m1": dict(file=self.file, at=101)}
        self.set_state("saved", saved)
        with eng.data() as db:
            reports.message(db, "m1", "queued")
        self.refuse()
        with eng.data() as db:
            self.assertEqual(read(db, "saved"), saved)
            self.assertEqual(reports.messages(db, "m1"), ["queued"])

    def test_probe_failure_keeps_private_details_out_of_result(self):
        self.look.side_effect = OSError(self.file)
        result = team_resize.restart_integration("m1")
        self.assertRegex(result, "^deferred: ")
        self.assertNotIn(self.file, result)
        self.restart.assert_not_called()

    def test_changed_launch_record_or_settings(self):
        def swap(*args):
            self.launch["panes"]["m1"]["pid"] = 32
            team_launch.save(self.launch)
            return self.look.return_value
        self.look.side_effect = swap
        self.refuse()
        self.launch["panes"]["m1"] = team_launch.identity(self.row)
        team_launch.save(self.launch)

        def edit(*args):
            self.cfg["members"]["m1"]["model"] = "large"
            eng.write(self.cfg)
            return self.look.return_value
        self.look.side_effect = edit
        self.refuse()

    def test_other_agent_or_process(self):
        with patch("loop.look", return_value=dict(state="idle", agent="codex", user_prompt=False)):
            self.refuse()
        self.set_state("states", {"m1": dict(state="idle", agent="codex")})
        self.refuse()
        self.configure("claude")
        self.set_state("states", {"m1": dict(state="idle", session="new", _rotation_process=[30, [40, 2], None, "%1"])})
        self.refuse()
        self.set_state("states", {})
        self.look.return_value["_model_identity"][0] = 33
        self.refuse()

    def test_timer_and_wait(self):
        self.cfg["members"]["m1"]["state"] = ["probe"]
        eng.write(self.cfg)
        with patch("window.screen_timer", return_value=(200, None)):
            self.refuse()
        self.configure("agy")
        self.set_state("untils", {"1": dict(member="m1")})
        self.refuse()

    def test_changed_during_checks(self):
        for change in (dict(session="other"), dict(state="busy"), dict(draft="text"), dict(user_prompt=True)):
            self.look.side_effect = [self.look.return_value, {**self.look.return_value, **change}]
            self.refuse()

    def test_claude_input_and_locks(self):
        self.configure("claude")
        self.input.return_value = "draft"
        self.refuse()
        self.input.return_value = ""
        with team_resize._alone():
            self.refuse()
        self.set_state("lead_send_active", dict(pid=os.getpid()))
        self.refuse()

    def test_out_and_reserved_panes(self):
        self.cfg["members"]["m1"]["out"] = "away"
        eng.write(self.cfg)
        self.refuse()
        self.configure("agy")
        self.cfg["meta"]["loop_pane"] = "%1"
        eng.write(self.cfg)
        self.refuse()

    def test_pending_checkpoint(self):
        self.set_state("states", {"m1": dict(state="idle", since=70)})
        self.set_state("checkpoints", {"m1": dict(episode="m1 70 ", at=72)})
        self.refuse()

    def test_unverified_replacement(self):
        def dead(*args, **kwargs):
            self.replace(*args, **kwargs)
            self.row[6] = "1"
            return "%1"
        for result in (lambda *a, **k: "%3", lambda *a, **k: "%1", dead):
            self.restart.reset_mock()
            self.restart.side_effect = result
            self.assertRegex(team_resize.restart_integration("m1"), "^deferred: ")
            self.restart.assert_called_once()

    def test_recovery_needs_the_matching_pending_restart(self):
        self.launch["relaunch"] = {"m1": {"record": self.launch["panes"]["m1"], "member": self.cfg["members"]["m1"]}}
        team_launch.save(self.launch)
        with patch("team_launch.resume_integration") as resume:
            for pending in ({}, {"m1": dict(self.launch["panes"]["m1"], pid=99)}):
                self.set_state(integration.PENDING, pending)
                self.assertIn("no pending integration restart", team_resize.restart_integration("m1"))
            resume.assert_not_called()
            self.restart.assert_not_called()

    def test_failed_restart_is_never_retried(self):
        self.restart.side_effect = eng.No("cannot restart")
        self.assertIn("deferred: cannot restart", team_resize.restart_integration("m1"))
        self.restart.assert_called_once()
        with eng.data() as db:
            self.assertIsNone(read(db, "replaced"))
