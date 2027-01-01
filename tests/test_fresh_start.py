"""A cleared Codex member whose thread was never saved starts anew in its own shell. Private team, tmux and stand-ins."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time
import uuid
from unittest.mock import patch

from test_eng import eng         # first: it makes the modules of AEM importable
from agents import resume
from agents.claude_probe import process_started_at
from engine import assistant_refresh as claims, idle_rotation, member_refresh, session_activity
from store import loop_notices, reports
from store.state import read, value
import team_launch
import test_member_refresh as base


def thread(at):
    """A UUIDv7 of this time, as Codex names its threads."""
    return str(uuid.UUID(int=int(at * 1000) << 80 | 7 << 76 | 2 << 62 | uuid.uuid4().int & (1 << 60) - 1))


def began(session):
    return (uuid.UUID(session).int >> 80) / 1000


class FreshStart(base.CodexRefresh):
    def cleared(self):
        """A verified managed clear as the rotation records it, with its handoff queued for the next task."""
        self.record = team_launch.records()["panes"]["one"]
        self.before_clear, self.new = thread(time.time() - 100), None
        self.shown = {}                 # changes to what the member shows
        self.sessions = self.root / ".codex/sessions/2030/01/01"
        self.save(self.before_clear)
        self.handoff = self.root / "handoff.md"
        self.handoff.write_text("go on here")
        self.key, asked = "idle-clear one 1 x", time.time()
        self.session, now = thread(asked + .01), asked + .02
        time.sleep(.03)
        with eng.data() as db:
            loop_notices.insert(db, asked, dict(mark="ACT", key=self.key, member="one", task=None, text="", helper="", types="clear"))
            loop_notices.mark_typed(db, loop_notices.by_key(db, self.key)["id"], now)
            reports.message(db, "one", f"Your context was cleared. Read your handoff first: {self.handoff}")
            idle_rotation.remember(db, "one", dict(
                phase="cleared", at=now, epoch=now, key=self.key, session=self.session, before=self.before_clear, pane=self.pane,
                info=["handoff", str(self.handoff)], file_identity=idle_rotation.file_identity(str(self.handoff))))
            # The used session, its work, and then what the rounds after the clear add.
            value(db, "session_work", {"members": {"one": dict(session=self.before_clear, agent="codex", start=asked - 90, floor=asked - 90, known=True,
                                                               seen=asked - 1, prompted=True, work=asked - 50)}, "worked": [self.before_clear]})
        self.round()
        look = patch("engine.integration_restart._observe", self.observe)
        look.start()
        self.addCleanup(look.stop)

    def observe(self, io, source, db, cfg, who, record):
        """What native Codex shows under older shell output: a dated startup view, but no word about prompts."""
        session = self.session
        if record["pid"] != self.record["pid"]:
            session = self.new = self.new or thread(process_started_at(record["birth"]) + .01)
            time.sleep(.02)
        return {**dict(state="idle", agent="codex", since=1, used=0, session=session, reset_blank=False, _codex_start=began(session),
                       model="large", effort="high", _model_identity=[record["pid"], record["birth"]]), **self.shown}

    def round(self, **shown):
        """What one normal round keeps of its look at the member."""
        record = team_launch.records()["panes"]["one"]
        with eng.data() as db:
            s = {**self.observe(None, None, db, None, "one", record), **shown}
            s["_rotation_process"] = s.pop("_model_identity")
            session_activity.observe(db, {"one": s}, time.time())
            idle_rotation.observe(db, eng.team(), "one", s, time.time(), None, None)

    def save(self, session=None, text="{}\n"):
        self.sessions.mkdir(parents=True, exist_ok=True)
        file = self.sessions / f"rollout-2030-01-01T00-00-00-{session or self.session}.jsonl"
        file.write_text(text)
        return file

    def entry(self):
        with eng.data() as db:
            return idle_rotation.entry(db, "one")

    def refreshed(self, runs=2):
        """One new process in the same shell, started by the member's normal line, with the handoff still queued."""
        self.until(lambda: self.step() or not self.held())
        after = team_launch.records()["panes"]["one"]
        self.assertEqual((after["pane"], after["shell"]), (self.record["pane"], self.record["shell"]))
        self.assertNotEqual(after["pid"], self.record["pid"])
        self.assertTrue(team_launch.owned(eng.team(), "one", self.pane))
        self.assertEqual(len(self.runs()), runs)
        self.assertEqual(self.runs()[-1], self.runs()[0])
        self.assertNotIn("resume", self.runs()[-1])
        self.assertEqual((self.notices(), self.stage(), self.failures()), ([], None, {}))
        item = self.entry()
        self.assertEqual((item["session"], item["before"], item["phase"]), (self.new, self.before_clear, "cleared"))
        with eng.data() as db:
            self.assertTrue(idle_rotation.refresh_handoff(db, "one", item))
            self.assertFalse(read(db, "lead_send_active"))

    # --- the way through
    def test_it_starts_anew_and_keeps_its_handoff_for_the_next_task(self):
        self.cleared()
        self.assertIn("eligible", eng.status()["refresh"]["one"])
        self.claim()
        self.refreshed()
        for _ in range(2):
            self.step()
        self.assertEqual((self.held(), len(self.runs())), (None, 2))
        self.add("next job", only=["one"])
        self.assertIn(str(self.handoff), eng.next_task("one"))

    def test_a_saved_thread_is_still_resumed(self):
        self.cleared()
        self.save()
        self.claim()
        self.new = self.session
        self.until(lambda: self.step() or not self.held())
        self.assertEqual((self.runs()[1][-1], self.runs()[1].count("resume"), self.notices()), (self.session, 1, []))

    def test_a_thread_saved_after_the_claim_is_resumed(self):
        self.cleared()
        self.claim()
        self.save()
        self.new = self.session
        self.until(lambda: self.step() or not self.held())
        self.assertEqual((self.runs()[1][-1], self.notices()), (self.session, []))

    # --- refusals, all before any signal
    def test_what_is_on_disk_must_prove_that_it_was_never_saved(self):
        self.cleared()
        self.assertTrue(resume.codex_absent(self.session, self.before_clear))
        known = self.sessions / f"rollout-2030-01-01T00-00-00-{self.before_clear}.jsonl"
        def empty(): self.save(text=""); return self.sessions.joinpath(f"rollout-2030-01-01T00-00-00-{self.session}.jsonl").unlink
        def other_kind():
            file = self.sessions / f"{self.session}.jsonl.part"
            file.write_text("x")
            return file.unlink
        def archived():
            file = self.root / ".codex/archived_sessions" / f"rollout-{self.session}.jsonl"
            file.parent.mkdir(exist_ok=True)
            file.write_text("x")
            return file.unlink
        def unreadable():
            folder = self.root / ".codex/sessions/2031"
            folder.mkdir()
            folder.chmod(0)
            return lambda: (folder.chmod(0o700), folder.rmdir())
        def linked():
            link = self.root / ".codex/sessions/link"
            link.symlink_to(self.root)
            return link.unlink
        def similar():
            known.rename(other := self.sessions / f"rollout-x-{self.before_clear}.jsonl")
            return lambda: other.rename(known)
        def wrong_home():
            known.rename(self.root / "away")
            return lambda: (self.root / "away").rename(known)
        for change in (empty, other_kind, archived, unreadable, linked, similar, wrong_home):
            with self.subTest(change=change.__name__):
                back = change()
                self.waits()
                back()
        self.claim()

    def test_what_the_member_shows_must_be_unused_and_certain(self):
        self.cleared()
        self.write("states", {"one": dict(state="idle", session=self.session)})
        for shown in (dict(_codex_start=None), dict(_codex_start=began(self.session) - 1), dict(_model_identity=None),
                      dict(background=True), dict(hook_state="busy")):
            with self.subTest(shown=shown):
                self.shown = shown
                self.waits()
        self.shown = {}
        with eng.data() as db:
            work = read(db, "session_work")
        for used in (dict(prompted=True), dict(work=time.time() + 1)):
            with self.subTest(used=used):
                self.write("session_work", {**work, "members": {"one": {**work["members"]["one"], **used}}})
                self.waits()
        self.write("session_work", work)
        for old in (dict(state="busy"), dict(state="idle", draft="x"), dict(state="idle", background=True)):
            with self.subTest(old=old):
                self.write("states", {"one": dict(old, session=self.session)})
                with self.no_signal():
                    self.step()
                self.assertIsNone(self.held())
        self.write("states", {})
        self.shown = dict(model="small")        # chosen in the old session. The new one would not have it
        self.waits()
        self.shown = {}
        self.claim()

    def test_the_clear_and_its_handoff_must_be_verified(self):
        self.cleared()
        item = self.entry()
        self.handoff.write_text("changed")
        self.waits()
        with eng.data() as db:
            idle_rotation.remember(db, "one", item := dict(item, file_identity=idle_rotation.file_identity(str(self.handoff))))
            idle_rotation.remember(db, "one", dict(item, process=[1, [1, 1]]))
        self.waits()
        with eng.data() as db:
            idle_rotation.remember(db, "one", item)
            at = loop_notices.by_key(db, self.key)["at"]
            db.execute("UPDATE notice SET at = 1 WHERE key = ?", (self.key,))      # before this process began
        self.waits()
        with eng.data() as db:
            db.execute("UPDATE notice SET at = ? WHERE key = ?", (at, self.key))
        self.claim()

    def test_changes_after_the_claim_only_put_it_off(self):
        self.cleared()
        item = self.entry()
        def handoff(db): self.handoff.write_text("other")
        def empty(db): self.save(text="")
        def effort(db): self.shown = dict(effort="low")
        for change, why in ((handoff, "handoff is not verified"), (empty, "not certain"), (effort, "changed before the stop")):
            with self.subTest(change=change.__name__):
                self.claim()
                self.at_second(claims, "probe", change, why)
                self.shown = {}
                self.sessions.joinpath(f"rollout-2030-01-01T00-00-00-{self.session}.jsonl").unlink(missing_ok=True)
                with eng.data() as db:
                    item = idle_rotation.remember(db, "one", dict(item, file_identity=idle_rotation.file_identity(str(self.handoff))))
        self.claim()
        self.refreshed()

    def test_the_native_startup_view_counts_under_older_output(self):
        from agents.codex import _identity
        from test_codex_startup_art import ready_frame
        session = thread(time.time())
        cfg = eng.team()
        for history in (0, 1, 16):
            seen = _identity(ready_frame(session), "idle", history)
            self.assertEqual((seen["reset_blank"], resume.begun(cfg, "one", seen)), (history == 0, began(session)))
        random = session[:14] + "4" + session[15:]          # the same time bits, but no UUIDv7
        for bad in (dict(user_prompt=True), dict(session=random), dict(session=None), dict(_model_identity=None)):
            self.assertIsNone(resume.begun(cfg, "one", {**seen, **bad}))
        cfg["members"]["one"].pop("agent")
        self.assertIsNone(resume.begun(cfg, "one", seen))

    def test_no_folder_walk_holds_the_write_lock(self):
        """Another writer can always get in while the saved threads are walked."""
        self.cleared()
        real, walks = os.walk, []
        def walk(*args, **kw):
            with closing(sqlite3.connect(Path(self.team, "eng.db"), timeout=0, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ROLLBACK")
            walks.append(1)
            return real(*args, **kw)
        with patch("agents.resume.os.walk", walk):
            self.claim()
            self.refreshed()
        self.assertGreaterEqual(len(walks), 5)      # the claim, both looks before the stop, before the line, and the new thread

    def test_only_codex_has_such_a_proof(self):
        cfg = eng.team()
        self.cleared()
        self.assertTrue(resume.absent(cfg, "one", self.session, self.before_clear))
        pair = self.session, self.before_clear
        self.assertTrue(resume.absent(cfg, "one", *pair, pair))
        for proven in ((), (self.session, self.session), (self.before_clear, self.before_clear)):
            self.assertFalse(resume.absent(cfg, "one", *pair, proven))
        for agent in ("claude", "agy"):
            cfg["members"]["one"]["agent"] = agent
            self.assertFalse(resume.absent(cfg, "one", self.session, self.before_clear))

    # --- the loop ends around each side effect
    def test_lost_before_the_signal_sends_none_later(self):
        self.cleared(); self.claim()
        self.crash((member_refresh.os, "kill"), before=True)
        with self.no_signal():
            self.step()
            with self.later():
                self.step()
        self.assertTrue(self.alive())
        self.failed("did not end after the stop signal")

    def test_lost_after_the_signal_or_before_the_line(self):
        for target, before in (((member_refresh.os, "kill"), False), ((team_launch, "_run"), True)):
            with self.subTest(target=target[1]):
                self.setup_again() if target[1] == "_run" else self.cleared()
                self.claim()
                self.crash(target, before=before)
                self.until(lambda: not self.alive())
                self.refreshed(runs=len(self.runs()) + 1)

    def setup_again(self):
        """The refreshed member is old and cleared once more."""
        with eng.data() as db:
            db.execute("DELETE FROM notice")
            db.execute("DELETE FROM message")
        self.cleared()
        real = claims.age
        old = patch.object(claims, "age", lambda process, now: real(process, now) + claims.MAX_AGE * (process[0] == self.record["pid"]))
        old.start()
        self.addCleanup(old.stop)

    def test_lost_while_typing_is_never_typed_again(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_type"), before=True)
        self.step()
        with self.later():
            self.step()
        self.failed("may have been submitted")
        self.assertEqual(len(self.runs()), 1)

    def test_lost_after_submission_takes_its_own_process_back(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_record"), before=True)
        self.until(lambda: len(self.runs()) == 2)
        self.refreshed()

    def test_lost_after_the_start_still_knows_the_choice(self):
        """A round may see the new thread before the member is given back."""
        self.cleared(); self.claim()
        self.step()
        self.assertEqual((self.stage(), self.held()["fresh"]["item"]["session"]), (None, self.session))
        self.crash((claims, "release"), before=True, fenced=False)
        self.round(session=None, _codex_start=None, state="gone")
        self.round()
        self.assertEqual((self.entry().get("phase"), self.entry()["session"]), (None, self.new))
        self.refreshed()

    # --- what the new process must show
    def test_the_new_process_must_show_a_new_unused_thread(self):
        self.cleared(); self.claim()
        self.step()
        self.round()
        new, early = self.new, thread(process_started_at(team_launch.records()["panes"]["one"]["birth"]) - 1)
        for shown, why in ((dict(session=self.session), "new, unused"), (dict(session=self.before_clear), "new, unused"),
                           (dict(session=None), "new, unused"), (dict(session=early, _codex_start=began(early)), "new, unused"),
                           (dict(_codex_start=None), "new, unused"), (dict(_codex_start=began(new) + 1), "new, unused"), (dict(user_prompt=True), "new, unused"),
                           (dict(background=True), "new, unused"), (dict(model="small"), "model changed"), (dict(effort="low"), "effort changed")):
            with self.subTest(shown=shown):
                self.shown = shown
                self.step()
                self.assertEqual((self.held()["who"], self.notices()), ("one", []))
        with self.later():
            self.step()
        self.failed("effort changed from high to low")
        self.assertEqual((len(self.runs()), self.new), (2, new))

    def test_a_new_thread_that_was_saved_is_not_taken_for_an_unused_one(self):
        self.cleared(); self.claim()
        self.step()
        self.round()
        file = self.save(self.new)
        self.step()
        self.assertEqual(self.held()["who"], "one")
        file.unlink()
        self.refreshed()

    def test_a_thread_saved_during_the_stop_is_resumed(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_run"), before=True)
        self.assertEqual(self.stage(), "stopped")
        file = self.save(text="")               # neither saved nor absent
        self.step()
        self.assertEqual((self.stage(), self.held()["who"], len(self.runs())), ("stopped", "one", 1))
        file.write_text("{}\n")
        self.new = self.session
        self.crash((team_launch, "_record"), before=True)       # the changed choice outlasts the loop too
        self.until(lambda: len(self.runs()) == 2)
        self.until(lambda: self.step() or not self.held())
        self.assertEqual((self.runs()[1][-1], len(self.runs()), self.notices()), (self.session, 2, []))

    def test_a_handoff_that_changes_during_the_restart_is_told(self):
        self.cleared(); self.claim()
        self.step()
        self.handoff.write_text("other")
        self.step()
        self.assertEqual(self.held()["who"], "one")
        with self.later():
            self.step()
        self.failed("handoff changed during the restart")


# Only its own tests run here.
for _name in dir(base.CodexRefresh):
    if _name.startswith("test_") and _name not in vars(FreshStart):
        setattr(FreshStart, _name, None)


if __name__ == "__main__":
    import unittest
    unittest.main()
