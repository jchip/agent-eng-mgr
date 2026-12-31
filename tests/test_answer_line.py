"""937: an answer reaches a member with a send command too, through answer_send, without a clear.
A fake member (fake_member.py --external) sits in a real tmux window."""
import io, json, os, sys, time, unittest
from contextlib import redirect_stdout
from unittest import mock

from test_eng import ROOT, eng
import test_send
import loop

TYPE = os.path.join(ROOT, "eng", "type_line.py")


class AnswerLine(test_send.SendStandIn):
    test_external_standin_full_lifecycle_ready_start_done_next = test_send_runs_concurrently_without_blocking_other_members_or_db = None
    def setUp(self):
        super().setUp()
        self.later = 0; real = time.time
        p = mock.patch("time.time", lambda: real() + self.later); p.start(); self.addCleanup(p.stop)
        self.idle = [sys.executable, "-c", "print('idle 50000 90.0')"]

    def got(self):
        p = os.path.join(self.dir, "ada.got")
        if not os.path.exists(p): return []
        with open(p) as f: return f.read().splitlines()

    def lines(self, text): return [x for x in self.got() if x == text]

    def round(self, sec=0):
        self.later += sec
        loop.one_round()

    def notices(self):
        with eng.data() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notice ORDER BY id")]

    def member(self, how="", draft="", answer=True, state=None):
        if how:
            with open(os.path.join(self.dir, "ada.how"), "w") as f: f.write(how)
        pane = self.ext_window("ada", TOKENS="50000")
        st, snd = self.make_ext_scripts("ada", pane)
        fields = dict(pane=pane, state=state or st, send=snd)
        if answer:
            fields["answer_send"] = [sys.executable, TYPE, "--dir", self.team, "--from", "ada"]
        self.settings(lambda c: c["members"]["ada"].update(fields))
        return pane

    def asked(self, kind):
        """The task is handed out, the member reports kind, the lead answers. The member is idle then."""
        a = self.add("a job", only=["ada"])
        loop.mode("lead", "live")
        self.round()                                # a ready task goes out in the first round
        line = loop.line("next", "ada")
        self.until(lambda: len(self.lines(line)) == 1, "no first handout")
        self.until(lambda: self.task(a)["state"] == "RUNNING", "the member did not start it")
        eng.report("ada", a, kind, "it is wrong", self.file if kind == "RED" else "")
        self.round(60)                                              # the lead hears of it
        eng.answer("lead", a, "try C")
        self.assertEqual(self.task(a)["state"], "RUNNING")
        return a, line

    def check_once(self, kind):
        self.member()
        a, line = self.asked(kind)
        self.round(10)
        self.until(lambda: len(self.lines(line)) == 2, "the answer line did not come")
        self.round(60); self.round(400)                             # not twice
        time.sleep(0.3)
        self.assertEqual(len(self.lines(line)), 2, self.got())
        self.assertEqual(self.got().count("/clear"), 1, self.got())     # the first handout only
        self.assertEqual([n for n in self.notices() if n["mark"] == "NOW" and n["key"].startswith(("not typed", "refused"))], [])

    def test_red_answer_is_typed_once_without_a_clear(self): self.check_once("RED")

    def test_question_answer_is_typed_once_without_a_clear(self): self.check_once("QUESTION")

    def test_monitor_wake_types_only_next_in_the_members_pane(self):
        self.member()
        loop.mode("lead", "live")
        log = os.path.join(self.dir, "sample.log")
        with redirect_stdout(io.StringIO()):
            eng.main(["monitor", "add", "--from", "ada", "--every", "10s", "--log", log, "--match", "ready"])
        with open(log, "w") as f:
            f.write("ready with private output\n")
        loop.run_timed(time.time() + 11)

        def pending():
            with eng.data() as db:
                return eng.col(db, "SELECT text FROM message WHERE member = ?", "ada")

        self.assertIn("private output", pending()[0])
        self.round()
        self.until(lambda: not pending(), "the fixed next did not read the result")
        self.round(30)
        self.assertEqual(self.got(), [loop.line(loop.NEXT, "ada")])

    def test_a_long_busy_spell_after_the_answer_raises_no_alert(self):
        self.member()
        a, line = self.asked("QUESTION")
        self.round(10)
        self.until(lambda: len(self.lines(line)) == 2, "the answer line did not come")
        busy = [sys.executable, "-c", "print('busy 50000 90.0')"]
        self.settings(lambda c: c["members"]["ada"].update(state=busy))
        self.round(5); self.round(600)
        self.settings(lambda c: c["members"]["ada"].update(state=self.idle))
        self.round(5)
        self.assertEqual([n for n in self.notices() if n["mark"] == "NOW"
                          and (n["key"].startswith(("not typed answer", "refused answer")) or "nothing came of it" in n["text"])], [])

    def test_an_answer_to_the_running_task_is_typed_while_another_task_waits(self):
        self.member()
        a = self.add("a job", only=["ada"])
        b = self.add("another job", only=["ada"])
        loop.mode("lead", "live")
        self.round()                                # a ready task goes out in the first round
        line = loop.line("next", "ada")
        self.until(lambda: len(self.lines(line)) == 1, "no first handout")
        self.until(lambda: self.task(a)["state"] == "RUNNING", "the member did not start it")
        eng.report("ada", a, "QUESTION", "which one?")
        self.assertEqual(self.task(b)["state"], "RUNNING")
        eng.report("ada", b, "RED", "it is wrong", self.file)
        self.round(60)
        eng.answer("lead", b, "try C")
        self.assertEqual(self.task(b)["state"], "RUNNING")
        self.round(10)
        self.until(lambda: len(self.lines(line)) == 2, "the answer line did not come")
        self.assertEqual(self.got().count("/clear"), 1, self.got())

    def test_a_new_start_within_five_seconds_of_an_answer_is_not_an_answer_start(self):
        a = self.add("a job", only=["ada"])
        with eng.data() as db:
            eng.store(db, a, "ANSWER", "lead", "old", "")
            eng.note(db, "ada", a, "started")
            self.assertFalse(loop.answer_started(db, a, "ada"))
            eng.note(db, "ada", a, "answer started")
            self.assertTrue(loop.answer_started(db, a, "ada"))
            self.assertFalse(loop.answer_started(db, a, "bob"))

    def test_a_busy_member_gets_nothing_until_it_is_idle(self):
        self.member(state=[sys.executable, "-c", "print('idle 50000 90.0')"])
        a, line = self.asked("QUESTION")
        busy = [sys.executable, "-c", "print('busy 50000 90.0')"]
        self.settings(lambda c: c["members"]["ada"].update(state=busy))
        self.round(10); self.round(200)
        time.sleep(0.3)
        self.assertEqual(len(self.lines(line)), 1)
        self.assertEqual([n for n in self.notices() if n["key"].startswith("answer")], [])
        self.settings(lambda c: c["members"]["ada"].update(state=self.idle))
        self.round(10)
        self.until(lambda: len(self.lines(line)) == 2, "nothing came when it was idle")
        self.assertEqual(self.got().count("/clear"), 1)

    def test_a_menu_on_the_screen_gets_nothing_and_the_lead_is_told(self):
        self.member(how="dialog")
        a, line = self.asked("RED")
        self.round(10); self.round(130)
        time.sleep(0.3)
        self.assertEqual(len(self.lines(line)), 1, self.got())
        told = [n for n in self.notices() if n["mark"] == "NOW" and "refused answer" in n["key"]]
        self.assertEqual(len(told), 1, self.notices())
        self.assertIn("no input line", told[0]["text"])

    def test_half_typed_text_stays_alone(self):
        pane = self.member()
        a, line = self.asked("QUESTION")
        self.tmux("send-keys", "-t", pane, "-l", "half")
        self.until(lambda: "half" in self.tmux("capture-pane", "-p", "-t", pane))
        self.round(10)
        time.sleep(0.3)
        self.assertEqual(len(self.lines(line)), 1)
        self.assertIn("half", self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(len([n for n in self.notices() if "refused answer" in n["key"]]), 1)

    def test_without_answer_send_the_lead_is_told_at_the_next_round(self):
        self.member(answer=False)
        a, line = self.asked("RED")
        self.round(5)
        time.sleep(0.3)
        self.assertEqual(len(self.lines(line)), 1)
        told = lambda: [n for n in self.notices() if n["mark"] == "NOW" and "It has no answer_send" in n["text"]]
        self.assertEqual(len(told()), 1, self.notices())
        self.round(5); self.round(400)
        self.assertEqual(len(told()), 1)

    def test_the_script_types_only_the_fixed_line(self):
        import subprocess
        self.member()
        pane = eng.team()["members"]["ada"]["pane"]
        env = {**os.environ, "HOME": self.dir}
        r = subprocess.run([sys.executable, TYPE, "--dir", self.team, "--from", "ada"], input="rm -rf /\n",
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual((r.returncode, r.stdout.strip()), (6, "not the fixed next line"))
        self.assertEqual(self.got(), [])

    def test_config_wants_send_for_answer_send(self):
        cfg = eng.team()
        cfg["members"]["ada"]["answer_send"] = ["/bin/echo"]
        self.no("answer_send", eng.config, "lead", json.dumps(cfg))
        cfg["members"]["ada"]["send"] = ["/bin/echo"]
        eng.config("lead", json.dumps(cfg))
        cfg["members"]["ada"]["answer_send"] = []
        self.no("answer_send", eng.config, "lead", json.dumps(cfg))


if __name__ == "__main__":
    unittest.main()
