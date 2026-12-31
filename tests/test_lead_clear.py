"""Manual lead clears and wake ordering on private team databases."""
from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
from unittest.mock import patch

from test_eng import eng
from domain.notice import notice
from domain.values import ActionKind as Action
from engine import chat, chat_wake, lead_cache, lead_reset_state
from store import loop_notices, notices
from store.state import read, value
from store.timed import TimedRepo
import test_lead_reset as baseline
import lead_wake
import loop


class ManualClear(baseline.LeadReset):
    def ready_team(self, agent="claude"):
        self.configure(agent, limit=0)
        self.seen.update(reset_turn=[100, "first-prompt"])
        Path(self.file).write_text("Example handoff")
        os.utime(self.file, (self.t - 1, self.t - 1))

    def clear(self, file=None, *, cancel=False, who="lead"):
        with patch("time.time", return_value=self.t):
            return eng.do("clear", who, {"file": None if cancel else (file or self.file), "cancel": cancel})

    def fresh(self):
        self.seen.update(session="second", nonempty=False, state="idle", used=0,
                         user_prompt=False, context_used_tokens=0)

    def test_manual_clear_without_threshold_and_handoff_age(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                with eng.data() as db:
                    value(db, lead_reset_state.STATE, {})
                self.ready_team(agent)
                self.seen["state"] = "busy"
                self.assertIn("requested", self.clear())
                self.assertFalse(self.step())
                self.seen["state"] = "idle"
                self.assertTrue(self.step())
                self.assertEqual(self.sent[-1], "/clear")
                self.no("may already have run", self.clear, cancel=True)
                self.assertFalse(self.step())
                # A different number alone is never evidence of a reset.
                self.seen.update(nonempty=False, used=0, context_used_tokens=0, user_prompt=False)
                self.assertFalse(self.step())
                self.fresh()
                self.seen["session_started_at"] = self.t - 60
                self.assertFalse(self.step())
                del self.seen["session_started_at"]
                self.assertTrue(self.step())
                self.assertEqual(self.sent[-1], lead_wake._reset().line(Action.LEAD_RESTORE, "lead"))
                self.assertFalse(self.step())
                self.assertIn(self.file, self.cli("lead-restore"))
                self.assertEqual(self.item()["phase"], "restored")
                self.no("after the last clear", self.clear)
        self.assertEqual(len(self.sent), 4)

    def test_only_leads_and_readable_regular_handoffs(self):
        self.ready_team()
        self.no("only", self.clear, who="ada")
        self.no("nonempty regular file", self.clear, self.dir)
        empty = Path(self.dir, "empty")
        empty.touch()
        self.no("nonempty regular file", self.clear, str(empty))
        symlink = Path(self.dir, "link")
        symlink.symlink_to(self.file)
        self.no("nonempty regular file", self.clear, str(symlink))
        self.no("nonempty regular file", self.clear, str(symlink.with_suffix(".absent")))
        self.assertEqual(self.sent, [])

    def test_cancel_between_reservation_and_arming_the_clear(self):
        self.ready_team()
        self.clear()
        reset = lead_wake._reset()
        calls = 0

        @contextmanager
        def race():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.assertIn("cancelled", self.clear(cancel=True))
            with reset.data() as db:
                yield db

        self.assertFalse(replace(reset, data=race).step("lead", self.seen, lambda: self.t))
        self.assertEqual(self.item()["phase"], "cancelled")
        self.assertEqual(self.sent, [])

    def test_guard_busy_draft_dialog_background_and_new_input(self):
        self.ready_team()
        self.cli("lead-guard", "start")
        self.no("guard is active", self.clear)
        self.cli("lead-guard", "end")
        for field, unsafe in (("state", "busy"), ("draft", "unfinished"), ("dialog", True), ("background", True)):
            with self.subTest(field=field):
                self.clear()
                self.seen[field] = unsafe
                self.assertFalse(self.step())
                self.seen.pop(field)
                self.seen["state"] = "idle"
                self.clear(cancel=True)
        self.clear()
        self.seen["reset_turn"] = [105, "same text at a new position"]
        self.assertFalse(self.step())
        self.assertIn("new input", self.item()["problem"])
        self.assertEqual(self.sent, [])

    def test_recheck_after_arming_file_with_same_size_and_mtime(self):
        self.ready_team()
        self.clear()
        reset = lead_wake._reset()
        calls = 0

        @contextmanager
        def race():
            nonlocal calls
            calls += 1
            if calls == 3:
                before = os.stat(self.file)
                Path(self.file).write_text("Changed handoff")
                self.assertEqual(os.stat(self.file).st_size, before.st_size)
                os.utime(self.file, ns=(before.st_atime_ns, before.st_mtime_ns))
            with reset.data() as db:
                yield db

        self.assertFalse(replace(reset, data=race).step("lead", self.seen, lambda: self.t))
        self.assertFalse(self.step())
        self.assertIn("handoff is missing or changed", self.item()["problem"])
        self.assertEqual(self.sent, [])

    def test_bounded_clear_and_restore_refusals(self):
        self.ready_team()
        self.clear()
        reset = lead_wake._reset()
        calls = []

        def refuse(cfg, who, seen, line, ready, authorized):
            calls.append(line)
            return "blocked"

        with patch.object(lead_wake, "_reset", return_value=replace(reset, send=refuse)):
            for _ in range(5):
                self.t += lead_reset_state.CLAIM_AGE
                self.step()
        self.assertEqual(calls, ["/clear"] * lead_reset_state.RETRY_LIMIT)
        self.assertEqual(self.item()["phase"], "failed")
        self.clear()
        self.assertTrue(self.step())
        self.fresh()
        with patch.object(lead_wake, "_reset", return_value=replace(reset, send=refuse)):
            for _ in range(5):
                self.t += lead_reset_state.CLAIM_AGE
                self.step()
        self.assertEqual(calls[3:], [reset.line(Action.LEAD_RESTORE, "lead")] * lead_reset_state.RETRY_LIMIT)
        self.assertIn("could not submit the lead restore", self.item()["problem"])
        self.no("may already have run", self.clear, cancel=True)
        self.assertIn(self.file, self.cli("lead-restore"))
        self.assertEqual(self.item()["phase"], "restored")

    def test_uncertain_restore_survives_restart_and_never_replays(self):
        self.ready_team()
        self.clear()
        reset = lead_wake._reset()
        for action in ("/clear", reset.line(Action.LEAD_RESTORE, "lead")):
            with patch.object(lead_wake, "_reset", return_value=replace(reset, send=lambda *a: "uncertain")):
                self.assertTrue(self.step())
                self.assertFalse(self.step())
            if action == "/clear":
                self.no("may already have run", self.clear, cancel=True)
                self.assertIn(self.file, self.cli("lead-restore"))
                self.assertEqual(self.item()["phase"], "clearing")
                self.fresh()
        self.t += lead_reset_state.STALL_AGE
        self.assertFalse(self.step())
        with eng.data() as db:
            shown = lead_wake.LeadWake.status(db, self.t)["resets"]["lead"]
        self.assertEqual(shown["before"]["tokens"], 500)
        self.assertEqual(shown["after"]["tokens"], 0)
        self.assertIn("waiting", shown["problem"])
        self.assertLess(shown["clear_at"], shown["restore_at"])
        self.assertIn("LEAD-RESET lead stalled", Path(self.team, "loop.log").read_text())
        from views.dashboard_parts import lead_part, lead_rows
        import dash
        with patch("time.time", return_value=self.t):
            screen = dash.snapshot()
        self.assertTrue(any("lead reset stalled" in detail for row in lead_part(screen, self.t)[-1] for detail in row.details))
        self.assertTrue(any("500 tokens" in detail for detail in lead_rows(screen, 8, now=self.t)[0].details))
        self.assertIn(self.file, self.cli("lead-restore"))
        self.assertEqual(self.item()["phase"], "restored")
        self.assertEqual(self.sent, [])

    def test_wait_and_pane_wakes_exclude_a_held_schedule_until_restore(self):
        self.ready_team("codex")
        cfg = eng.team()
        cfg["meta"]["lead"].append("second")
        cfg["limits"]["lead_summary_minutes"] = 2
        eng.write(cfg)
        self.clear()
        self.assertTrue(self.step())
        with eng.data() as db:
            repo = TimedRepo(db)
            item = repo.add("schedule", "example", "lead", self.t, {})
            repo.start(repo.get(item), self.t, "lead", None)
            loop_notices.insert(db, self.t, notice("NOW", "timed lead", None, None, "held", "lead"))
            loop_notices.insert(db, self.t, notice("LATER", "routine", None, None, "ordinary", "lead"))
            self.assertEqual(lead_wake.LeadWake.waiting_notices(db, self.t + 119)[0], 0)
            self.assertEqual(lead_wake.LeadWake.waiting_notices(db, self.t + 120)[0], 1)
        with patch("time.time", return_value=self.t):
            self.no("after aem lead-restore", loop.wait, "lead", hours=0)
            got = loop.wait("second", hours=0)
            self.assertEqual([n["key"] for n in got], ["routine"])
            loop.told(got)
        with eng.data() as db:
            self.assertFalse(read(db, "lead_wakes"))
            self.assertEqual(lead_wake.LeadWake.waiting_notices(db, self.t)[0], 0)
        self.fresh()
        self.assertTrue(self.step())
        self.cli("lead-restore")
        self.assertEqual([n["key"] for n in loop.wait("lead", hours=0)], ["timed lead"])

    def test_durable_fence_preserves_chat_and_schedule_for_only_the_resetting_lead(self):
        self.ready_team("codex")
        cfg = eng.team()
        cfg["meta"]["lead"].append("second")
        cfg["meta"]["lead_panes"]["second"] = "%81"
        cfg["meta"]["lead_agents"]["second"] = "codex"
        eng.write(cfg)
        self.clear()
        self.assertTrue(self.step())
        with eng.data() as db:
            for who in ("lead", "second"):
                chat.run(db, cfg, "ada", "dm", target=who, body="example")
                repo = TimedRepo(db)
                schedule = repo.add("schedule", "example", who, self.t, {})
                repo.start(repo.get(schedule), self.t, who, None)
                loop_notices.insert(db, self.t, notice("NOW", "timed " + who, None, None, "example " + who, "lead"))
            held = lead_reset_state.held_owners(db, self.t)
            self.assertEqual(held, ("lead",))
            self.assertEqual([n["key"] for n in notices.unread(db, False, held=held)], ["timed second"])
        received = []

        def send(cfg, who, seen, line, ready):
            if ready():
                received.append(who)
                return "sent"
            return "blocked"

        io = chat_wake.ChatWakeIO(eng.data, eng.team, eng.folder, lambda: eng.__file__, lambda c: self.pin, lambda c: None, chat.run,
                                  lambda *a: None, lambda c, w, p, s, pin: dict(self.seen, pane=p),
                                  lambda *a: "blocked", send)
        wake = lambda: chat_wake.step(io, eng.team(), None, self.t)
        self.assertEqual(wake(), ["second"])
        self.no("after aem lead-restore", self.cli, "notices")
        self.fresh()
        self.assertTrue(self.step())
        self.assertEqual(wake(), [])
        self.assertIn(self.file, self.cli("lead-restore"))
        self.assertEqual(wake(), ["lead"])
        self.assertEqual(received, ["second", "lead"])
        with eng.data() as db:
            self.assertEqual([n["key"] for n in notices.unread(db, False)], ["timed lead", "timed second"])


for name in dir(baseline.LeadReset):
    if name.startswith("test_"):
        setattr(ManualClear, name, None)
