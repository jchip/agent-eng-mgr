"""A job says when it should end. Its owner or the lead answers for a running one."""
import contextlib
import io
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import test_timed
from test_eng import eng
from store.state import value
from store.timed import TimedRepo

SLEEP = (sys.executable, "-c", "import time; time.sleep(30)")
QUICK = (sys.executable, "-c", "pass")


class JobEta(test_timed.Timed):
    # The tests of the parent class run in its own module.
    locals().update({name: None for name in dir(test_timed.Timed) if name.startswith("test_")})

    def job(self, item=1):
        with eng.data() as db:
            return TimedRepo(db).get(item)

    def answers(self):
        with eng.data() as db:
            return value(db, "job_answers") or {}

    def run_job(self, *options, command=SLEEP):
        return self.cli("job", "run", "--eta", "1m", *options, "--", *command)

    def start(self, *options):
        self.gate()
        self.live()
        self.run_job(*options)
        self.tick()
        self.addCleanup(self.stop)
        self.log_exists()
        return self.job()

    def log_exists(self):
        """The detached runner makes the log a moment after the start."""
        end = time.monotonic() + 10
        while not os.path.exists(self.job()["last"]["log"]):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)

    def stop(self):
        with eng.data() as db:
            rows = TimedRepo(db).items("job")
        for row in rows:
            if row["status"] == "running":
                self.cli("job", "cancel", str(row["id"]))
                self.finish("cancelled", item=str(row["id"]))

    def refused(self, why, *args, **k):
        with self.assertRaisesRegex(SystemExit, why):
            self.cli(*args, **k)

    def test_eta_is_required_behind_the_gate(self):
        self.refused("meta.shell_gate", "job", "run", "--", *QUICK)
        self.gate()
        for timing in ((), ("--at", "23:59"), ("--every", "1m"), ("--in", "5m")):
            self.refused("aem job run --eta 12m -- COMMAND", "job", "run", *timing, "--", *QUICK)
        for flag in ("--eta", "--heartbeat", "--timeout"):
            for bad in ("0m", "12", "soon", ""):
                self.refused("positive duration", "job", "run", "--eta", "1m", flag, bad, "--", *QUICK)
        for extra in (("--wake", "fail"), ("--wake", "never"), ("--wake-match", "x")):
            self.refused("every job end wakes", "job", "run", "--eta", "1m", *extra, "--", *QUICK)
        self.assertEqual(self.cli("job", "list", "--all").strip(), "none")

    def test_the_shared_gate_check_covers_jobs_only(self):
        self.gate()
        with patch("cli.timed.jobs_enabled", return_value=False):
            self.refused("meta.shell_gate", "job", "run", "--", *QUICK)
            self.cli("monitor", "add", "--every", "30s", "--", *QUICK)
            self.cli("schedule", "add", "--in", "5m")

    def test_a_renamed_monitor_gate_keeps_its_authority_in_both_modes(self):
        wrapper = Path(self.dir, "only-checks")
        wrapper.write_text("import sys\nraise SystemExit(0 if sys.argv[1:] == ['sample-poll'] else 126)")
        cfg = eng.team()
        cfg["meta"]["shell_gate"] = [sys.executable, "-I", str(wrapper)]
        self.live()
        for item, enabled in enumerate((False, True), 1):
            cfg["meta"]["job_hosting"] = enabled
            eng.config("lead", json.dumps(cfg))
            self.refused("aem job run --eta", "job", "run", "--", *QUICK)
            self.run_job(command=QUICK)
            self.assertIn("refused", self.finish("Exit   126", item=str(item)))
            self.assertIn("refused, exit 126", eng.next_task("ada"))
        self.cli("monitor", "add", "--every", "10s", "--max-runs", "1", "--wake", "never", "--", "sample-poll")
        self.tick(11)
        self.finish("Exit   0", "monitor", "3")
        self.assertNotIn("monitor 3", eng.next_task("ada"))

    def test_the_progress_file_is_archived_with_its_run(self):
        old = time.time() - 8 * 86400
        with eng.data() as db:
            repo = TimedRepo(db)
            item = repo.add("job", "sample", "ada", old, {})
            base = Path(eng.folder(), "jobs", str(item), "settled.log")
            base.parent.mkdir(parents=True)
            for suffix in (".log", ".progress"):
                base.with_suffix(suffix).write_text("fixture")
            repo.start(repo.get(item), old, "settled", str(base))
            repo.finish(repo.get(item), old, 0, "finished", None, False)

        def listed():
            return json.loads(self.cli("job", "archive-list", who="lead"))[0]["files"]
        self.assertEqual(listed(), [str(base), str(base.with_suffix(".progress"))])
        base.with_suffix(".progress").unlink()
        base.with_suffix(".progress").symlink_to(self.file)
        self.assertEqual(listed(), [str(base)])

    def test_the_hard_limit_and_the_heartbeat(self):
        self.gate()
        self.assertIn("ETA 60s, hard limit 600s", self.run_job())
        self.assertIn("ETA 300s, hard limit 900s",
                      self.cli("job", "run", "--eta", "5m", "--heartbeat", "2m", "--", *QUICK))
        self.cli("job", "run", "--eta", "5m", "--timeout", "7m", "--", *QUICK)
        specs = [self.job(n)["spec"] for n in (1, 2, 3)]
        self.assertEqual([(s["eta"], s.get("heartbeat"), s["timeout"]) for s in specs],
                         [(60, None, 600), (300, 120, 900), (300, None, 420)])
        self.assertNotIn("heartbeat", specs[0])
        shown = self.cli("job", "show", "2")
        self.assertIn("ETA   300s", shown)
        self.assertIn("Heartbeat   120s", shown)

    def test_monitors_and_schedules_need_no_eta(self):
        self.gate()
        self.cli("monitor", "add", "--every", "30s", "--wake", "never", "--", *QUICK)
        self.cli("schedule", "add", "--in", "5m")
        self.assertEqual(self.job(1)["spec"]["timeout"], 10)
        self.assertNotIn("eta", self.job(1)["spec"])
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.refused("^2$", "monitor", "add", "--every", "30s", "--eta", "1m", "--", *QUICK)
        self.assertIn("unrecognized arguments: --eta", said.getvalue())

    def test_extend_then_log_keeps_the_new_time_and_cancel_is_recorded(self):
        row = self.start()
        token, before = row["last"]["token"], time.time()
        # Options may stand between the words.
        said = self.cli("job", "extend", "1", "10m", "--from", "ada", "slow  link\nagain")
        self.assertIn("The hard limit stays", said)
        self.assertIn("comes first", said)
        answer = self.answers()[token]
        self.assertEqual((answer["op"], answer["reason"]), ("extend", "slow link again"))
        self.assertAlmostEqual(answer["eta_at"], before + 600, delta=5)
        self.assertAlmostEqual(answer["at"], before, delta=5)
        self.cli("job", "log", "1", who="lead")
        logged = self.answers()[token]
        self.assertEqual((logged["op"], logged["eta_at"]), ("log", answer["eta_at"]))
        self.assertEqual(self.job()["spec"]["timeout"], 600)
        self.cli("job", "cancel", "1", who="lead")
        self.assertEqual((self.answers()[token]["op"], self.answers()[token]["eta_at"]), ("cancel", answer["eta_at"]))
        self.finish("cancelled")
        self.cli("job", "log", "1")
        self.assertEqual(self.answers()[token]["op"], "cancel")

    def test_only_the_owner_or_lead_answers_and_only_for_a_running_job(self):
        self.gate()
        self.run_job()
        self.refused("cannot extend while active", "job", "extend", "1", "1m", "why")
        self.live()
        self.tick()
        self.addCleanup(self.stop)
        for who_cannot in (("extend", "1", "1m", "why"), ("log", "1"), ("cancel", "1")):
            self.refused("only the owner or lead", "job", *who_cannot, who="ben")
        self.refused('extend ID 10m "WHY"', "job", "extend", "1", "1m")
        self.refused("say why", "job", "extend", "1", "1m", "  ")
        self.refused("say why", "job", "extend", "1", "1m", "x" * 201)
        self.refused("positive duration", "job", "extend", "1", "0m", "why")
        self.refused("unexpected arguments: more", "job", "show", "1", "more")
        self.refused("are for job run", "job", "log", "1", "--eta", "1m")
        self.assertEqual(self.answers(), {})

    def test_an_extension_does_not_move_the_hard_limit(self):
        self.start("--timeout", "1s")
        self.cli("job", "extend", "1", "1h", "more")
        self.finish("timed out")
        self.refused("cannot extend while done", "job", "extend", "1", "1m", "why")

    def test_the_next_run_starts_without_the_answer(self):
        self.gate()
        self.live()
        self.run_job("--every", "1m", "--max-runs", "2", command=(sys.executable, "-c", "import time; time.sleep(1)"))
        self.tick(61)
        first = self.job()["last"]["token"]
        self.cli("job", "extend", "1", "10m", "why")
        self.finish("Exit   0")
        self.tick(130)
        second = self.job()["last"]["token"]
        self.assertNotEqual(first, second)
        self.assertNotIn(second, self.answers())
        self.log_exists()
        self.cli("job", "log", "1")
        self.assertEqual(list(self.answers()), [second])
        self.assertNotIn("eta_at", self.answers()[second])
        self.finish("done")

    def test_a_job_saved_with_a_filter_wakes_and_says_so(self):
        self.gate()
        for _ in range(3):
            self.run_job(command=QUICK)
        with eng.data() as db:
            repo = TimedRepo(db)
            for item, old in ((1, dict(wake="never")), (2, dict(match="absent"))):
                spec = {**repo.get(item)["spec"], **old}
                del spec["eta"]
                db.execute("UPDATE timed SET spec=? WHERE id=?", (json.dumps(spec), item))
        self.live()
        for item in "123":
            self.finish("Exit   0", item=item)
        told = eng.next_task("ada").splitlines()
        lines = {n: next(line for line in told if f"job {n}" in line) for n in "123"}
        for item in "12":
            self.assertIn("filter no longer applies", lines[item])
        self.assertNotIn("filter", lines["3"])

    def test_cancel_of_a_filtered_legacy_job_keeps_its_spec_and_wakes(self):
        self.gate()
        self.run_job()
        with eng.data() as db:
            spec = TimedRepo(db).get(1)["spec"]
            del spec["eta"]
            spec["wake"] = "never"
            db.execute("UPDATE timed SET spec=? WHERE id=1", (json.dumps(spec),))
        self.live()
        self.tick()
        self.addCleanup(self.stop)
        self.log_exists()
        token = self.job()["last"]["token"]
        with eng.data() as db:
            self.assertIsNone(value(db, "job_watch")[token]["eta_at"])
        self.stop()
        first = next(line for line in eng.next_task("ada").splitlines() if "job 1" in line)
        self.assertIn("cancelled", first)
        self.assertIn("filter no longer applies", first)
        self.assertEqual(self.job()["spec"], spec)

    def test_a_malformed_gate_holds_a_queued_job_until_repaired(self):
        self.gate()
        self.live()
        self.run_job(command=QUICK)
        cfg = eng.team()
        cfg["meta"]["shell_gate"].append("")
        with eng.data() as db, patch.object(self.runner, "launch") as launch:
            self.runner.tick(db, cfg, time.time(), True)
            launch.assert_not_called()
            self.assertEqual(TimedRepo(db).get(1)["status"], "waiting")
        self.finish("Exit   0")
