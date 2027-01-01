"""A fresh member start may rely on a cleared entry only while its handoff is intact."""
import os
from unittest.mock import patch

import test_idle_rotation
from engine import idle_rotation
from test_eng import eng


class Handoff(test_idle_rotation.Rotation):
    def cleared(self):
        task = self.add(side=True, only=["ada"])
        self.gets("ada", task)
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done("ada", task)
        self.set("ada", used=100, cache_ends=self.now + 100)
        self.round(50)
        self.set("ada", session="fresh", user_prompt=False)
        self.round(1)
        self.assertEqual(self.phase(), "cleared")

    def check(self, **changed):
        with eng.data() as db:
            item = idle_rotation.entry(db, "ada")
            if changed:
                item = idle_rotation.remember(db, "ada", {**item, **changed})
            return idle_rotation.refresh_handoff(db, "ada", item)

    def legacy(self):
        with eng.data() as db:
            item = idle_rotation.entry(db, "ada")
            del item["info"], item["file_identity"]
            idle_rotation.remember(db, "ada", item)

    def sql(self, query, *args):
        with eng.data() as db:
            db.execute(query, args)

    def test_verified_clear_keeps_evidence_and_message(self):
        self.cleared()
        before = self.inbox()
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["info"], ["report", self.file])
        self.assertTrue(self.check())
        self.assertTrue(self.check())
        self.assertEqual(self.inbox(), before)
        self.assertIn(f"Your last report: {self.file}", eng.next_task("ada"))
        self.assertFalse(self.check())

    def test_changed_empty_or_missing_file_is_refused(self):
        self.cleared()
        with open(self.file, "a") as f:
            f.write("more")
        self.assertFalse(self.check())
        open(self.file, "w").close()
        self.assertFalse(self.check())
        os.remove(self.file)
        self.assertFalse(self.check())

    def test_message_must_still_name_the_same_file(self):
        self.cleared()
        self.sql("UPDATE message SET text = text || '.other'")
        self.assertFalse(self.check())
        self.sql("DELETE FROM message")
        self.assertFalse(self.check())

    def test_work_or_another_clear_after_the_reset_is_refused(self):
        self.cleared()
        with eng.data() as db:
            stale = idle_rotation.entry(db, "ada")
            self.assertFalse(idle_rotation.refresh_handoff(db, "ada", {**stale, "session": "other"}))
        self.assertTrue(self.check())
        self.store(busy_after_idle={"ada": self.now + 1})
        self.assertFalse(self.check())

    def test_entry_that_is_not_the_latest_clear_is_refused(self):
        self.cleared()
        self.sql("INSERT INTO notice (at, mark, key, member, text, helper, types, typed) VALUES (?, 'ACT', 'later', 'ada', '', 0, 'clear', ?)",
                 self.now + 1, self.now + 1)
        self.assertFalse(self.check())

    def test_malformed_evidence_is_refused(self):
        self.cleared()
        with eng.data() as db:
            info = idle_rotation.entry(db, "ada")["info"]
        for bad in (None, "report", ["report"], ["report", None], [["report"], self.file], ["other", self.file],
                    [*info, "extra"]):
            with self.subTest(info=bad):
                self.assertFalse(self.check(info=bad))
        for bad in (None, [], "stamp"):
            with self.subTest(stamp=bad):
                self.assertFalse(self.check(info=info, file_identity=bad))

    def test_key_must_name_this_members_typed_clear(self):
        self.cleared()
        with eng.data() as db:
            key = idle_rotation.entry(db, "ada")["key"]
        for column, bad in (("member", "bob"), ("types", "next"), ("typed", self.now - 1), ("key", "gone")):
            with self.subTest(column=column):
                with eng.data() as db:
                    row = dict(db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone())
                    # Another notice keeps the latest clear time right, so only the named one is wrong.
                    other = {**row, "id": None, "key": "other clear"}
                    db.execute(f"INSERT INTO notice ({','.join(other)}) VALUES ({','.join('?' * len(other))})",
                               tuple(other.values()))
                    db.execute(f"UPDATE notice SET {column} = ? WHERE id = ?", (bad, row["id"]))
                self.assertFalse(self.check())
                with eng.data() as db:
                    db.execute("DELETE FROM notice WHERE key = 'other clear'")
                    db.execute(f"UPDATE notice SET {column} = ? WHERE id = ?", (row[column], row["id"]))
                self.assertTrue(self.check())

    def test_malformed_entry_or_unreadable_path_is_refused(self):
        self.cleared()
        with eng.data() as db:
            good = idle_rotation.entry(db, "ada")
            self.assertFalse(idle_rotation.refresh_handoff(db, "ada", None))
            self.assertFalse(idle_rotation.refresh_handoff(db, "nobody", None))
        for name, bad in (("key", 7), ("at", "soon"), ("at", None)):
            with self.subTest(name=name, bad=bad):
                self.assertFalse(self.check(**{**good, name: bad}))
        self.sql("UPDATE message SET text = ?", "Your context was cleared. Your last report: a\0b")
        self.assertFalse(self.check(**{**good, "info": ["report", "a\0b"]}))

    def test_stat_error_is_refused_for_both_kinds_of_entry(self):
        self.cleared()
        real = os.stat

        def broken(path, *args, **kwargs):
            if path == self.file:
                raise PermissionError(path)
            return real(path, *args, **kwargs)

        with patch("os.stat", broken):
            self.assertFalse(self.check())
        self.legacy()
        self.assertTrue(self.check())
        with patch("os.stat", broken):
            self.assertFalse(self.check())
        self.sql("UPDATE report SET file = ?", "a\0b")
        self.sql("UPDATE message SET text = ?", "Your context was cleared. Your last report: a\0b")
        self.assertFalse(self.check())
        os.remove(self.file)
        self.assertFalse(self.check())

    def test_older_entry_refuses_an_empty_report(self):
        self.cleared()
        self.legacy()
        open(self.file, "w").close()
        os.utime(self.file, (self.now - 1, self.now - 1))
        self.assertFalse(self.check())

    def test_saved_handoff_message(self):
        self.cleared()
        self.sql("UPDATE message SET text = ?", f"Your context was cleared. Read your handoff first: {self.file}")
        self.assertTrue(self.check(info=["handoff", self.file]))
        self.legacy()
        self.assertFalse(self.check())

    def test_real_saved_handoff_stays_for_the_next_task(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.set("ada", used=4000)
        self.round(300)
        self.round(10)
        self.save()
        self.set("ada", used=4600, asked=self.now - 10)
        self.round()
        self.round(20)
        self.set("ada", session="fresh", user_prompt=False)
        self.round(1)
        self.assertEqual(self.phase(), "cleared")
        self.assertTrue(self.check())
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["info"], ["handoff", self.file])

    def test_older_entry_uses_the_latest_report(self):
        self.cleared()
        self.legacy()
        self.assertTrue(self.check())
        self.sql("UPDATE report SET file = file || '.other'")
        self.assertFalse(self.check())

    def test_older_entry_refuses_a_change_after_the_clear(self):
        self.cleared()
        self.legacy()
        os.utime(self.file, (self.now + 100, self.now + 100))
        self.assertFalse(self.check())

    def test_older_entry_refuses_two_queued_clears(self):
        self.cleared()
        self.legacy()
        self.sql("INSERT INTO message (member, text) SELECT member, text FROM message")
        self.assertFalse(self.check())


for name in dir(test_idle_rotation.Rotation):
    if name.startswith("test_"):
        setattr(Handoff, name, None)
