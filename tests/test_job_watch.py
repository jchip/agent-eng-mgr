"""Check-ins of late and silent jobs, with real processes on a private team."""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop
import test_timed
from engine import job_watch
from engine.event_queue import EventQueue, TimedEvents
from store.state import value
from store.timed import TimedRepo

HANG = "import time; time.sleep(60)"
PRINTS = "import time\nwhile True: print('tick', flush=True); time.sleep(.1)"


class Step(unittest.TestCase):
    """The rule alone, at made-up times. The run starts at 1000 with an ETA of 100."""
    item = dict(id=3, name="sample", owner="m1", spec=dict(eta=100), last=dict(started=1000, token="t"))

    def play(self, *moments, item=None):
        """Each moment is (time, last output, answer, why the owner is not reached). Returns (missed, why) of each."""
        w, out = job_watch.begin(item or self.item), []
        for now, output, answer, member in moments:
            w, missed, why = job_watch.step(item or self.item, w, answer, member, {"last_output": output}, now)
            out.append((missed, why))
        self.w = w
        return out

    def beating(self, seconds):
        return dict(self.item, spec=dict(self.item["spec"], heartbeat=seconds))

    def test_each_eta_counts_once_and_the_second_goes_to_the_lead(self):
        extend = dict(op="extend", at=1110, eta_at=1300)
        self.assertEqual(self.play((1099, 1, None, None), (1100, 1, None, None), (1105, 1, None, None),
                                   (1200, 1, extend, None), (1300, 1, extend, None), (1301, 1, extend, None)),
                         [([], None), (["late"], None), ([], None), ([], None), (["late"], "missed its ETA again"), ([], None)])
        self.assertEqual((self.w["eta_at"], self.w["state"], self.w["escalated"], self.w["closed"]), (1300, "late", True, False))
        self.play((1100, 1, None, None), (1200, 1, extend, None))
        self.assertEqual(self.w["state"], "on time")

    def test_silence_counts_only_with_a_heartbeat_and_once(self):
        self.assertEqual(self.play((1050, None, None, None)), [([], None)])
        self.assertEqual(self.w["state"], "on time")
        self.assertEqual(self.play((1019, None, None, None), (1020, None, None, None), (1030, None, None, None),
                                   (1040, 1039, None, None), (1060, 1039, None, None), item=self.beating(20)),
                         [([], None), (["silent"], None), ([], None), ([], None), ([], None)])
        self.assertEqual(self.w["state"], "silent")

    def test_an_answer_stops_the_clock_of_the_lead(self):
        for op in ("log", "extend", "cancel"):
            answer = dict(op=op, at=1200, **({"eta_at": 9999} if op == "extend" else {}))
            with self.subTest(op=op):
                self.assertEqual(self.play((1100, 1, None, None), (1500, 1, answer, None))[1], ([], None))
        early = dict(op="log", at=1050)             # an answer from before the check-in is none
        self.assertEqual(self.play((1100, 1, early, None), (1399, 1, early, None), (1400, 1, early, None))[1:],
                         [([], None), ([], "got no answer in 5 minutes")])
        self.assertEqual(self.play((1100, 1, None, None), (1400, 1, None, None), (1415, 1, None, None), (1800, 1, None, None))[2:],
                         [([], None), ([], None)])          # the lead hears it once, and it stays open
        self.assertEqual((self.w["escalated"], self.w["closed"]), (True, False))
        self.play((1100, 1, None, None), (1400, 1, None, None), (1500, 1, dict(op="log", at=1450), None))
        self.assertEqual((self.w["escalated"], self.w["closed"]), (True, True))

    def test_an_owner_that_is_not_reached_goes_to_the_lead_at_once_and_once(self):
        self.assertEqual(self.play((1050, 1, None, "why"), (1100, 1, None, "why"), (1115, 1, None, "why"), (1500, 1, None, "why")),
                         [([], None), (["late"], "why"), ([], None), ([], None)])
        self.assertEqual(self.play((1100, 1, None, None), (1130, 1, None, "later"))[1], ([], "later"))

    def test_who_is_not_reached(self):
        native, sender = {}, dict(state=["s"], send=["s"])
        cfg = {"meta": {"lead": ["lead"]}, "members": dict(a=native, b=sender, c=dict(sender, answer_send=["s"]), d=dict(agent="codex"),
                                                           e=dict(send=["s"]), f=dict(out="away"))}
        failed = (7, 'send exited 1. It should get "Run: x": a timed result is ready', None)
        for who, member, bad, text in (
                ("a", {}, None, None), ("c", {}, None, None), ("lead", dict(state="gone"), failed, None),
                ("a", dict(state="busy"), None, None), ("a", dict(state="shell"), None, None), ("a", dict(state="unreadable"), None, None),
                ("b", {}, None, "no answer_send"), ("d", {}, None, "no answer_send"), ("e", {}, None, "no answer_send"),
                ("f", {}, None, "marked out"), ("old", {}, None, "not in the team"), ("a", dict(state="gone"), None, "has no session"),
                ("a", dict(state="waiting"), None, "waits in a dialog"), ("a", dict(state="busy", job_blocker="ssh 48m"), None, "blocked by ssh 48m"),
                ("b", dict(state="busy", job_blocker="sleep 3m"), None, "blocked by sleep 3m"),
                ("c", {}, failed, "cannot wake its owner: send exited 1")):
            with self.subTest(who=who, member=member):
                why = job_watch.undelivered(cfg, who, member, bad)
                self.assertTrue(why is None if text is None else why.endswith(text) or text in why, why)
                self.assertNotIn("Run:", why or "")

    def test_output_alone_is_saved_only_now_and_then(self):
        w = job_watch.step(self.item, job_watch.begin(self.item), None, None, {"last_output": 1001}, 1001)[0]
        self.assertEqual(job_watch.step(self.item, w, None, None, {"last_output": 1005}, 1005)[0], w)
        self.assertEqual(job_watch.step(self.item, w, None, None, {"last_output": 1031}, 1031)[0]["last_output"], 1031)


class Jobs(Case):
    cli, gate, tick, live, finish = (getattr(test_timed.Timed, name) for name in ("cli", "gate", "tick", "live", "finish"))
    wake_round = test_timed.Timed.wake_round

    def setUp(self):
        super().setUp()
        self.gate()
        self.live()
        self.restart()

    def restart(self):
        self.runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.addCleanup(lambda runner=self.runner: [p.wait(timeout=10) for p in runner.children])

    def job(self, code, *options, who="ada"):
        self.cli("job", "run", "--timeout", "30s", *options, "--", sys.executable, "-c", code, who=who)
        self.addCleanup(self.stop)
        self.tick()

    def stop(self):
        with eng.data() as db:
            for item in TimedRepo(db).items("job", active=True):
                TimedRepo(db).change(item["id"], "cancelling" if item["status"] == "running" else "cancelled")
        self.tick()

    def saved(self, name="job_watch"):
        with eng.data() as db:
            return value(db, name) or {}

    def watch(self, **change):
        with eng.data() as db:
            saved = value(db, "job_watch")
            token, w = list(saved.items())[-1]
            if change:
                value(db, "job_watch", {**saved, token: {**w, **change}})
        return w

    def member(self, **state):
        with eng.data() as db:
            value(db, "states", {"ada": dict(state="busy", since=1., used=0, **state)})

    def until(self, check, seconds=8):
        end = time.monotonic() + seconds
        while not (found := check()):
            self.assertLess(time.monotonic(), end, self.saved())
            self.tick()
            time.sleep(.05)
        return found

    def told(self, who="ada"):
        with eng.data() as db:
            return [r[0] for r in db.execute("SELECT text FROM message WHERE member=? ORDER BY id", (who,))]

    def lead(self):
        return self.cli("notices", who="lead")

    def test_a_silent_job_wakes_at_the_heartbeat_and_else_at_the_eta(self):
        self.job("print('started', flush=True); " + HANG, "--eta", "1m", "--heartbeat", "2s", "--name", "beat")
        text, = self.until(self.told)
        self.assertLess(time.time() - self.watch()["started"], 12)
        for part in ("job 1 beat: missed its heartbeat", "ETA 1m", "last output 2s ago", "| started", "Processes: ", "(pid ",
                     'aem job extend 1 10m "WHY"', "aem job cancel 1", "aem job log 1"):
            self.assertIn(part, text)
        self.assertEqual(self.watch()["state"], "silent")
        self.assertIn("started", self.cli("job", "log", "1"))
        self.assertIn("running", self.cli("job", "list"))
        self.job(HANG, "--eta", "3s", "--name", "plain")
        started = self.watch()["started"]
        self.until(lambda: len(self.told()) == 2)
        self.assertGreaterEqual(time.time() - started, 3)
        self.assertIn("job 2 plain: past its ETA", self.told()[1])
        self.assertIn("No output yet", self.told()[1])

    def test_restart_during_silence_keeps_heartbeat_and_escalation_visible(self):
        self.job(HANG, "--eta", "1m", "--heartbeat", "2s", "--name", "quiet")
        self.member(job_blocker="sleep 5m")
        self.restart()
        text, = self.until(self.told)
        self.assertIn("missed its heartbeat", text)
        self.assertIn("No output yet", text)
        self.assertIn("(pid ", text)
        self.assertIn("blocked by sleep", self.lead())

        def picture():
            return dash.plain(dash.picture(dash.snapshot(), 120, 36, time.time()))

        self.restart()
        self.tick()
        self.assertEqual(self.told(), [text])
        self.assertIn("job #1", picture())
        self.assertIn("silent", picture())
        self.cli("job", "log", "1", who="lead")
        self.tick()
        self.assertNotIn("job #1", picture())
        self.assertNotIn("STILL OPEN", self.lead())
        self.cli("job", "cancel", "1")
        self.until(lambda: len(self.told()) == 2)
        self.assertIn("cancelled", self.told()[-1])
        self.assertIn("ended", picture())

    def test_a_late_job_wakes_once_and_again_only_at_the_new_time(self):
        self.job(PRINTS, "--eta", "1s")
        self.until(self.told)
        for _ in range(10):
            self.tick()
            time.sleep(.05)
        self.assertEqual(len(self.told()), 1)
        self.cli("job", "extend", "1", "3s", "needs more")
        new = self.saved("job_answers")[next(iter(self.saved()))]["eta_at"]
        self.tick()
        self.assertEqual((self.watch()["state"], self.watch()["eta_at"]), ("on time", new))
        self.cli("job", "log", "1")
        while time.time() < new - .3:
            self.tick()
            self.assertEqual(len(self.told()), 1)
            time.sleep(.05)
        self.until(lambda: len(self.told()) == 2)
        self.assertIn("missed its ETA again", self.lead())

    def test_each_check_in_gets_its_own_wake(self):
        def typed():
            with eng.data() as db:
                return [r[0] for r in db.execute("SELECT key FROM notice WHERE types='next' ORDER BY id")]
        with patch("window.type_line", side_effect=lambda cfg, pane, text, before_enter: before_enter()):
            self.job(HANG, "--eta", "1s")
            self.until(self.told)
            self.wake_round()
            self.assertIn("past its ETA", eng.next_task("ada"))
            self.cli("job", "cancel", "1")
            self.until(self.told)
            self.wake_round()
        self.assertEqual(len(typed()), 2)
        self.assertIn("cancelled", eng.next_task("ada"))

    def test_no_answer_stays_with_the_lead_until_it_is_closed(self):
        self.job(PRINTS, "--eta", "1s", "--name", "sample")
        self.until(self.told)
        self.assertNotIn("sample", self.lead())
        self.watch(asked_at=time.time() - 299)
        self.tick()
        self.assertNotIn("sample", self.lead())
        self.watch(asked_at=time.time() - 301)
        self.restart()                                              # the wait goes on after a restart
        self.tick()
        self.assertEqual((self.watch()["escalated"], self.watch()["closed"]), (True, False))
        cfg, decision = eng.team(), dict(urgent=[], collected=[], free=[], thin=None, activity="self: none")
        for _ in range(2):                                          # reading does not close it
            text = self.lead()
            self.assertEqual(text.count("got no answer in 5 minutes"), 1)
            self.assertIn("STILL OPEN", text)
            with eng.data() as db:
                self.assertIn("decide: ada job 1 sample: got no answer", loop.format_checkin(db, cfg, dict(decision), time.time()))
        with eng.data() as db:
            from engine import lead_items
            value(db, "last_lead_prompt", 0.)
            self.assertEqual(lead_items.reminders(db, cfg, time.time() + 1801)[0], 1)
        self.cli("job", "log", "1", who="lead")
        self.tick()
        self.assertTrue(self.watch()["closed"])
        self.assertNotIn("sample", self.lead())
        with eng.data() as db:
            self.assertNotIn("sample", loop.format_checkin(db, cfg, dict(decision), time.time()))

    def test_a_blocked_owner_sends_it_straight_to_the_lead(self):
        self.member(job_blocker="ssh 48m")
        self.job(HANG, "--eta", "1s")
        self.until(self.told)
        self.assertIn("blocked by ssh 48m", self.lead())
        self.stop()
        self.until(lambda: len(self.told()) == 2)               # the end closes it
        self.assertTrue(self.watch()["closed"])
        self.assertNotIn("STILL OPEN", self.lead())

    def sender(self, *results, **more):
        """ada gets its lines through a send command that gives these results."""
        cfg = eng.team()
        cfg["members"]["ada"].update(state=["state"], send=["send"], answer_send=["answer"], **more)
        eng.config("lead", json.dumps(cfg))
        run = patch("loop._run_cmd", side_effect=[(rc, text, "", None) for rc, text in results]).start()
        self.addCleanup(patch.stopall)
        return run

    def escalations(self):
        """The lead's notices about jobs, and the open items."""
        with eng.data() as db:
            sent = [r[0] for r in db.execute("SELECT text FROM notice WHERE types IS NULL AND told IS NULL ORDER BY id")]
            return sent, job_watch.open_escalations(db)

    def settled(self, run, sends):
        """More rounds and ticks change nothing."""
        for _ in range(3):
            self.wake_round()
            self.tick()
        self.assertEqual((run.call_count, len(self.told()), len(self.escalations()[1])), (sends, 1, 1))

    def closes(self):
        self.assertIn("STILL OPEN", self.lead())
        self.cli("job", "log", "1", who="lead")
        self.tick()
        self.assertNotIn("STILL OPEN", self.lead())
        self.assertEqual(self.escalations(), ([], []))

    def test_an_owner_without_a_way_to_be_woken_goes_straight_to_the_lead(self):
        run = self.sender()
        cfg = eng.team()
        del cfg["members"]["ada"]["answer_send"]
        eng.config("lead", json.dumps(cfg))
        self.job(HANG, "--eta", "1s", "--name", "sample")
        self.until(self.told)
        (text,), (item,) = self.escalations()
        for part in ("job 1 sample: cannot reach its owner, who has no answer_send", 'aem job extend 1 10m "WHY"'):
            self.assertIn(part, text)
        self.settled(run, 0)
        self.assertIn("past its ETA", eng.next_task("ada"))          # by hand it is still there
        self.closes()

    def test_an_owner_that_goes_out_while_it_is_asked_goes_to_the_lead(self):
        self.job(HANG, "--eta", "1s")
        self.until(self.told)
        self.assertEqual(self.escalations(), ([], []))
        eng.out("lead", "ada", "away")
        self.tick()
        (text,), _ = self.escalations()
        self.assertIn("marked out", text)
        self.tick()
        self.assertEqual(len(self.escalations()[0]), 1)
        self.closes()

    def test_a_job_of_a_removed_member_comes_to_the_lead_once(self):
        self.job(HANG, "--eta", "1s")
        cfg = eng.team()
        del cfg["members"]["ada"]
        eng.write(cfg)
        self.until(lambda: self.escalations()[0])
        (text,), items = self.escalations()
        self.assertIn("not in the team any more", text)
        self.assertEqual(len(items), 1)

    def test_a_failed_delivery_goes_to_the_lead_once_but_busy_does_not(self):
        run = self.sender((2, "busy"), (1, "pane is gone"))
        self.job(HANG, "--eta", "1s", "--name", "sample")
        self.until(self.told)
        self.wake_round()
        self.tick()
        self.assertEqual((run.call_count, self.escalations()), (1, ([], [])))
        self.wake_round()
        self.tick()
        (text,), _ = self.escalations()                             # instead of the notice that names no job
        self.assertIn("job 1 sample: cannot wake its owner: pane is gone", text)
        self.assertIn("aem job cancel 1", text)
        self.settled(run, 2)
        self.closes()

    def test_a_delivered_check_in_waits_for_its_answer(self):
        run = self.sender((0, "typed"))
        self.job(HANG, "--eta", "1s")
        self.until(self.told)
        self.wake_round()
        for _ in range(3):
            self.wake_round()
            self.tick()
        self.assertEqual((run.call_count, len(self.told()), self.escalations()), (1, 1, ([], [])))

    def test_a_second_job_behind_a_failed_wake_also_goes_to_the_lead(self):
        run = self.sender((1, "pane is gone"))
        self.job(HANG, "--eta", "1s", "--name", "first")
        self.until(self.told)
        self.wake_round()
        self.tick()
        self.job(HANG, "--eta", "1s", "--name", "second")
        self.until(lambda: len(self.told()) == 2)
        sent, items = self.escalations()
        self.assertEqual((run.call_count, len(sent), len(items)), (1, 2, 2))
        self.assertIn("job 2 second: cannot wake its owner: pane is gone", sent[1])
        eng.next_task("ada")                                        # it read them: the next wake counts anew
        with eng.data() as db:
            from store.loop_notices import failed_wake
            self.assertIsNone(failed_wake(db, "ada", value(db, "timed_wakes") or {}))

    def test_a_job_of_the_lead_is_a_notice_and_no_failure(self):
        self.job(HANG, "--eta", "1s", "--name", "sample", who="lead")
        self.until(lambda: self.escalations()[0])
        self.tick()
        (text,), items = self.escalations()
        self.assertIn("job 1 sample: past its ETA", text)
        self.assertEqual(items, [])

    def test_cancel_and_timeout_leave_no_process_and_wake_the_owner(self):
        pids = Path(self.dir, "pids")
        code = (f"import os, subprocess, sys, time\nchild = subprocess.Popen(['sleep', '60'])\n"
                f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}'); print('last words', flush=True); time.sleep(60)")
        for item, result in (("1", "cancelled"), ("2", "timed out")):
            with self.subTest(result):
                pids.unlink(missing_ok=True)
                self.job(code, "--eta", "20s", *(["--timeout", "2s"] if item == "2" else []))
                self.until(lambda: pids.exists() and len(pids.read_text().split()) == 2)
                running = [int(p) for p in pids.read_text().split()]
                if item == "1":
                    self.until(lambda: self.watch()["last_output"])
                    self.cli("job", "cancel", "1")
                count = len(self.told())
                self.until(lambda: len(self.told()) > count)
                self.assertIn(f"{result}, exit -15, ran ", self.told()[-1])
                self.assertIn("| last words", self.told()[-1])
                for pid in running:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                self.assertEqual(self.watch()["state"], "ended")

    def test_every_other_end_wakes_the_owner_with_its_code(self):
        for n, (code, part) in enumerate((("print('bye')", "finished, exit 0"), ("raise SystemExit(5)", "finished, exit 5"),
                                          ("import os; os.kill(os.getpid(), 9)", "exit -9"), ("raise SystemExit(126)", "refused, exit 126"))):
            with self.subTest(part):
                self.job(code, "--eta", "20s")
                self.until(lambda: len(self.told()) == n + 1)
                self.assertIn(part, self.told()[-1])
        self.assertIn("| bye", self.told()[0])
        self.assertEqual(self.lead().count("job "), 0)

    def test_a_restart_keeps_the_eta_and_reports_an_end_in_between(self):
        self.job("import time; time.sleep(2)", "--eta", "1s", "--name", "short")
        self.job(HANG, "--eta", "3s", "--name", "long")
        self.assertEqual(self.told(), [])
        time.sleep(3.2)                                             # AEM is away
        self.restart()
        self.tick()
        short, long = sorted(self.told(), key=lambda text: "long" in text)
        self.assertIn("job 1 short: finished, exit 0", short)      # it ended: no check-in any more
        self.assertIn("job 2 long: past its ETA. Running 3s", long)
        self.restart()
        self.tick()
        self.assertEqual(len(self.told()), 2)

    def test_a_lost_run_wakes_the_owner_and_the_lead(self):
        # Only the test's own shim is stopped. A child started before the stop exits by itself.
        self.job("import time; time.sleep(.5)", "--eta", "20s")
        with eng.data() as db:
            path = Path(TimedRepo(db).get(1)["last"]["log"])
        self.runner.children[0].kill()
        self.runner.children[0].wait(timeout=5)
        self.until(self.told)
        self.assertFalse(path.with_suffix(".exit").exists())
        self.assertIn("wrapper lost", self.told()[0])
        self.assertIn("may still run", self.told()[0])
        self.assertIn("wrapper lost", self.lead())

    def test_a_new_run_starts_clean(self):
        self.job("pass", "--eta", "1m", "--every", "1m")
        self.until(lambda: self.tick(61) or self.saved())
        first = next(iter(self.saved()))
        with eng.data() as db:
            value(db, "job_answers", {first: dict(op="extend", at=1., eta_at=9e9, reason="")})
            value(db, "job_watch", {first: dict(value(db, "job_watch")[first], state="ended", ended=time.time() - 2 * job_watch.KEEP)})
            db.execute("UPDATE timed SET status='active', due=? WHERE id=1", (time.time(),))
            db.execute("UPDATE job_run SET ended=1, result='finished'")
        self.tick()
        (token, w), = self.saved().items()
        self.assertNotEqual(token, first)
        self.assertEqual((w["asked"], w["escalated"]), (0, False))

    def test_the_event_queue_acts_on_time_without_a_lock_before(self):
        self.job(PRINTS, "--eta", "1m", "--heartbeat", "20s")
        events, queue = TimedEvents(self.team, eng.team, loop.CHECK_TTL), EventQueue()
        self.addCleanup(events.close)

        def due(wall):
            queue.deadlines.clear()
            with patch("store.db.transaction", side_effect=AssertionError("a probe takes no lock")):
                events.probe(queue, self.runner, 10, wall)
            return queue.deadlines.get("timed")
        self.until(lambda: self.watch()["last_output"] or self.watch()["eta_at"])
        now = time.time()
        self.assertIsNone(due(now))
        started = self.watch()["started"]
        self.assertEqual(due(started + 61), 10)
        self.tick(61)
        self.assertEqual(len(self.told()), 1)
        self.assertIsNone(due(started + 62))
        with eng.data() as db:
            key = value(db, "timed_wakes")["ada"]
            loop.keep(db, [loop.notice("NOW", f"not typed {key}", "ada", None, "pane is gone", "lead")], now)
        self.assertEqual(due(started + 63), 10)                     # its wake failed
        with eng.data() as db:
            db.execute("DELETE FROM notice")
        self.assertIsNone(due(started + 64))
        eng.out("lead", "ada", "away")
        self.assertEqual(due(started + 65), 10)                     # it is out now
        eng.out("lead", "ada", None)
        self.assertIsNone(due(started + 66))
        self.member(job_blocker="ssh 3m")
        self.assertEqual(due(started + 67), 10)                     # it is blocked now

    def test_a_run_goes_on_when_hosting_is_switched_off(self):
        self.job(HANG, "--eta", "1s")
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-c", "pass")
        cfg = eng.team()
        del cfg["meta"]["shell_gate"]
        eng.write(cfg)
        self.until(self.told)
        self.assertIn("past its ETA", self.told()[0])
        self.cli("job", "cancel", "1")
        self.until(lambda: len(self.told()) == 2)
        with eng.data() as db:
            self.assertEqual(TimedRepo(db).get(2)["status"], "waiting")

    def test_a_run_from_before_the_upgrade_is_taken_over(self):
        self.job(PRINTS, "--eta", "1s")
        with eng.data() as db:
            value(db, "job_watch", {})
        self.until(self.told)
        self.assertIn("past its ETA", self.told()[0])

    def test_blocking_commands_outside_aem_stay_in_the_summary(self):
        with eng.data() as db:
            value(db, "job_process", {"a": dict(owner="m1", name="ada", program="ssh 12m", started=1., told=2., lead=3., closed=False),
                                      "b": dict(owner="m1", name="ada", program="old 12m", started=1., told=2., lead=3., closed=True),
                                      "c": dict(owner="m1", name="ada", program="new 12m", started=1., told=2., lead=None, closed=False)})
            self.assertEqual([e["text"] for e in job_watch.open_escalations(db)], ["ada: ssh 12m still runs outside AEM"])


if __name__ == "__main__":
    unittest.main()
