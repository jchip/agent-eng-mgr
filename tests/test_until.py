"""942: eng until -- a member says what local log text it waits for, and eng types next when it happens or times out.
Tests with the fake member (Claude Code and external with answer_send) for every point."""
import glob, json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, eng
import test_send
import loop
from engine import wait_preference

TYPE = os.path.join(ROOT, "eng", "type_line.py")
ENG = os.path.join(ROOT, "eng", "eng.py")


class UntilTest(test_send.SendStandIn):
    test_external_standin_full_lifecycle_ready_start_done_next = None
    test_send_runs_concurrently_without_blocking_other_members_or_db = None

    def setUp(self):
        super().setUp()
        self.later = 0
        real = time.time
        p = mock.patch("time.time", lambda: real() + self.later)
        p.start()
        self.addCleanup(p.stop)

    def got(self, who="ada"):
        p = os.path.join(self.dir, f"{who}.got")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().splitlines()

    def round(self, sec=0):
        self.later += sec
        loop.one_round()

    def notices(self):
        with eng.data() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notice ORDER BY id")]

    def lead_notices(self):
        return [n for n in self.notices() if n["types"] is None]

    def by_in(self, minutes):
        return time.strftime("%H:%M", time.localtime(time.time() + minutes * 60))

    def claude_ada(self, how=""):
        if how:
            with open(os.path.join(self.dir, "ada.how"), "w", encoding="utf-8") as f:
                f.write(how)
        pane = self.claude_window("ada")
        self.settings(lambda c: c["members"]["ada"].update(pane=pane))
        return pane

    def set_claude_status(self, status, since_sec=None):
        files = glob.glob(os.path.join(self.dir, ".claude", "sessions", "*.json"))
        self.assertTrue(files, "no fake claude session file")
        for path in files:
            with open(path, encoding="utf-8") as f:
                s = json.load(f)
            s["status"] = status
            if since_sec is not None:
                s["statusUpdatedAt"] = int(since_sec * 1000)
            with open(path + ".new", "w", encoding="utf-8") as f:
                json.dump(s, f)
            os.replace(path + ".new", path)

    def wait_claude_idle(self):
        def is_idle():
            files = glob.glob(os.path.join(self.dir, ".claude", "sessions", "*.json"))
            if not files:
                return False
            try:
                with open(files[0], encoding="utf-8") as f:
                    return json.load(f).get("status") == "idle"
            except (OSError, ValueError):
                return False
        self.until(is_idle, "fake claude did not return to idle")

    def ext_ada(self, how="", answer=True, state=None):
        if how:
            with open(os.path.join(self.dir, "ada.how"), "w", encoding="utf-8") as f:
                f.write(how)
        pane = self.ext_window("ada", TOKENS="50000")
        st, snd = self.make_ext_scripts("ada", pane)
        fields = dict(pane=pane, state=state or st, send=snd)
        if answer:
            fields["answer_send"] = [sys.executable, TYPE, "--dir", self.team, "--from", "ada"]
        self.settings(lambda c: c["members"]["ada"].update(fields))
        return pane

    def make_job(self, name="job.md", body="Run the suite and check the log.\n"):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        return p

    # --- Point 1: CLI, validation, multiple --match, plain text, reads only new bytes
    def test_cli_until_and_validation(self):
        a = self.add("run suite", only=["ada"])
        log = os.path.join(self.dir, "run.log")
        self.no("does not run with you", eng.until, "ada", a, log, ["DONE"], self.by_in(30))
        eng.next_task("ada")
        self.no("does not run with you", eng.until, "ben", a, log, ["DONE"], self.by_in(30))
        self.no("not a time", eng.until, "ada", a, log, ["DONE"], "99:99")
        self.no("must not be empty", eng.until, "ada", a, log, [""], self.by_in(30))

        r = subprocess.run(
            [sys.executable, ENG, "until", str(a), "--file", log, "--match", "ALL GREEN", "--match", "[FAIL]",
             "--by", self.by_in(30), "--dir", self.team, "--from", "ada"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("watching", r.stdout)
        self.assertIn("ALL GREEN", r.stdout)
        self.assertIn("[FAIL]", r.stdout)

    def test_reads_only_new_bytes_and_multiple_plain_matches(self):
        self.claude_ada()
        log = os.path.join(self.dir, "run.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("old line: ALL GREEN from yesterday\n")
        a = self.add("watch", job=self.make_job(), only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["ALL GREEN", "[FAIL]"], self.by_in(30))
        loop.mode("lead", "live")

        # Old line before eng until must not trigger.
        self.round(60)
        self.round(60)
        self.assertEqual(self.got(), [])

        # Appending the second plain-text match (with regex chars) triggers once.
        with open(log, "a", encoding="utf-8") as f:
            f.write("step 3: [FAIL] exit 1\n")
        self.round(60)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "next line not typed on second match")

        out = eng.next_task("ada")
        self.assertIn("WAIT ENDED:", out)
        self.assertIn("[FAIL]", out)
        self.assertIn("step 3: [FAIL] exit 1", out)

    def test_tagged_failure_wakes_a_success_only_wait_once(self):
        self.claude_ada()
        log = os.path.join(self.dir, "run.log")
        with open(log, "w", encoding="utf-8") as out:
            out.write("AEM END sample exit=5\n")
        task = self.add("watch", only=["ada"])
        self.gets("ada", task)
        command = [sys.executable, ENG, "until", str(task), "--file", log, "--match", "all checks passed",
                   "--fail-marker", "sample", "--by", self.by_in(30), "--no-compact", "--dir", self.team, "--from", "ada"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("failure marker sample", result.stdout)
        loop.mode("lead", "live")
        self.round()
        status = eng.screen(eng.status())
        self.assertIn("matches 'all checks passed'", status)
        self.assertIn("Last log change", status)

        with open(log, "a", encoding="utf-8") as out:
            out.write("work failed but continues\nAEM END other exit=7\nAEM END sample exit=0\n")
            out.write("prefix AEM END sample exit=7\nAEM END sample exit=300\nAEM END sample exit=7")
        self.round(60)
        with eng.data() as db:
            self.assertTrue(wait_preference.skip(db, "ada", task))
        self.assertEqual(self.got(), [])
        self.assertEqual(self.lead_notices(), [])

        with open(log, "a", encoding="utf-8") as out:
            out.write("\n")
        self.round(60)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "failure did not wake the member")
        self.wait_claude_idle()
        self.round(60)
        self.assertEqual(self.got(), [line])
        self.assertEqual(sum("exit code 7" in n["text"] for n in self.lead_notices()), 1)
        with eng.data() as db:
            self.assertFalse(wait_preference.skip(db, "ada", task))
        self.assertIn("log ended with exit code 7", eng.next_task("ada"))
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.assertNotIn("WAIT ENDED", eng.next_task("ada"))

    # --- Point 2 & 3 & 4 (match): Claude fake member, next output, no lead notice on match
    def test_claude_match_types_next_once_prints_details_and_stays_quiet_for_lead(self):
        self.claude_ada()
        job = self.make_job("942-job.md")
        log = os.path.join(self.dir, "suite.log")
        a = self.add("run suite", job=job, only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["FINISHED OK"], self.by_in(30))
        loop.mode("lead", "live")

        # Waiting for 10 minutes: no remind, no idle alert, no lead notice.
        self.round()
        self.round(300)
        self.round(300)
        self.assertEqual(self.got(), [])
        self.assertEqual(self.lead_notices(), [])

        # Match arrives: fixed next line typed once; lead still hears nothing.
        with open(log, "w", encoding="utf-8") as f:
            f.write("12:10 FINISHED OK 42/42\n")
        self.round(60)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "next line not typed")
        self.assertEqual(self.lead_notices(), [])

        # Another round before 5 minutes: not typed a second time, lead still hears nothing.
        self.round(120)
        self.assertEqual(self.got(), [line])
        self.assertEqual(self.lead_notices(), [])

        # Member runs eng next: prints what ended, matching line, and job file.
        out = eng.next_task("ada")
        self.assertIn("WAIT ENDED:", out)
        self.assertIn("FINISHED OK", out)
        self.assertIn("12:10 FINISHED OK 42/42", out)
        self.assertIn(job, out)

        # Consumed: a second eng next does not repeat WAIT ENDED, and 10 min later no "nothing came of it".
        out2 = eng.next_task("ada")
        self.assertNotIn("WAIT ENDED:", out2)

    def test_claude_never_types_into_busy_menu_or_half_typed(self):
        pane = self.claude_ada()
        log = os.path.join(self.dir, "run.log")
        a = self.add("watch", job=self.make_job(), only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["DONE"], self.by_in(30))
        loop.mode("lead", "live")
        self.round()

        # 1) Busy window: nothing typed while busy.
        self.set_claude_status("busy", time.time())
        with open(log, "w", encoding="utf-8") as f:
            f.write("DONE\n")
        self.round(60)
        self.assertEqual(self.got(), [])

        # 2) Menu on screen (idle): nothing typed.
        with open(os.path.join(self.dir, "ada.how"), "w", encoding="utf-8") as f:
            f.write("dialog")
        self.tmux("send-keys", "-t", pane, " ")  # trigger redraw in dialog mode
        self.until(lambda: "Do you want this?" in self.tmux("capture-pane", "-p", "-t", pane))
        self.set_claude_status("idle", time.time())
        self.round(60)
        self.assertEqual(self.got(), [])

        # 3) Back to input line with half-typed text: nothing typed and text stays.
        os.remove(os.path.join(self.dir, "ada.how"))
        self.tmux("send-keys", "-t", pane, "-l", "half")
        self.until(lambda: "half" in self.tmux("capture-pane", "-p", "-t", pane))
        self.round(60)
        self.assertEqual(self.got(), [])
        self.assertIn("half", self.tmux("capture-pane", "-p", "-t", pane))

    # --- Point 2 (answer_send): member with send command uses answer_send without /clear
    def test_send_member_uses_answer_send_without_clear(self):
        self.ext_ada()
        log = os.path.join(self.dir, "ext.log")
        a = self.add("watch ext", only=["ada"])
        loop.mode("lead", "live")
        self.round()
        line = loop.line("next", "ada")
        self.until(lambda: self.got().count(line) == 1, "first handout did not arrive")
        self.until(lambda: self.task(a)["state"] == "RUNNING", "task not started")
        self.assertEqual(self.got().count("/clear"), 1)

        eng.until("ada", a, log, ["READY_NOW"], self.by_in(30))
        with open(log, "w", encoding="utf-8") as f:
            f.write("log: READY_NOW\n")
        self.round(60)
        self.until(lambda: self.got().count(line) == 2, "answer_send did not type next")
        # Still only 1 /clear (from initial handout); answer_send did not clear.
        self.assertEqual(self.got().count("/clear"), 1)
        self.assertEqual(self.lead_notices(), [])

    def test_send_member_without_answer_send_tells_lead_once(self):
        self.ext_ada(answer=False)
        log = os.path.join(self.dir, "ext.log")
        a = self.add("watch ext", only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["DONE"], self.by_in(30))
        loop.mode("lead", "live")
        with open(log, "w", encoding="utf-8") as f:
            f.write("DONE\n")
        self.round(60)
        told = [n for n in self.lead_notices() if "no answer_send" in n["text"]]
        self.assertEqual(len(told), 1, self.lead_notices())
        self.round(60)
        told2 = [n for n in self.lead_notices() if "no answer_send" in n["text"]]
        self.assertEqual(len(told2), 1)

    # --- Point 4: timeout tells lead, and no action 5 min after typed line tells lead
    def test_timeout_types_next_once_and_tells_lead(self):
        self.claude_ada()
        job = self.make_job("timeout-job.md")
        log = os.path.join(self.dir, "never.log")
        a = self.add("wait timeout", job=job, only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["NEVER"], self.by_in(5))
        loop.mode("lead", "live")

        self.round()
        self.assertEqual(self.got(), [])
        self.assertEqual(self.lead_notices(), [])

        # Past --by: next is typed once AND lead hears of the timeout.
        self.round(360)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "next not typed on timeout")
        self.assertTrue(any("timed out" in n["text"] for n in self.lead_notices()), self.lead_notices())

        out = eng.next_task("ada")
        self.assertIn("WAIT ENDED:", out)
        self.assertIn("timed out", out)
        self.assertIn(job, out)

    def test_no_action_5_minutes_after_line_tells_lead(self):
        self.claude_ada()
        log = os.path.join(self.dir, "run.log")
        a = self.add("watch", job=self.make_job(), only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["DONE"], self.by_in(30))
        loop.mode("lead", "live")

        with open(log, "w", encoding="utf-8") as f:
            f.write("DONE\n")
        self.round(60)
        line = loop.line("next", "ada")
        self.until(lambda: self.got() == [line], "next not typed")
        self.wait_claude_idle()
        self.assertEqual(self.lead_notices(), [])

        # 3 minutes later, member still hasn't run eng next: lead still hears nothing.
        self.round(180)
        self.assertEqual(self.lead_notices(), [])

        # 5+ minutes after line was typed: lead hears once.
        self.round(180)
        stuck = [n for n in self.lead_notices() if "nothing came of it" in n["text"]]
        self.assertEqual(len(stuck), 1, self.lead_notices())
        self.assertEqual(self.got(), [line])

        # Another round: not spammed again.
        self.round(60)
        stuck2 = [n for n in self.lead_notices() if "nothing came of it" in n["text"]]
        self.assertEqual(len(stuck2), 1)

    def test_send_member_busy_menu_half_typed_and_no_action_5_min(self):
        idle_cmd = [sys.executable, "-c", "print('idle 50000 90.0')"]
        busy_cmd = [sys.executable, "-c", "print('busy 50000 90.0')"]
        pane = self.ext_ada(state=busy_cmd)
        log = os.path.join(self.dir, "ext2.log")
        a = self.add("watch ext2", only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["DONE"], self.by_in(30))
        loop.mode("lead", "live")

        # Busy: nothing sent.
        with open(log, "w", encoding="utf-8") as f:
            f.write("DONE\n")
        self.round(60)
        self.assertEqual(self.got(), [])

        # Half-typed text in idle window: answer_send refuses and leaves text alone.
        self.settings(lambda c: c["members"]["ada"].update(state=idle_cmd))
        self.tmux("send-keys", "-t", pane, "-l", "draft")
        self.until(lambda: "draft" in self.tmux("capture-pane", "-p", "-t", pane))
        self.round(60)
        self.assertEqual(self.got(), [])
        self.assertIn("draft", self.tmux("capture-pane", "-p", "-t", pane))
        self.assertTrue(any("refused until" in n["key"] for n in self.lead_notices()), self.lead_notices())

    # --- Point 5: next prints one line explaining until for kinds run and steps only
    def test_next_explains_until_for_run_and_steps_only(self):
        def add_kinds(c):
            c["kinds"]["run"] = {"level": "low", "helper": "lead"}
            c["kinds"]["steps"] = {"level": "low", "helper": "lead"}
        self.settings(add_kinds)

        for kind, expect in (("run", True), ("steps", True), ("read", False), ("code", False)):
            t = self.add(f"task {kind}", kind=kind, only=["ada"])
            out = eng.next_task("ada")
            until_lines = [ln for ln in out.splitlines() if " until " in ln and "--match" in ln]
            self.assertEqual(len(until_lines), 1 if expect else 0, (kind, out))
            self.done("ada", t)

    # --- Point 6: waiting for a command longer than --minutes without until tells lead once
    def test_shell_longer_than_minutes_without_until_tells_lead_once(self):
        self.claude_ada()
        a = self.add("long run", minutes=10, only=["ada"])
        eng.next_task("ada")
        self.set_claude_status("shell", time.time())
        loop.mode("lead", "live")

        # 9 minutes: under --minutes, no alert.
        self.round(540)
        self.assertEqual([n for n in self.lead_notices() if "without aem until" in n["text"]], [])

        # 11 minutes: over --minutes without until, lead is told once.
        self.round(120)
        alerts = [n for n in self.lead_notices() if "without aem until" in n["text"]]
        self.assertEqual(len(alerts), 1, self.lead_notices())

        # 13 minutes: not told a second time.
        self.round(120)
        alerts2 = [n for n in self.lead_notices() if "without aem until" in n["text"]]
        self.assertEqual(len(alerts2), 1)

    def test_shell_longer_than_minutes_with_until_does_not_alert(self):
        self.claude_ada()
        log = os.path.join(self.dir, "run.log")
        a = self.add("long run", minutes=10, only=["ada"])
        eng.next_task("ada")
        eng.until("ada", a, log, ["DONE"], self.by_in(30))
        self.set_claude_status("shell", time.time())
        loop.mode("lead", "live")

        self.round(660)
        self.assertEqual([n for n in self.lead_notices() if "without aem until" in n["text"]], [])

    # --- File edge cases: missing file, shorter (truncated) file, 100 MB file
    def test_missing_shorter_and_100mb_file_never_stop_round(self):
        self.claude_ada()
        log = os.path.join(self.dir, "missing.log")
        a = self.add("edge logs", only=["ada"])
        eng.next_task("ada")

        # 1) Missing file: round succeeds without error, then file appears with match.
        eng.until("ada", a, log, ["FOUND_MISSING"], self.by_in(30))
        loop.mode("lead", "live")
        self.round(60)
        self.assertEqual(self.got(), [])
        with open(log, "w", encoding="utf-8") as f:
            f.write("FOUND_MISSING\n")
        self.round(60)
        line = loop.line("next", "ada")
        self.until(lambda: len(self.got()) == 1, "missing file later created did not match")
        self.wait_claude_idle()
        self.assertIn("FOUND_MISSING", eng.next_task("ada"))

        # 2) File that got shorter (truncated): resets to 0 and matches.
        short_log = os.path.join(self.dir, "short.log")
        with open(short_log, "w", encoding="utf-8") as f:
            f.write("x" * 500 + "\n")
        eng.until("ada", a, short_log, ["AFTER_TRUNC"], self.by_in(30))
        self.round(60)
        self.assertEqual(len(self.got()), 1)
        with open(short_log, "w", encoding="utf-8") as f:
            f.write("AFTER_TRUNC\n")
        self.round(60)
        self.until(lambda: len(self.got()) == 2, "truncated file did not match")
        self.wait_claude_idle()
        self.assertIn("AFTER_TRUNC", eng.next_task("ada"))

        # 3) 100 MB file: does not stop or slow down a round.
        big_log = os.path.join(self.dir, "big.log")
        eng.until("ada", a, big_log, ["END_OF_100MB"], self.by_in(30))
        with open(big_log, "wb") as f:
            f.seek(100 * 1024 * 1024)
            f.write(b"\nEND_OF_100MB reached\n")
        t0 = time.monotonic()
        self.round(60)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 5.0, f"100 MB log round took {elapsed:.2f}s")
        self.until(lambda: len(self.got()) == 3, "100 MB file did not match")
        self.assertIn("END_OF_100MB reached", eng.next_task("ada"))


if __name__ == "__main__":
    unittest.main()
