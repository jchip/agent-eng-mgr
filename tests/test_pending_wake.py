"""A wake that was refused stays open until it arrives. Real type_line.py and a stand-in agy on a private tmux server."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_eng import ROOT, eng
from domain.values import NO_ENTER
from engine import undelivered
from store import loop_notices
import loop
import test_send
from test_window import Windows

RULE = "─" * 60
FRAME = "\r\n".join((RULE, "> ", RULE, "? for shortcuts    Example Model · medium"))
# It shows an empty composer, writes down each line that got Enter, and shows the empty composer again.
AGY = """#include <stdio.h>
int main(int n, char **v) { char line[8192];
  for (;;) { printf("\\033[2J\\033[H%%s\\033[2;3H", %s); fflush(stdout);
    if (!fgets(line, sizeof(line), stdin)) return 0;
    FILE *f = fopen(v[1], "a"); if (f) { fputs(line, f); fclose(f); } } }
"""
# tmux as only the real sender sees it. "race" lets a person type right before it looks, and keeps the pane as it was then in
# "drafted". "lost" hides that Enter arrived. With -N a wrong socket fails and starts no server.
SHIM = """#!/bin/sh
case "$(ps -ww -o command= -p $PPID)" in *type_line.py*) ;; *) exec {tmux} "$@";; esac
echo $PPID >> {home}/senders
if [ -e {home}/race ]; then
  rm {home}/race
  {tmux} -N -S {socket} send-keys -t {pane} -l draft
  for i in 1 2 3 4 5 6 7 8 9 10; do
    {tmux} -N -S {socket} capture-pane -p -t {pane} > {home}/drafted
    if grep -q "> draft" {home}/drafted; then break; fi
    sleep 0.05
  done
fi
{tmux} "$@"
result=$?
if [ -e {home}/lost ]; then case "$*" in *" Enter;"*) exit 1;; esac; fi
exit $result
"""


class PendingWake(Windows):
    def setUp(self):
        super().setUp()
        self.home = Path(self.dir)
        compiler, tmux = shutil.which("cc"), shutil.which("tmux")
        if not compiler:
            self.skipTest("C compiler unavailable for the private agy fixture")
        Path(self.dir, "agy.c").write_text(AGY % json.dumps(FRAME, ensure_ascii=False))
        subprocess.run([compiler, str(self.home / "agy.c"), "-o", str(self.home / "agy")], check=True, timeout=20)
        # This numbered fixture must not inherit the test runner's member identity.
        self.agy = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", "ENG_MEMBER=",
                             str(self.home / "agy"), str(self.home / "received"))
        self.tmux("resize-window", "-t", self.agy, "-x", "300", "-y", "30")
        self.until(lambda: "shortcuts" in self.screen())
        shim = self.home / "shim" / "tmux"
        shim.parent.mkdir()
        shim.write_text(SHIM.format(tmux=tmux, home=self.dir, socket=self.server.socket, pane=self.agy))
        shim.chmod(0o700)
        path = patch.dict(os.environ, PATH=str(shim.parent) + os.pathsep + os.environ["PATH"])
        path.start()
        self.addCleanup(path.stop)
        self.sender = [sys.executable, str(Path(ROOT, "eng", "type_line.py")), "--dir", self.team, "--from", "ben", "--prompt", ">"]
        self.use(self.sender)

    def use(self, send):
        def members(cfg):
            cfg["members"] = {"ben": {**cfg["members"]["ben"], "agent": "agy", "pane": self.agy, "send": send, "answer_send": send}}
        self.settings(members)

    def waits(self):
        self.task_id = self.add(only=["ben"])
        self.gets("ben", self.task_id)
        self.log = self.home / "run.log"
        self.log.touch()
        eng.until("ben", self.task_id, str(self.log), ["READY"], time.strftime("%H:%M", time.localtime(time.time() + 3600)))
        self.live()

    def screen(self):
        return self.tmux("capture-pane", "-p", "-t", self.agy)

    def received(self):
        file = self.home / "received"
        return file.read_text().splitlines() if file.exists() else []

    def tries(self):
        file = self.home / "senders"
        return len(set(file.read_text().split())) if file.exists() else 0

    def told(self, unread=False):
        with eng.data() as db:
            return [n for n in map(dict, db.execute("SELECT * FROM notice WHERE types IS NULL ORDER BY id"))
                    if n["key"].startswith(("refused ", "not typed ")) and not (unread and n["told"])]

    def notices(self):
        result = subprocess.run([sys.executable, str(Path(ROOT, "eng", "eng.py")), "notices", "--dir", self.team, "--from", "lead"],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def new_loop(self):
        """One round of another loop process."""
        result = subprocess.run([sys.executable, str(Path(ROOT, "eng", "eng.py")), "run", "--dir", self.team, "--rounds", "1"],
                                capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("the round failed:", result.stdout)

    def refused(self):
        self.waits()
        (self.home / "race").touch()
        self.log.write_text("READY\n")
        loop.one_round()
        self.assertEqual(eng.team()["meta"]["tmux"], self.server.socket)
        self.assertIn("> draft", (self.home / "drafted").read_text(), "the draft was not there when the sender looked")
        self.assertEqual((self.tries(), self.received()), (1, []))
        self.assertIn("> draft", self.screen())

    def erase(self):
        self.tmux("send-keys", "-t", self.agy, *["BSpace"] * 5)
        self.until(lambda: "draft" not in self.screen())

    def test_a_refused_wake_arrives_once_after_the_draft_is_gone_even_from_a_new_loop(self):
        self.refused()
        told, = self.told()
        self.assertEqual(told["mark"], "NOW")
        self.assertIn("Not sent, AEM tries again", told["text"])
        self.erase()
        self.new_loop()
        self.assertEqual(self.received(), [str(loop.line("next", "ben"))])
        self.assertEqual(self.told(unread=True), [])    # it arrived before the lead read about it
        self.assertNotIn("undelivered", eng.status())
        self.new_loop()
        loop.one_round()
        self.assertEqual((self.tries(), len(self.received())), (2, 1))

    def test_a_draft_that_stays_is_kept_and_the_lead_sees_the_open_line_without_new_alerts(self):
        self.refused()
        self.assertIn("Not sent, AEM tries again", self.notices())
        for _ in range(3):
            self.later += 60
            loop.one_round()
        self.assertIn("> draft", self.screen())
        self.assertEqual((self.received(), len(self.told())), ([], 1))
        self.notices()  # the one alert that its window waits
        shown = self.notices()
        self.assertIn(f"next to ben task {self.task_id}: ", shown)
        self.assertNotIn("nothing waiting", shown)
        self.assertIn("not delivered since", eng.screen(eng.status()))
        self.gets_wait()
        self.assertIn("nothing waiting", self.notices())
        self.assertNotIn("undelivered", eng.status())

    def gets_wait(self):
        self.assertIn("WAIT ENDED", eng.next_task("ben"))

    def test_a_draft_from_before_the_wake_is_shown_too(self):
        self.waits()
        self.tmux("send-keys", "-t", self.agy, "-l", "draft")
        self.until(lambda: "> draft" in self.screen())
        self.log.write_text("READY\n")
        loop.one_round()
        self.assertEqual((self.tries(), self.told()), (0, []))
        self.assertIn("its wait ended, and it is waiting", self.notices())
        self.erase()
        loop.one_round()
        self.assertEqual(len(self.received()), 1)
        self.assertIn("nothing waiting", self.notices())

    def test_an_enter_without_an_answer_is_never_repeated(self):
        self.waits()
        (self.home / "lost").touch()
        self.log.write_text("READY\n")
        loop.one_round()
        self.until(self.received)
        (self.home / "lost").unlink()
        self.new_loop()
        for _ in range(3):
            self.later += 200
            loop.one_round()
        self.assertEqual((self.tries(), len(self.received())), (1, 1))
        told, = self.told()
        self.assertTrue(told["key"].startswith("not typed until ben "))
        self.assertNotIn("tries again", told["text"])
        self.assertIn("could not send Enter", eng.status()["undelivered"][0]["why"])

    def lost_after_refusal(self, attempt):
        """The first try is refused. On the second, with the draft gone, Enter arrives and its confirmation is lost."""
        self.refused()
        self.erase()
        (self.home / "lost").touch()
        attempt()
        self.until(self.received)
        (self.home / "lost").unlink()
        self.assertEqual((self.tries(), len(self.received())), (2, 1))
        refused, unknown = self.told()
        self.assertTrue(refused["key"].startswith("refused until ben "))
        self.assertTrue(unknown["key"].startswith("not typed until ben "))

    def latest_is_unknown(self):
        row, = eng.status()["undelivered"]
        shown = [row["why"], eng.screen(eng.status()), self.notices(), self.notices()]  # unread first, then nothing new
        for text in shown:
            self.assertIn("could not send Enter", text)
            self.assertNotIn("tries again", text)
        for _ in range(3):
            self.later += 60
            loop.one_round()
        self.new_loop()
        self.assertEqual((self.tries(), len(self.received()), len(self.told())), (2, 1, 2))

    def test_an_unknown_result_after_a_refusal_is_what_the_lead_sees(self):
        self.lost_after_refusal(loop.one_round)
        self.latest_is_unknown()

    def test_an_unknown_result_from_a_new_loop_after_a_refusal_is_what_the_lead_sees(self):
        self.lost_after_refusal(self.new_loop)
        self.latest_is_unknown()

    def test_a_job_prepared_before_an_unknown_result_cannot_send_again(self):
        self.waits()
        self.log.write_text("READY\n")
        with patch("loop.run_send") as prepared:
            loop.one_round()
        job = prepared.call_args.args[0]
        (self.home / "lost").touch()
        loop.run_send(job, time.time())
        self.until(self.received)
        (self.home / "lost").unlink()
        self.until(lambda: "shortcuts" in self.screen())
        loop.run_send(job, time.time())
        self.assertEqual((self.tries(), len(self.received())), (1, 1))
        self.assertIn("could not send Enter", eng.status()["undelivered"][0]["why"])

    def test_a_loop_that_dies_while_it_sends_does_not_send_again(self):
        self.waits()
        self.log.write_text("READY\n")
        with patch("loop.invoke_send", side_effect=SystemExit):
            loop.one_round()
        self.new_loop()
        self.assertEqual((self.tries(), self.received()), (0, []))
        self.later += loop.TELL + 1
        loop.one_round()
        self.assertIn("nothing came of it", self.told()[0]["text"])


    def test_a_wrapper_around_the_real_sender_is_not_repeated(self):
        """It may press Enter by itself after the refusal, so the statement that it passes on proves nothing."""
        wrapper = self.home / "wrapper.py"
        wrapper.write_text("import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)")
        self.use([sys.executable, str(wrapper), *self.sender])
        self.refused()
        self.erase()
        for _ in range(2):
            self.later += 60
            loop.one_round()
        self.assertEqual((self.tries(), self.received()), (1, []))
        told, = self.told()
        self.assertTrue(told["key"].startswith("not typed until ben "))
        self.notices()
        self.assertIn(f"next to ben task {self.task_id}: ", self.notices())


class TypedDirectly(Windows):
    def test_a_draft_of_a_claude_member_keeps_its_line_open_too(self):
        task = self.add(only=["ada"])
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "-l", "draft")
        self.until(lambda: "draft" in self.tmux("capture-pane", "-p", "-t", self.pane()))
        for _ in range(3):
            self.round(loop.TELL)
        row, = eng.status()["undelivered"]
        self.assertEqual((row["member"], row["task"], row["line"]), ("ada", task, "next"))
        self.assertIn("a text stands in its input line", row["why"])
        self.assertEqual(self.got(), [])
        self.gets("ada", task)
        self.assertNotIn("undelivered", eng.status())


class CustomCommands(test_send.SendLoop):
    """A team's own command never promised what its exit means."""
    def test_a_command_that_sends_and_then_fails_is_not_repeated(self):
        for code in (1, 2, 3, 4, 5, 6):
            for statement in ("", NO_ENTER):
                with self.subTest(code=code, statement=statement):
                    self.new_team(f"code{code}{len(statement)}")
                    sent = Path(self.dir, f"sent{code}{len(statement)}")
                    self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=[self.script(
                        f"send{code}", f"cat >> {sent}; echo reason{code}; echo '{statement}'; exit {code}")])
                    self.add(only=["ada"])
                    loop.mode("lead", "live")
                    for _ in range(3):
                        self.round(60)
                    self.assertEqual(sent.read_text().splitlines(), [loop.line("next", "ada")])
                    with eng.data() as db:
                        told = [n["key"] for n in db.execute("SELECT * FROM notice WHERE mark = 'NOW' AND text LIKE ?", (f"reason{code}%",))]
                        self.assertFalse([k for k in loop_notices.keys(db) if loop_notices.typed_at(db, k)])
                    self.assertEqual([key.split(" next ")[0] for key in told], ["not typed"])
                    self.assertEqual(len(eng.status()["undelivered"]), 1)


class Statement(test_send.SendLoop):
    def test_every_part_of_the_statement_counts(self):
        own, out = ["/usr/bin/python3", str(Path(ROOT, "eng", "type_line.py"))], f"busy\n{NO_ENTER}\n"
        self.assertEqual(undelivered.refusal(own, 2, out, "busy"), "busy")
        for cmd, code, text in ((own, 5, out), (own, 1, out), (own, 0, out), (own, 2, "busy\n"), (own, 2, ""), (own, 2, out + "more\n"),
                                (own, 2, f"it says {NO_ENTER}\n"), (["/bin/wrapper", *own[1:]], 2, out), (["/bin/wrapper", *own], 2, out),
                                (["/usr/bin/python3", "/other/eng/type_line.py"], 2, out), (own[:1], 2, out)):
            with self.subTest(cmd=cmd, code=code, text=text):
                self.assertIsNone(undelivered.refusal(cmd, code, text, "busy"))

    def test_the_codex_sender_states_it_too(self):
        for script in ("agents", "cli"):
            command = [sys.executable, str(Path(ROOT, "eng", script, "codex_input.py")), "--dir", self.team, "--from", "ada"]
            ok, detail = loop.invoke_send(command, loop.line("next", "ada"))
            self.assertIs(ok, False)
            self.assertIsInstance(detail, undelivered.Refusal, detail)
            self.assertNotIn(NO_ENTER, detail)
            self.assertNotIsInstance(loop.invoke_send(command, "free text")[1], undelivered.Refusal)

    def test_an_error_while_the_plain_sender_presses_enter_is_unconfirmed(self):
        import type_line
        for pressing, code in ((True, 5), (False, None)):
            def typing(cfg, pane, text, before_enter, prompt):
                if pressing:
                    before_enter()
                raise subprocess.TimeoutExpired("tmux", 1)
            with patch("window.type_line", typing), self.assertRaises(SystemExit if code else subprocess.TimeoutExpired) as stopped, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                type_line.type_plain({}, "%1", "line", ">")
            self.assertEqual(getattr(stopped.exception, "code", None), code)
            self.assertNotIn(NO_ENTER, out.getvalue())

    def test_the_shown_reason_is_the_latest_and_dropped_work_is_not_shown(self):
        self.set_member("ada", state=self.state_cmd("idle 0 90.0"), send=["sample"])
        self.add(only=["ada"])
        loop.mode("lead", "live")
        for why in ("one reason", "another reason"):
            with patch("loop.invoke_send", return_value=(False, undelivered.Refusal(why))) as send:
                self.round(60)
                send.assert_called_once()
        row, = eng.status()["undelivered"]
        self.assertIn("another reason", row["why"])
        with patch("loop.invoke_send", return_value=(False, "delivery unconfirmed")) as send:
            self.round(60)
            send.assert_called_once()
        row, = eng.status()["undelivered"]
        self.assertIn("delivery unconfirmed", row["why"])
        with eng.data() as db:
            key, = (k for k in loop_notices.keys(db) if k.startswith(undelivered.REFUSED))
            self.assertIsNotNone(loop_notices.by_key(db, key)["told"])
        eng.change("lead", row["task"], {"state": "DROPPED"})
        self.assertNotIn("undelivered", eng.status())


for name in dir(test_send.SendLoop):
    if name.startswith("test_"):
        for case in (CustomCommands, Statement):
            if name not in vars(case):
                setattr(case, name, None)
del case        # else the loader finds the last class twice


if __name__ == "__main__":
    unittest.main()
