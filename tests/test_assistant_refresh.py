"""Refresh age, eligibility and claim on the member-restart harness: simulated tmux, real team database."""
import os
import sqlite3

import test_integration_restart as harness
import test_team_resize as resize
from test_eng import eng
from engine import assistant_refresh as refresh
from store.state import read, value
from store.timed import TimedRepo
import shuffle, team_launch, team_resize

HOUR = 3600


class Refresh(harness.IntegrationRestart):
    def setUp(self):
        super().setUp()
        self.fake("engine.assistant_refresh.process_started_at", side_effect=lambda birth: birth[0])
        self.live = self.fake("engine.assistant_refresh.process_started", return_value=[40, 1])
        self.process = [self.launch["panes"]["m1"]["pid"], [40, 1]]
        self.now = 40 + 13 * HOUR
        self.clear_member()

    def clear_member(self, **changes):
        """A verified clear of m1, as the loop records it."""
        self.look.return_value = dict(self.look.return_value, session="after")
        self.look.return_value.pop("user_prompt", None)
        item = dict(phase="cleared", at=100, epoch=100, key="idle-clear m1 90 ", pane="%1", session="after", before="earlier")
        self.set_state("idle_rotation", {"m1": {**item, **changes}})

    def claim_live(self):
        refresh.claim_member(team_resize.restart_io(), shuffle._configured(), "m1")

    def not_claimed(self, pattern):
        with self.assertRaisesRegex(eng.No, pattern):
            self.claim_live()
        with eng.data() as db:
            self.assertIsNone(refresh.holder(db))

    def found(self, now=None):
        with eng.data() as db:
            return refresh.member(team_resize.restart_io(), shuffle._configured(), db, eng.team(), "m1", now or self.now)

    def blocked(self, pattern):
        self.assertRegex(self.found()["blocked"], pattern)
        self.restart.assert_not_called()

    def test_age(self):
        with harness.patch("team_launch.panes", side_effect=AssertionError("a young process needs no tmux call")):
            self.assertIsNone(self.found(40 + 12 * HOUR - 1))
        self.assertEqual(self.found(40 + 12 * HOUR), dict(process=self.process, eligible=True, blocked=None))

    def test_a_clear_does_not_reset_the_age(self):
        self.clear_member(at=self.now - 5, epoch=self.now - 5)
        self.assertEqual((self.found()["process"], self.found()["eligible"]), (self.process, True))

    def test_an_old_idle_session_waits_for_a_clear_whatever_its_size(self):
        for size in (dict(context_left=100, context_used_tokens=0), dict(context_left=5), {}):
            self.look.return_value = dict(state="idle", session="after", **size)
            self.set_state("idle_rotation", {})
            found = self.found()
            self.assertEqual((found["eligible"], found["blocked"]), (False, "waiting for clear"), size)

    def test_only_a_verified_current_clear_counts(self):
        seen = self.look.return_value
        for changes, why in ((dict(session="before"), "waiting for clear"), (dict(session=None), "waiting for clear"),
                             (dict(before=None), "waiting for the next clear: the last one has no record of the session before it"),
                             (dict(phase="saving"), "pending work or reset"), (dict(phase="blocked"), "pending work or reset"),
                             (dict(pane="%9"), "cannot verify a current clear"), (dict(epoch=0), "cannot verify a current clear"),
                             (dict(key="idle-rotate m1 90 "), "cannot verify a current clear")):
            self.clear_member(**changes)
            self.assertEqual(self.found()["blocked"], why, changes)
        self.clear_member()
        self.look.return_value = dict(seen, user_prompt=True)
        self.blocked("a prompt came after")
        self.look.return_value = dict(seen, session=None)
        self.clear_member(session=None)
        self.look.return_value.pop("session")
        self.blocked("waiting for clear")

    def test_new_work_after_the_clear(self):
        self.set_state("saved", {"m1": dict(at=200)})
        self.blocked("activity after the clear")
        self.set_state("saved", {})
        self.set_state("busy_after_idle", {"m1": 200})
        self.blocked("activity after the clear")

    def test_transient_evidence(self):
        good = self.look.return_value
        for bad in ({}, None, dict(state="gone")):
            self.look.return_value = bad
            self.assertFalse(self.found()["eligible"], bad)
        self.look.return_value = good
        self.look.side_effect = [OSError("screen"), good]
        self.blocked("cannot verify the member")
        self.assertTrue(self.found()["eligible"])

    def test_busy_screen_draft_and_open_task(self):
        for seen in (dict(state="busy"), dict(state="idle", draft=True), dict(state="idle", dialog=True)):
            self.look.return_value = seen
            self.blocked("not idle")
        self.look.return_value = dict(state="idle")
        task = self.add()
        with eng.data() as db:
            eng.put(db, task, member="m1", state="RUNNING")
        self.blocked("is RUNNING")
        with eng.data() as db:
            eng.put(db, task, state="DROPPED")
            TimedRepo(db).add("job", "test", "m1", 100, {})
        self.blocked("aem job cancel")

    def test_timer_and_pending_delivery(self):
        self.fake("loop.read_timer", return_value=(self.now + 60, None))
        self.blocked("has a timer")
        self.fake("loop.read_timer", return_value=(None, None))
        self.set_state("timed_wakes", {"m1": {}})
        self.blocked("pending work")

    def test_typed_draft_of_a_claude_member(self):
        self.configure("claude")
        self.clear_member()
        self.assertIsNone(self.found()["blocked"])
        self.input.return_value = "half a line"
        self.blocked("empty input")

    def test_a_process_aem_did_not_start(self):
        self.set_state("states", {"m1": dict(_model_identity=[7, [40, 1]])})
        self.launch["panes"] = {}
        team_launch.save(self.launch)
        self.assertEqual(self.found(), dict(process=[7, [40, 1]], eligible=False,
                                          blocked="AEM did not start this process, or can't verify it"))
        self.set_state("states", {})
        self.assertIsNone(self.found())

    def test_a_replaced_process_is_young(self):
        self.live.return_value = [self.now - 5, 0]      # the pid of the record now belongs to a new process
        self.assertIsNone(self.found())
        self.set_state("states", {"m1": dict(_model_identity=[99, [self.now - 5, 0]])})
        self.assertIsNone(self.found())

    def test_a_failed_ownership_check_still_shows_the_member(self):
        self.fake("team_launch.verified", side_effect=OSError("gone"))
        self.blocked("can't verify")

    def claim(self, db, who="m1", role="member", process=None, launch=None):
        refresh.claim(db, who, role, process or self.process, self.now, launch or {}, team_resize._alone)

    def test_one_claim_at_a_time(self):
        with eng.data() as db:
            self.claim(db, "lead", "lead", [1, (1, 0)])
        with eng.data() as db:
            self.claim(db, "lead", "lead", [1, [1, 0]])     # after a loop restart
            with self.assertRaisesRegex(eng.No, "refresh of lead is running"):
                self.claim(db)
            with self.assertRaisesRegex(eng.No, "another process"):
                self.claim(db, "lead", "lead", [2, [1, 0]])
            self.assertFalse(refresh.release(db, "m1", self.process))
            self.assertFalse(refresh.release(db, "lead", [2, [1, 0]]))
            self.assertTrue(refresh.release(db, "lead", [1, (1, 0)]))
            self.claim(db)

    def test_the_other_side_is_in_the_middle(self):
        with eng.data() as db:
            with self.assertRaisesRegex(eng.No, "restart is open"):
                self.claim(db, launch={"relaunch": {"m2": {}}})
            for phase in ("saving", "clearing", "blocked"):
                value(db, "idle_rotation", {"m2": dict(phase=phase)})
                with self.assertRaisesRegex(eng.No, f"clear of m2 is {phase}"):
                    self.claim(db, "lead", "lead")
            value(db, "idle_rotation", {"m2": dict(phase="cleared")})
            for record in (dict(phase="clearing", at=1), dict(phase="restoring", at=1), dict(phase="saved", manual=True, at=self.now)):
                value(db, "lead_resets", {"lead": record})
                with self.assertRaisesRegex(eng.No, "lead clear is in progress"):
                    self.claim(db)
            value(db, "lead_resets", {"lead": dict(phase="restored", at=1)})
            self.claim(db)

    def test_the_holder_goes_on_through_its_own_restart(self):
        self.fake("engine.lead_cache.pid_alive", return_value=True)
        for role, key, record in (("member", "lead_resets", {"lead": dict(phase="clearing", at=1)}),
                                  ("lead", "idle_rotation", {"m2": dict(phase="clearing")})):
            with eng.data() as db:
                value(db, refresh.CLAIM, {})
                value(db, "lead_send_active", {})
                self.claim(db, role=role)
                value(db, key, record)
                value(db, "lead_send_active", dict(who="lead", kind="notice", pid=1))
                self.claim(db, role=role, launch={"relaunch": {"m1": {}}})
                self.assertEqual(refresh.holder(db)["role"], role)

    def test_member_restarts_wait_for_the_claim(self):
        with eng.data() as db:
            self.claim(db, "lead", "lead")
        self.assertEqual(team_resize.restart_integration("m1"), "deferred: a refresh is running")
        with self.assertRaisesRegex(eng.No, "a refresh is running"):
            eng.integration_restart.recover(team_resize.restart_io(), shuffle._configured, "lead", "m1", False)
        self.restart.assert_not_called()

    def test_a_lead_delivery_in_progress(self):
        self.fake("engine.lead_cache.pid_alive", return_value=True)
        self.set_state("lead_send_active", dict(who="lead", kind="notice", pid=1))
        with eng.data() as db, self.assertRaisesRegex(eng.No, "lead delivery"):
            self.claim(db)

    def test_only_a_claimed_member_gets_no_task(self):
        def reason():
            with eng.data() as db:
                return (eng.rest_reason(db, eng.team(), {"id": 1}, "m1"),
                        eng.member_free(db, eng.team(), "m1", {"id": 1, "side": False}, None, {}))
        self.assertEqual(reason(), (None, True))
        with eng.data() as db:
            self.claim(db, role="lead")
        self.assertEqual(reason(), (None, True))
        with eng.data() as db:
            value(db, refresh.CLAIM, {})
            self.claim(db)
        self.assertEqual(reason(), ("being refreshed", False))

    def test_failure_is_kept_reported_once_and_scoped_to_the_process(self):
        with eng.data() as db:
            self.claim(db)
            self.assertTrue(refresh.fail(db, "m1", self.process, "could not confirm the exit", self.now))
            self.assertFalse(refresh.fail(db, "m1", self.process, "again", self.now + 1))
            self.assertIsNone(refresh.holder(db))
        with eng.data() as db:          # as after a loop restart
            self.assertEqual(read(db, refresh.FAILED)["m1"], dict(process=self.process, reason="could not confirm the exit", at=self.now))
            with self.assertRaisesRegex(eng.No, "could not confirm the exit"):
                self.claim(db)
        self.blocked("refresh failed: could not confirm")
        with eng.data() as db:
            self.claim(db, process=[self.process[0] + 1, [50, 0]])

    def during_look(self, act):
        good = self.look.return_value

        def look(*args):
            act()
            return dict(good)
        self.look.side_effect = look

    def write_at_once(self):
        """Fails when somebody holds the write lock."""
        db = sqlite3.connect(os.path.join(self.team, "eng.db"), timeout=0, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ROLLBACK")
        finally:
            db.close()

    def test_status_and_claim_probe_without_the_write_lock(self):
        self.fake("engine.assistant_refresh.time.time", return_value=self.now)
        probed = []
        self.during_look(lambda: (self.write_at_once(), probed.append(1)))
        out = refresh.report(team_resize.restart_io(), shuffle._configured())
        self.assertEqual(out, {"m1": "due for refresh (13h old), eligible"})
        self.assertIn("      " + out["m1"], eng.screen(eng.status()))
        self.claim_live()
        self.assertTrue(probed)
        with eng.data() as db:
            self.assertEqual(refresh.holder(db), dict(who="m1", role="member", process=self.process, at=self.now))
        self.restart.assert_not_called()

    def test_a_delivery_while_probing_stops_the_claim(self):
        self.fake("engine.assistant_refresh.time.time", return_value=self.now)
        self.during_look(lambda: self.set_state("ready_assignments", {"m1": dict(task=1, at=self.now)}))
        self.not_claimed("pending work")
        self.set_state("ready_assignments", {})
        self.during_look(lambda: self.set_state("saved", {"m1": dict(at=200)}))
        self.not_claimed("activity after the clear")

    def test_identity_is_checked_again_when_claiming(self):
        self.fake("engine.assistant_refresh.time.time", return_value=self.now)
        rows = dict(self.launch["panes"])

        def replaced():
            self.live.return_value = [50, 0]

        def relaunched():
            self.launch["panes"]["m2"] = {}
            team_launch.save(self.launch)

        def moved():
            self.server.return_value = ["11", "21"]

        def configured():
            eng.write(dict(self.cfg, members={"m1": dict(self.cfg["members"]["m1"], model="large")}))

        for act in (replaced, relaunched, moved, configured):
            self.during_look(act)
            self.not_claimed("changed since it was checked")
            self.live.return_value, self.server.return_value = [40, 1], ["10", "20"]
            self.launch["panes"] = dict(rows)
            team_launch.save(self.launch)
            eng.write(self.cfg)

    def test_old_evidence_is_not_claimed(self):
        clock = self.fake("engine.assistant_refresh.time.time", return_value=self.now)
        self.during_look(lambda: setattr(clock, "return_value", self.now + refresh.PROBE_AGE + 1))
        self.not_claimed("changed since it was checked")

    def test_a_claim_waits_for_team_set(self):
        self.fake("engine.assistant_refresh.time.time", return_value=self.now)
        with team_resize._alone():
            self.not_claimed("another aem team set or back")
        self.claim_live()


for name in dir(harness.IntegrationRestart):
    if name.startswith("test_"):
        setattr(Refresh, name, None)        # only the harness is shared


class TeamChange(resize.Three):
    """Team set and back on private tmux, with made-up assistants."""
    def test_a_claim_stops_team_set_and_back(self):
        self.set("--count", 3, "--model", resize.SONNET, "--apply")
        with eng.data() as db:
            refresh.claim(db, "lead", "lead", [1, [1, 0]], 1, {}, team_resize._alone)
        def running():
            return self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid} #{pane_dead}")
        before, processes = eng.team(), running()
        self.assertIn("%", processes)
        for change in (lambda: self.set("--count", 2, "--model", resize.SONNET, "--apply"), lambda: eng.team_resize.back("lead")):
            with self.assertRaisesRegex(eng.No, "a refresh is running"):
                change()
        self.assertEqual((eng.team(), running()), (before, processes))      # nothing was stopped first
        with eng.data() as db:
            refresh.release(db, "lead", [1, [1, 0]])
        self.set("--count", 2, "--model", resize.SONNET, "--apply")


for name in dir(resize.Three):
    if name.startswith("test_") and name not in vars(TeamChange):
        setattr(TeamChange, name, None)
