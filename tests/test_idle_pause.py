"""The idle questions to the lead and the request to pause. Private team, given member states, no terminal."""
import contextlib
from datetime import datetime
import io
import json
import sqlite3
from pathlib import Path
import subprocess
import sys
import threading
import unittest

from test_eng import eng
from test_loop import Loop
from domain.notice import notice
from engine import idle_pause
from store import chat, notices
from store.state import read, value
from store.timed import TimedRepo

ROUND = 15


class IdlePause(Loop):
    def setUp(self):
        super().setUp()
        self.ended = self.add()
        self.gets("ada", self.ended)
        self.done("ada", self.ended)
        self.cfg = eng.team()
        self.states = {who: dict(state="idle", since=self.now - 999, used=0) for who in self.cfg["members"]}
        self.put(mode="live")
        self.read_all()

    def put(self, **items):
        with eng.data() as db:
            for key, item in items.items():
                value(db, key, item)

    def get(self, key):
        with eng.data() as db:
            return read(db, key)

    def read_all(self):
        """The lead reads its inbox."""
        with eng.data() as db:
            notices.mark_read(db, eng.col(db, "SELECT id FROM notice WHERE told IS NULL"), self.now)

    def observed(self, later=ROUND):
        """What one completed round does: it saves the states, then keeps what observe() returns."""
        self.now += later
        with eng.data() as db:
            value(db, "states", self.states)
            value(db, "beat", self.now)
            found = idle_pause.observe(db, self.cfg, self.states, self.now)
            if found:
                self.assertEqual((found["mark"], found["helper"], found["types"]), ("NOW", "lead", None))
                self.assertEqual(idle_pause.loop_notices.insert(db, self.now, found), 1)     # its key is new
        return found

    def confirm(self, ident, who="lead"):
        with eng.data() as db:
            return idle_pause.confirm(db, self.cfg, who, ident, self.now)

    def asked(self):
        """The number of the next question, which the lead has read."""
        found = self.observed() or self.observed()
        self.assertIsNotNone(found)
        with eng.data() as db:          # only what is for the lead. Actions stay
            notices.mark_read(db, eng.col(db, "SELECT id FROM notice WHERE told IS NULL AND types IS NULL"), self.now)
        return self.number(found)

    def number(self, found):
        n = self.get(idle_pause.KEY)["open"]
        self.assertIn(f"aem idle-confirm {n} --from lead", found["text"])
        return n

    def silent(self, rounds=3, later=ROUND):
        self.assertEqual([self.observed(later) for _ in range(rounds)], [None] * rounds)

    def fresh(self):
        with eng.data() as db:
            idle_pause.reset(db, self.now)

    def episode(self): return idle_pause.idle_rotation.episode("ada", self.states["ada"])

    def count(self): return self.get(idle_pause.KEY)["count"]

    def test_two_replies_to_two_questions_bring_one_request(self):
        first = self.asked()
        self.silent(later=3600)                             # rounds and reading count as nothing
        self.assertEqual(self.count(), 0)
        self.assertIn("1 of 2", self.confirm(first))
        found = self.observed()
        second = self.number(found)
        self.assertNotEqual(first, second)
        self.read_all()
        self.assertIn("2 of 2", self.confirm(second))
        found = self.observed()
        for text in ("pause until further notice", "aem mode off --from lead", "aem mode live --from lead"):
            self.assertIn(text, found["text"])
        self.silent(5, 3600)
        self.assertEqual(self.get("mode"), "live")          # never by itself
        self.no("not open", self.confirm, second)

    def test_what_is_no_valid_reply(self):
        self.no("not open", self.confirm, 1)
        self.observed()
        found = self.observed()
        n = self.number(found)
        self.no("only lead can", self.confirm, n, "ada")
        self.no("not shown yet", self.confirm, n)
        self.read_all()
        for other in (0, n - 1, n + 1):
            self.no("not open", self.confirm, other)
        self.confirm(n)
        self.no("not open", self.confirm, n)
        self.assertEqual(self.count(), 1)

    def test_two_leads_count_once_for_one_question(self):
        self.cfg["meta"]["lead"] = ["lead", "other"]
        self.observed()
        found = self.observed()
        self.assertIn("--from LEAD", found["text"])
        self.read_all()
        n = self.get(idle_pause.KEY)["open"]
        self.confirm(n, "other")
        self.no("not open", self.confirm, n, "lead")
        self.assertEqual(self.count(), 1)

    def test_two_replies_at_once_count_once(self):
        n, start, got = self.asked(), threading.Barrier(2), []
        def reply():
            start.wait(10)
            try:
                got.append(self.confirm(n))
            except eng.No as e:
                got.append(e)
        threads = [threading.Thread(target=reply) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual((len(got), sum(isinstance(g, str) for g in got), self.count()), (2, 1, 1))

    def test_work_that_comes_with_the_reply_wins(self):
        """The reply and the new task take the same lock. Whichever is second sees the first."""
        n, start, got = self.asked(), threading.Barrier(2), []
        def reply():
            start.wait(10)
            try:
                got.append(self.confirm(n))
            except eng.No as e:
                got.append(e)
        t = threading.Thread(target=reply)
        t.start()
        start.wait(10)
        self.add()
        t.join(20)
        self.assertEqual(len(got), 1)
        self.silent()
        self.assertEqual(self.count(), 0)

    def test_no_question_in_a_new_team_or_right_after_the_work(self):
        self.assertIsNone(self.observed())                  # one idle round alone is no proof
        self.assertIsNone(self.observed(0))                 # the same round again is no other one
        with eng.data() as db:
            db.execute("UPDATE task SET state = 'READY'")
        self.silent()
        self.new_team("two")
        self.put(mode="live")
        self.silent(5, 3600)

    def each(self, change, why, resets):
        """The condition stops the question and the reply. Work also ends the count."""
        n = self.asked()
        self.confirm(n)
        n = self.number(self.observed())
        self.read_all()
        saved = json.loads(json.dumps(self.states)), json.loads(json.dumps(self.cfg))
        back = change()
        self.put(states=self.states)
        self.no(why, self.confirm, n)
        self.silent()
        self.assertEqual((self.count(), self.get(idle_pause.KEY)["open"]), (0 if resets else 1, None))
        back() if back else None
        self.states, self.cfg = saved
        self.put(states=self.states)
        self.no("not open", self.confirm, n)
        if resets:
            self.asked()
        else:                               # the blocked reply is not forgotten: one new question, and the first reply still counts
            self.read_all()
            again = self.number(self.observed())
            self.assertGreater(again, n)
            self.silent()
            self.read_all()
            self.assertIn("2 of 2", self.confirm(again))
        self.fresh()

    def test_open_work_ends_the_count(self):
        def member(**s): return lambda: self.states["ada"].update(s)
        def task(state):
            def change():
                no = self.add()
                with eng.data() as db:
                    db.execute("UPDATE task SET state = ?, member = ? WHERE id = ?", (state, None if state == "READY" else "ada", no))
                def back():
                    with eng.data() as db:
                        db.execute("UPDATE task SET state = 'DROPPED' WHERE id = ?", (no,))
                return back
            return change
        def until():
            self.put(untils={"1": dict(id=1, member="ada", ended=None)})
            return lambda: self.put(untils={})
        def job_decision():
            self.put(job_watch={"1": dict(notice="example", item=1, owner="ada", name="example", detail="example",
                                          escalated=True, escalated_at=self.now, closed=False)})
            return lambda: self.put(job_watch={})
        def unread_chat():
            with eng.data() as db:
                chat.ensure(db)
                no = chat.add(db, "dm", pair=("ada", "ben"))
                for who in ("ada", "ben"):
                    db.execute("INSERT INTO chat_member (chat, who, joined, since, seen) VALUES (?,?,1,0,0)", (no, who))
                db.execute("INSERT INTO chat_message (chat, sender, body, at) VALUES (?,'ben','example',1)", (no,))
            def back():
                with eng.data() as db:
                    db.execute("UPDATE chat_member SET seen = 9")
            return back
        def timed(kind, **trigger):
            def change():
                with eng.data() as db:
                    no = TimedRepo(db).add(kind, "example", "lead", self.now + 9e6, dict(trigger=dict(kind="every", value="1h", **trigger)))
                def back():
                    with eng.data() as db:
                        TimedRepo(db).change(no, "done")
                return back
            return change
        for change, why in ((member(state="busy"), "ada is busy"), (member(state="shell"), "ada is shell"),
                            (member(state="waiting"), "ada is waiting"), (member(timer_end=self.now + 9e6), "ada has a timer"),
                            *((task(state), f"is {state}") for state in ("READY", "RUNNING", "WAITS", "RED")),
                            (unread_chat, "ada has unread chat"), (job_decision, "a job needs a decision"), (until, "waits for a log"), (timed("job"), "job . is active"), (timed("schedule"), "schedule . is active"),
                            (timed("monitor", max_runs=3), "monitor . is active"), (timed("monitor", until=9e9), "monitor . is active")):
            with self.subTest(why=why):
                self.each(change, why, True)

    def test_what_is_uncertain_holds_the_question_and_the_reply(self):
        def member(**s): return lambda: self.states["ada"].update(s)
        def kept(**items):
            def change():
                self.put(**items)
                return lambda: self.put(**{key: {} for key in items})
            return change
        def unread(types=None):
            def change():
                with eng.data() as db:
                    idle_pause.loop_notices.insert(db, self.now, notice("ACT" if types else "NOW", f"example {types} {self.episode()}", "ada" if types else None,
                                                                        None, "example", "lead", types))
                return self.read_all
            return change
        for change, why in ((lambda: self.states.pop("ada") and None, "ada is unknown"), (member(state="gone"), "ada is gone"),
                            (member(state="unreadable"), "ada is unreadable"), (member(draft="x"), "text or a dialog"),
                            (kept(idle_rotation={"ada": dict(phase="clearing", at=1)}), "saved or cleared"),
                            (kept(clear_contexts={"ada": dict(typed=2.0, used=1, confirmed=1.0)}), "saved or cleared"),
                            (kept(ready_assignments={"ada": dict(task=1, at=1.0)}), "about to get work"),
                            (kept(timed_wakes={"ada": "x"}), "about to get work"),
                            (kept(refresh_active=dict(who="ada", role="member", process=[1, [1, 1]], at=1)), "a refresh"),
                            (kept(lead_resets={"lead": dict(phase="clearing", at=self.now, clear_at=self.now)}), "a lead clear"),
                            (kept(round_send_claims={"1": "x"}), "a delivery"),
                            (kept(chat_wakes={"ada": dict(status="sending")}), "a delivery"),
                            (unread(), "unread notices"), (unread("end-wait"), "not delivered yet"), (unread("clear"), "not delivered yet")):
            with self.subTest(why=why):
                self.each(change, why, False)

    def test_work_between_two_rounds_ends_the_count(self):
        def task():
            no = self.add()
            with eng.data() as db:
                db.execute("UPDATE task SET state = 'DROPPED' WHERE id = ?", (no,))
        def ticket():
            with eng.data() as db:
                idle_pause.loop_notices.insert(db, self.now, notice("NOW", "timed example", None, None, "example", "lead"))
            self.read_all()
        for name, change in dict(task=task, ticket=ticket, prompt=lambda: self.put(busy_after_idle={"ada": self.now})).items():
            with self.subTest(name=name):
                self.confirm(self.asked())
                n = self.number(self.observed())
                self.read_all()
                change()
                self.no("work since the question", self.confirm, n)
                self.silent(1)
                self.assertEqual(self.count(), 0)
                self.asked()
                self.fresh()

    def test_a_change_of_the_roster_ends_the_count_and_out_members_do_not_matter(self):
        self.confirm(self.asked())
        self.cfg["members"]["ada"]["out"] = "away"
        self.states["ada"]["state"] = "busy"
        self.silent(1)
        self.assertEqual(self.count(), 0)
        self.confirm(self.asked())
        for m in self.cfg["members"].values():
            m["out"] = "away"
        self.silent(5, 3600)

    def test_the_standing_monitor_is_no_work(self):
        with eng.data() as db:
            no = TimedRepo(db).add("monitor", "example", "lead", self.now, dict(trigger=dict(kind="every", value="15s", until=None, max_runs=None)))
        self.confirm(self.asked())
        with eng.data() as db:
            repo = TimedRepo(db)
            repo.start(repo.get(no), self.now, "x", "log")     # it polls during the check
        self.number(self.observed())

    def test_old_actions_that_were_never_typed_do_not_block(self):
        """They stay in the history: for an ended task, an earlier session, replaced by a later line, or before the member's last turn."""
        def later():
            with eng.data() as db:
                idle_pause.loop_notices.insert(db, self.now - 500, notice("ACT", "example later", "ada", None, "example", "", "next"))
                db.execute("UPDATE notice SET typed = ?, told = ? WHERE key = 'example later'", (self.now - 400, self.now - 400))
        for name, key, types, who, task, more in (
                ("ended task", f"next ada {self.ended} choice 1", "next", "ada", self.ended, None),
                ("earlier session", "idle-clear ada 5 earlier", "clear", "ada", None, None),
                ("no session", "idle-clear ada 6 ", "clear", "ada", None, None),
                ("direct clear", "clear-direct ada 7 earlier", "clear", "ada", None, None),
                ("former member", "example", "end-wait", "gone", None, None),
                ("a later turn", "example", "end-wait", "ada", None, lambda: self.put(busy_after_idle={"ada": self.now - 400})),
                ("a later line", "example", "end-wait", "ada", None, later)):
            with self.subTest(name=name):
                with eng.data() as db:
                    self.assertEqual(idle_pause.loop_notices.insert(db, self.now - 500, notice("ACT", key, who, task, "example", "", types)), 1)
                more() if more else None
                self.confirm(self.asked())
                self.number(self.observed())
                with eng.data() as db:
                    row = idle_pause.loop_notices.by_key(db, key)
                    self.assertEqual((row["typed"], row["told"]), (None, None))
                    db.execute("DELETE FROM notice WHERE key IN (?, 'example later')", (key,))
                    value(db, "busy_after_idle", {})
                self.fresh()

    def test_a_clear_of_this_idle_time_is_still_to_come(self):
        with eng.data() as db:
            for key in ("idle-clear ada 5 earlier", f"idle-clear {self.episode()}"):
                idle_pause.loop_notices.insert(db, self.now, notice("ACT", key, "ada", None, "example", "", "clear"))
        self.silent(5)
        with eng.data() as db:
            idle_pause.loop_notices.mark_typed(db, idle_pause.loop_notices.by_key(db, f"idle-clear {self.episode()}")["id"], self.now)
        self.assertIsNotNone(self.observed())

    def test_a_real_poll_of_the_standing_monitor_changes_nothing(self):
        script = Path(self.dir, "poll.py")
        script.write_text("print('same')\n")
        cfg = eng.team()
        gate = Path(self.dir, "gate.py")
        gate.write_text("import sys, os\nos.execvp(sys.argv[1], sys.argv[1:])")
        cfg["meta"]["shell_gate"] = [sys.executable, str(gate)]
        eng.config("lead", json.dumps(cfg))
        self.cfg = eng.team()
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main(["monitor", "add", "--from", "lead", "--dir", self.team, "--name", "example", "--every", "15s",
                      "--wake-match", "ticket", "--", sys.executable, str(script)])
        runner = eng.loop.JobRunner(eng.folder(), eng.loop.timed_notice, eng.loop.machine_blocked)
        self.addCleanup(lambda: [child.wait(timeout=10) for child in runner.children])
        def poll():
            """Until one more run has ended."""
            def ended():
                with eng.data() as db:
                    return eng.col(db, "SELECT count(*) FROM job_run WHERE ended IS NOT NULL")[0]
            before, self.now = ended(), self.now + 16
            end = datetime.now().timestamp() + 15
            while ended() == before:
                eng.loop.run_timed(self.now, runner)
                self.assertLess(datetime.now().timestamp(), end)
                threading.Event().wait(.05)
        poll()
        n = self.asked()
        poll()
        self.confirm(n)
        poll()
        n = self.number(self.observed())
        self.read_all()
        poll()
        self.put(beat=self.now)
        self.assertIn("2 of 2", self.confirm(n))
        script.write_text("print('a ticket')\n")
        poll()
        self.read_all()
        self.assertIsNone(self.observed())                  # the lead was told something: zero again
        self.assertEqual(self.count(), 0)

    def test_unread_questions_are_withdrawn_when_work_comes(self):
        self.observed()
        self.assertIsNotNone(self.observed())
        self.states["ada"]["state"] = "busy"
        self.silent(1)
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT key FROM notice WHERE told IS NULL AND key LIKE 'idle pause %'"), [])

    def test_a_request_is_withdrawn_and_can_come_again(self):
        for _ in range(2):
            self.confirm(self.asked())
            self.number(self.observed())
            self.read_all()
            self.confirm(self.get(idle_pause.KEY)["open"])
            self.assertIn("further notice", self.observed()["text"])
            self.states["ada"]["state"] = "busy"
            self.silent(1)
            with eng.data() as db:
                self.assertEqual(eng.col(db, "SELECT key FROM notice WHERE told IS NULL AND key LIKE 'idle pause %'"), [])
            self.states["ada"]["state"] = "idle"

    def test_a_loop_that_is_not_live_asks_nothing(self):
        for mode in ("dry", "off"):
            self.put(mode=mode)
            self.silent(4, 3600)
        self.assertIsNone(self.get(idle_pause.KEY))

    def test_real_rounds_and_commands_from_the_question_to_the_pause(self):
        """The round passes its own copy of the settings. The reply reads them from the disk."""
        def rounds(n, later=ROUND):
            return [row for _ in range(n) for row in self.round(later) if "idle-confirm" in row[3] or "further notice" in row[3]]
        def listed():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                eng.main(["notices", "--from", "lead", "--dir", self.team])
            return out.getvalue()
        def settle():
            for _ in range(8):              # other notices of an idle team come first
                if found := rounds(1, 3600):
                    return found
                listed()
        self.states = {}
        for who in self.cfg["members"]:
            self.set(who, ago=60)
        self.assertEqual(len(settle()), 1)
        for n in (1, 2):
            self.assertIn(f"aem idle-confirm {n} --from lead", listed())
            self.assertIn(f"{n} of 2", eng.do("idle-confirm", "lead", {"ident": n}))
            found = rounds(3)
            self.assertEqual(len(found), 1, found)
        self.assertIn("aem mode off --from lead", listed())
        self.assertEqual(rounds(5), [])
        self.assertEqual(self.get("mode"), "live")
        eng.do("mode", "lead", {"mode": "off"})
        self.assertEqual((rounds(5, 3600), self.count()), ([], 0))

    def test_only_a_live_loop_asks_and_a_new_mode_starts_again(self):
        n = self.asked()
        self.confirm(n)
        n = self.number(self.observed())
        self.read_all()
        for mode in ("dry", "off"):
            self.put(mode=mode)
            self.no("not live", self.confirm, n)
            self.silent(2, 3600)
        with eng.data() as db:
            idle_pause.reset(db, self.now)
        self.put(mode="live")
        self.no("not open", self.confirm, n)
        self.assertIsNone(self.observed())
        self.assertGreater(self.asked(), n)
        self.assertEqual(self.count(), 0)

    def test_a_reply_needs_a_recent_round(self):
        n = self.asked()
        self.now += idle_pause.STALE + 1
        self.no("no recent round", self.confirm, n)
        n = self.number(self.observed())
        self.read_all()
        self.confirm(n)

    def test_the_state_outlives_a_restart(self):
        """Everything is in the database: another connection goes on where the first ended, and a lost round counts for nothing."""
        n = self.asked()
        with self.assertRaises(KeyboardInterrupt), eng.data() as db:
            idle_pause.confirm(db, self.cfg, "lead", n, self.now)
            raise KeyboardInterrupt
        self.assertEqual(self.count(), 0)
        self.confirm(n)
        raw = sqlite3.connect(Path(self.team, "eng.db")).execute("SELECT raw FROM state_extension WHERE name = 'idle_pause'").fetchone()
        self.assertEqual(json.loads(raw[0])["count"], 1)
        n = self.number(self.observed())
        self.read_all()
        self.put(beat=datetime.now().timestamp())           # the other process has the real clock
        run = [sys.executable, eng.__file__, "idle-confirm", str(n), "--from", "lead", "--dir", self.team]
        first, again = (subprocess.run(run, capture_output=True, text=True, timeout=30) for _ in range(2))
        self.assertIn("2 of 2", first.stdout, first.stderr)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(self.count(), 2)
        add = [sys.executable, eng.__file__, "add", "example", "--kind", "read", "--from", "lead", "--dir", self.team]
        self.assertIn("further notice", self.observed()["text"])
        done = subprocess.run(add, capture_output=True, text=True, timeout=30)     # the unread request is obsolete now
        self.assertEqual(done.returncode, 0, done.stderr)
        self.silent()
        self.assertEqual(self.count(), 0)
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT key FROM notice WHERE told IS NULL AND key LIKE 'idle pause %'"), [])


if __name__ == "__main__":
    unittest.main()
