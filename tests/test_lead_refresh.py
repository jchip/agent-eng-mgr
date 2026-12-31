"""Durable lead refresh decisions, exercised against a temporary team database."""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_eng import Case, eng
import test_lead_relaunch as fixture
from domain.errors import No
from domain.notice import notice
from domain.values import ActionKind as Action
from engine import assistant_refresh, chat, lead_refresh, lead_relaunch, lead_reset_state as state
from store import loop_notices
from store.state import SERVER_PIN, read, value
import lead_wake
import loop
import team_resize
import window


class LeadRefresh(Case):
    def setUp(self):
        super().setUp()
        self.now, self.pin = 100_000, ["10", "20"]
        self.old, self.new = [11, [1, 0]], [22, [2, 0]]
        self.cfg = eng.team()
        self.cfg["meta"].update(lead_panes={"lead": "%9"}, lead_agents={"lead": "codex"})
        eng.write(self.cfg)
        with eng.data() as db:
            value(db, SERVER_PIN, self.pin)
            value(db, "mode", "live")
        self.seen = dict(agent="codex", pane="%9", state="idle", pin=[self.pin, "%9", "5", "6", "codex"],
                         session="old", _model_identity=self.old, reset_turn="example", nonempty=True)
        self.launches = {"panes": {"lead": self.launch_record(self.old)}}
        self.claimed, self.actions = {}, []
        claims = SimpleNamespace(MAX_AGE=43_200, age=lambda p, now: now - p[1][0],
                                 holder=lambda db: self.claimed, claim=self.claim, release=self.release,
                                 fail=self.fail_claim, failure=lambda *args: None)
        launch = SimpleNamespace(records=lambda: self.launches, panes=lambda cfg: [], verified=lambda *args: True,
                                 process_started=lambda pid: next((r["birth"] for r in self.launches["panes"].values()
                                                                    if r["pid"] == pid), None))
        reset = replace(lead_wake._reset(), observe=lambda *args: self.seen, server=lambda cfg: self.pin,
                        seats=lambda cfg: None, send=self.send)
        release = patch.object(type(reset), "_release_refresh", lambda _, db, who, record: self.release(db, who, record["refresh"]))
        release.start()
        self.addCleanup(release.stop)
        window = SimpleNamespace(server=reset.server, seats=reset.seats, input_line=lambda *args: "",
                                 client_activity=lambda cfg: (), run=lambda *args: "")
        self.refresh = lead_refresh.Driver(reset, lead_relaunch.RelaunchIO(launch, window, reset.data, reset.team, reset.observe),
                                           claims, nullcontext, lambda *args: None, clock=lambda: self.now)

    def launch_record(self, process):
        return dict(pid=process[0], birth=process[1], pane="%9", shell={"pid": 5}, prompt="❯")

    def claim(self, db, who, role, process, now, launch, alone):
        if self.claimed:
            raise No("a refresh is running")
        self.claimed.update(who=who, role=role, process=process, at=now)

    def release(self, db, who, process):
        if (self.claimed.get("who"), self.claimed.get("process")) == (who, process):
            self.claimed.clear()

    def fail_claim(self, db, who, process, reason, now):
        self.release(db, who, process)
        return True

    def send(self, cfg, who, seen, line, ready, authorized):
        self.assertTrue(ready() and authorized())
        self.actions.append(str(line))
        return "sent"

    def item(self):
        with eng.data() as db:
            return state.item(db, "lead")

    def step(self):
        return self.refresh.step(self.cfg, {"lead": self.seen}, self.now)

    def cleared(self):
        self.assertEqual(self.step(), "lead")
        self.assertEqual(self.item()["phase"], "requested")
        with eng.data() as db:
            self.assertTrue(state.blocks_wakes(db, "lead", self.now))
        path = Path(self.item()["file"])
        path.write_text("Example handoff\n")
        os.utime(path, (self.now + 1, self.now + 1))
        self.now += 2
        self.seen.update(state="busy", reset_turn="save", lead_checkpoint_prompt=self.refresh.reset.line(Action.LEAD_SAVE, "lead"))
        self.refresh.reset.command("lead-save", "lead", str(path), self.now)
        self.seen.update(state="idle")
        self.assertEqual(self.step(), "lead")
        self.assertEqual(self.actions[-1], "/clear")
        self.seen.update(session="clear", reset_blank=True, reset_turn="blank", state="idle")
        return path

    def started(self):
        self.launches = {"panes": {"lead": self.launch_record(self.new)}}
        self.seen["_model_identity"] = self.new
        return {"session": "clear", "process": self.new}

    def test_refresh_holds_from_save_to_acknowledgement_and_does_not_repeat(self):
        path = self.cleared()
        with patch.object(lead_relaunch, "stop", return_value="clear") as stop, \
             patch.object(lead_relaunch, "start", side_effect=lambda *args: self.started()) as start:
            self.assertEqual(self.step(), "lead")
        stop.assert_called_once()
        start.assert_called_once()
        self.assertEqual(self.step(), "lead")
        self.assertEqual(self.item()["phase"], "restoring")
        self.assertIsNone(self.step())
        self.assertEqual(len(self.actions), 3)
        self.assertEqual(self.claimed["process"], self.old)
        with eng.data() as db:
            self.assertTrue(state.blocks_wakes(db, "lead", self.now))
        self.assertIn(str(path), self.refresh.reset.command("lead-restore", "lead", None, self.now))
        self.assertFalse(self.claimed)
        with eng.data() as db:
            self.assertFalse(state.blocks_wakes(db, "lead", self.now))

    def test_recorded_signal_is_not_repeated_after_loop_death(self):
        self.cleared()
        def lost(*args):
            item = self.item()
            self.launches["relaunch"] = {"lead": dict(stage=lead_relaunch.SIGNALLED, token=item["refresh_token"],
                                                      session=item["refresh_session"])}
            raise KeyboardInterrupt
        with patch.object(lead_relaunch, "stop", side_effect=lost):
            with self.assertRaises(KeyboardInterrupt):
                self.step()
        with patch.object(lead_relaunch, "stop") as stop, \
             patch.object(lead_relaunch, "start", side_effect=No("the old lead still runs")) as start:
            self.step()
            self.step()
        stop.assert_not_called()
        start.assert_called_once()
        self.assertIn("the old lead still runs", self.item()["problem"])
        self.assertEqual(self.item()["phase"], "clearing")

    def probed(self, record=None, **cfg):
        """Which leads one cycle reads through their adapter's probe."""
        with eng.data() as db:
            value(db, state.STATE, {"lead": record} if record else {})
        source = SimpleNamespace(data=eng.data, log=lambda *args: None,
                                 refresh_launch=lambda: (self.refresh.io.launch, nullcontext))
        looked = []
        with patch("agents.lead_input.reset_observation", side_effect=lambda *args: looked.append(1) or args[2]), \
             patch.object(lead_refresh.Driver, "step", return_value=None), \
             patch.object(type(self.refresh.reset), "step", return_value=False), \
             patch.object(assistant_refresh, "process_started_at", side_effect=lambda birth: birth[0]):
            lead_refresh.cycle(self.refresh.reset, source, dict(self.cfg, **cfg), {"lead": self.seen}, self.now,
                               self.refresh.io.window)
        return bool(looked)

    def test_the_adapter_probe_needs_something_to_reconcile_or_a_due_owned_lead(self):
        owned, restored = self.launches, dict(phase="restored", at=1)
        self.assertTrue(self.probed(restored))
        with patch.object(self.refresh.io.launch, "verified", return_value=False):
            self.assertFalse(self.probed(restored))                                    # borrowed or replaced
        with patch.object(self.refresh.io.launch, "verified", side_effect=OSError("pane")):
            self.assertFalse(self.probed(restored))
        with patch.object(self.refresh.io.launch, "records", side_effect=No("launch.json")):
            self.assertFalse(self.probed(restored))
        self.launches = {"panes": {}}
        self.assertFalse(self.probed(restored))
        self.assertFalse(self.probed(dict(phase="requested", at=1)))
        for record in (dict(phase="saved"), dict(phase="clearing"), dict(phase="restoring"),
                       dict(phase="requested", refresh=self.old)):
            self.assertTrue(self.probed(dict(record, at=1)), record)
        self.assertTrue(self.probed(limits={"lead_clear_tokens": {"lead": 100}}))
        self.launches = owned
        self.now = self.old[1][0] + assistant_refresh.MAX_AGE - 1
        self.assertFalse(self.probed(restored))                                        # young
        self.now += 1
        self.assertTrue(self.probed(restored))
        self.assertFalse(self.probed(dict(phase="cancelled", at=1, refresh=self.old)))
        with eng.data() as db:
            assistant_refresh.fail(db, "lead", self.old, "example", self.now)
        self.assertFalse(self.probed(restored))

    def test_young_busy_guarded_recent_or_unowned_lead_is_not_saved(self):
        original = dict(self.seen)
        real_age = self.refresh.claims.age
        for change in (dict(state="busy"), dict(draft="example"), dict(background=True), dict(dialog=True)):
            with self.subTest(change=change):
                self.seen = dict(original, **change)
                self.assertIsNone(self.step())
        self.seen = original
        with patch.object(self.refresh.claims, "age", return_value=60):
            self.assertIsNone(self.step())
        self.assertIs(self.refresh.claims.age, real_age)
        for activity in ((self.now,), None):
            with self.subTest(activity=activity), patch.object(self.refresh.io.window, "client_activity", return_value=activity):
                self.assertIsNone(self.step())
        with eng.data() as db:
            state.put(db, state.GUARDS, "lead", {"active": True})
        self.assertIsNone(self.step())
        with eng.data() as db:
            state.put(db, state.GUARDS, "lead", {})
        with patch.object(self.refresh.io.launch, "verified", return_value=False):
            self.assertIsNone(self.step())
        self.assertIn("ownership", self.item()["refresh_due"])
        self.assertEqual(self.actions, [])
        self.assertFalse(self.claimed)

    def test_manual_cancel_frees_a_preclear_claim_without_reasking_the_same_process(self):
        self.assertEqual(self.step(), "lead")
        self.assertIn("cancelled", self.refresh.reset.command("clear", "lead", True, self.now))
        self.assertFalse(self.claimed)
        self.assertIsNone(self.step())
        self.assertEqual(len(self.actions), 1)
        with eng.data() as db:
            self.assertFalse(state.blocks_wakes(db, "lead", self.now))

    def test_missing_saved_codex_session_stays_held_for_manual_recovery(self):
        path = self.cleared()
        reason = "codex: the cleared thread is not saved"
        with patch.object(lead_relaunch, "stop", side_effect=No(reason)) as stop, \
             patch.object(lead_relaunch, "start") as start:
            self.assertIsNone(self.step())
            self.assertIsNone(self.step())
        stop.assert_called_once()
        start.assert_not_called()
        self.assertEqual(self.item()["problem"], reason)
        self.assertEqual(self.actions[-1], "/clear")
        with eng.data() as db:
            self.assertTrue(state.blocks_wakes(db, "lead", self.now))
        self.assertTrue(path.read_text())
        self.assertIn("Read your lead handoff", self.refresh.reset.command("lead-restore", "lead", None, self.now))

    def test_after_a_recorded_launch_only_the_expected_blank_thread_gets_restore(self):
        self.cleared()
        def lost(*args):
            self.started()
            raise KeyboardInterrupt
        with patch.object(lead_relaunch, "stop", return_value="clear"), \
             patch.object(lead_relaunch, "start", side_effect=lost):
            with self.assertRaises(KeyboardInterrupt):
                self.step()
        with patch.object(lead_relaunch, "stop") as stop, patch.object(lead_relaunch, "start") as start, \
             patch.object(lead_relaunch, "recovered", return_value={"session": "clear", "process": self.new}) as recover:
            self.assertEqual(self.step(), "lead")
        stop.assert_not_called()
        start.assert_not_called()
        recover.assert_called_once()
        self.seen["session"] = "wrong"
        self.assertIsNone(self.step())
        self.seen.update(session="clear", draft="example")
        self.assertIsNone(self.step())
        self.seen.pop("draft")
        self.seen["reset_blank"] = False
        self.assertIsNone(self.step())
        self.seen["reset_blank"] = True
        self.assertEqual(self.step(), "lead")
        self.assertIsNone(self.step())
        self.assertEqual(len(self.actions), 3)


class PrivateLeadRefresh(fixture.LeadRelaunch):
    locals().update({name: None for name in dir(fixture.LeadRelaunch) if name.startswith("test_")})

    def test_owned_stand_in_keeps_notices_and_chat_through_the_exact_resume(self):
        claims = assistant_refresh
        reset = lead_wake._reset()
        source = replace(lead_wake._configured(), refresh_launch=lambda: (self.io.launch, team_resize._alone))
        member_process = [11, [1, 0]]

        def claim_member(db):
            claims.claim(db, "one", "member", member_process, time.time(), {}, team_resize._alone)

        def step():
            with patch.object(claims, "age", return_value=claims.MAX_AGE):
                return lead_refresh.cycle(reset, source, eng.team(), {"lead": self.observed()}, time.time(), window)

        self.tmux("send-keys", "-t", self.pane, "example", "Enter")
        self.until(lambda: self.observed().get("used") and self.observed().get("state") == "idle")
        (self.root / "lead.how").write_text("busy")
        with eng.data() as db:
            claim_member(db)
        self.assertIsNone(step())
        with eng.data() as db:
            self.assertTrue(claims.release(db, "one", member_process))
        self.assertEqual(step(), "lead")
        self.until(lambda: self.observed().get("lead_checkpoint_prompt") and self.observed().get("state") == "busy")
        with eng.data() as db:
            held = state.item(db, "lead")
            path = Path(held["file"])
            self.assertTrue(state.blocks_wakes(db, "lead", time.time()))
            self.assertEqual(claims.holder(db)["process"], held["refresh"])
            loop_notices.insert(db, time.time() - 3600, notice("NOW", "example", None, None, "example notice", "lead"))
            chat.run(db, eng.team(), "one", "dm", target="lead", body="example chat")
        path.write_text("Example handoff\n")
        self.assertIn("registered", reset.command("lead-save", "lead", str(path), time.time()))
        (self.root / "lead.how").write_text("")
        observation = self.observed()
        pid = observation["_model_identity"][0]
        registration = self.root / ".claude" / "sessions" / f"{pid}.json"

        def idle():
            registration.write_text(json.dumps(dict(json.loads(registration.read_text()), status="idle")))

        idle()
        self.assertEqual(step(), "lead")
        self.until(lambda: self.observed().get("session") not in (None, held["identity"][-1]))
        self.session = self.observed()["session"]
        self.write_clear()
        idle()
        relaunch = lead_refresh.Driver._relaunch

        def interrupted(driver, cfg, who, record):
            relaunch(driver, cfg, who, record)
            raise KeyboardInterrupt

        with patch.object(lead_refresh.Driver, "_relaunch", interrupted), self.assertRaises(KeyboardInterrupt):
            step()
        self.until(lambda: len(self.leads()) == 2 and self.observed().get("session") == self.session)
        self.assertEqual(step(), "lead")  # recover the exact start already recorded by the launcher
        self.assertEqual(step(), "lead")  # deliver restore after the new blank session was verified
        self.assertEqual(len(self.leads()), 2)
        self.until(lambda: any(" lead-restore " in line for line in self.got()))
        self.assertTrue(all(" notices " not in line and " inbox " not in line for line in self.got()))
        with eng.data() as db:
            self.assertEqual(claims.holder(db)["process"], held["refresh"])
            with self.assertRaisesRegex(No, "a refresh of lead is running"):
                claim_member(db)
        self.assertIn(str(path), reset.command("lead-restore", "lead", None, time.time()))
        with eng.data() as db:
            self.assertIsNone(claims.holder(db))
            claim_member(db)
            self.assertTrue(claims.release(db, "one", member_process))
        for _ in range(3):
            loop.one_round()
        self.until(lambda: any(" inbox " in line for line in self.got()))
        lines = self.got()
        self.assertEqual(lines.count("/clear"), 1)
        self.assertEqual([kind for line in lines for kind in ("lead-save", "lead-restore", "notices", "inbox")
                          if f" {kind} " in line], ["lead-save", "lead-restore", "notices", "inbox"])
