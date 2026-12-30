"""One loop and one eng wait for a team, and a loop that lives on without a reader."""
import os, shutil, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
import loop


class One(Case):
    def setUp(self):
        super().setUp(); self.args = [sys.executable, os.path.join(ROOT, "eng", "eng.py")]

    def start(self, *a, **more):
        p = subprocess.Popen([*self.args, *a, "--dir", self.team], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **more)
        self.addCleanup(p.stdout.close); self.addCleanup(p.wait, 20); self.addCleanup(p.kill); return p

    def until(self, f):
        end = time.monotonic() + 20
        while not f(): self.assertLess(time.monotonic(), end, "nothing came"); time.sleep(0.05)

    def beats(self):
        with eng.data() as db: return float(loop.value(db, "beat") or 0)

    def test_a_new_wait_takes_over_and_the_old_one_takes_nothing(self):
        with eng.data() as db:
            loop.value(db, "beat", time.time())
            loop.value(db, "mode", "off")
        def waiter():
            with eng.data() as db: return loop.value(db, "waiter")
        old = self.start("wait", "--from", "lead"); self.until(waiter); first = waiter()
        new = self.start("wait", "--from", "lead"); self.until(lambda: waiter() != first)
        a = self.add(priority=1); self.gets("ada", a); eng.report("ada", a, "RED", "it broke", self.file)
        self.assertIn("it broke", new.communicate(timeout=30)[0]); out = old.communicate(timeout=30)[0]
        self.assertIn("another aem wait of this team has taken over", out); self.assertNotIn("it broke", out)

    def test_marks_nothing_after_a_takeover(self):
        with eng.data() as db: loop.value(db, "waiter", "somebody"); loop.keep(db, [loop.notice("NOW", "k", "ada", None, "x", "lead")], time.time())
        with eng.data() as db: notices = [dict(r) for r in db.execute("SELECT * FROM notice")]
        loop.told(notices)
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT count(*) FROM notice WHERE told IS NULL"), [1])
        with eng.data() as db: loop.value(db, "waiter", loop.ME)
        loop.told(notices)
        with eng.data() as db: self.assertEqual(eng.col(db, "SELECT count(*) FROM notice WHERE told IS NULL"), [0])

    def test_a_loop_whose_lock_is_another_file_ends(self):
        for change in ("remove", "move"):
            with mock.patch("loop.one_round"), mock.patch("time.sleep", lambda s: self.change(change)):
                self.no("a second loop could run", loop.run, 5, 1)

    def change(self, how):
        if how == "remove": os.remove(os.path.join(self.team, "loop.lock"))
        else: shutil.move(self.team, self.team + ".old"); shutil.copytree(self.team + ".old", self.team); shutil.rmtree(self.team + ".old")

    def test_the_loop_lives_on_when_nobody_reads_and_a_round_fails(self):
        def broken(*a, **k): raise BrokenPipeError
        n = []
        with mock.patch("loop.one_round", side_effect=lambda: n.append(1) or 1 / 0), mock.patch("builtins.print", broken), mock.patch("time.sleep"): loop.run(3, 1)
        self.assertEqual(len(n), 3)
        with open(os.path.join(self.team, "loop.log")) as f: self.assertEqual(f.read().count("FAILED ZeroDivisionError"), 3)

    def test_a_red_comes_before_what_would_be_typed(self):
        with eng.data() as db:
            loop.value(db, "beat", time.time())
            loop.keep(db, [loop.notice("ACT", f"k{i}", "ada", None, "x", "", "next") for i in range(11)] + [loop.notice("NOW", "red", "ada", None, "it broke", "lead")], time.time())
        self.assertIn("it broke", loop.wait("lead")[0]["text"])


if __name__ == "__main__":
    unittest.main()
