"""Real jobs: what they show while they run, and that nothing of them is left after a stop."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_timed
from test_eng import ROOT, eng
from agents.codex_layout import _invocation
from engine import job_progress, job_shim
from store.timed import TimedRepo
import loop

IGNORE = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"


def alive(pid):
    found = job_progress.processes()
    return found is not None and pid in found


class Shim(unittest.TestCase):
    """One run of the shim as the loop starts it, without a team."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name
        self.base = Path(self.dir, "run.log")
        self.pids = Path(self.dir, "pids")

    def start(self, *argv, timeout=20, gate=("/usr/bin/env",)):
        spec = dict(argv=list(argv), script=None, gate=list(gate), cwd=self.dir, timeout=timeout)
        with tempfile.TemporaryFile() as request:
            request.write(json.dumps(spec).encode())
            request.seek(0)
            self.shim = subprocess.Popen([sys.executable, "-I", os.path.join(ROOT, "eng/engine/job_shim.py"), str(self.base)],
                                         stdin=request, start_new_session=True)
        self.addCleanup(self.clean, self.shim, self.base, self.pids)

    def python(self, code, **more):
        self.start(sys.executable, "-c", code, **more)

    def clean(self, shim, base, pids):
        base.with_suffix(".cancel").touch()
        shim.wait(15)
        for pid in self.children(pids):
            try:
                # Only the fixture child has this private path as its final argument.
                if _invocation(pid)[0][-1:] == [os.fsencode(pids)]:
                    os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def children(self, pids=None):
        pids = pids or self.pids
        return [int(p) for p in pids.read_text().split()] if pids.exists() else []

    def until(self, check, seconds=10):
        end = time.monotonic() + seconds
        while not (found := check()):
            self.assertLess(time.monotonic(), end, job_progress.read(self.base))
            time.sleep(0.05)
        return found

    def cancel(self):
        self.base.with_suffix(".cancel").touch()
        self.shim.wait(8)                       # well before the time limit
        return self.outcome()

    def outcome(self):
        self.shim.wait(20)
        return json.loads(self.base.with_suffix(".exit").read_text())

    def read(self):
        return job_progress.read(self.base)

    def spawn(self, code, **popen):
        """Python code that starts a child, notes its process ID and waits until it is ready."""
        return (f"import subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', {code!r}, {str(self.pids)!r}], stdout=subprocess.PIPE, **{popen!r})\n"
                f"p.stdout.readline(); open({str(self.pids)!r}, 'a').write(str(p.pid) + ' ')\nprint('started', flush=True)\n")

    def test_last_output_time_and_lines_while_it_runs(self):
        self.python("import time\nfor i in range(8): print('line', i, flush=True)\nprint('part', end='', flush=True)\ntime.sleep(30)")
        seen = self.until(lambda: (r := self.read()) and r["lines"][-1:] == ["part"] and r)
        self.assertEqual(seen["lines"], ["line 4", "line 5", "line 6", "line 7", "part"])
        self.assertLess(abs(time.time() - seen["last_output"]), 5)
        time.sleep(1.5)
        self.assertEqual(self.read()["last_output"], seen["last_output"])      # silence is no output

    def test_the_log_and_the_processes_are_there_at_once(self):
        self.python("import time; print('small', flush=True); time.sleep(30)")
        self.until(lambda: self.base.exists() and self.base.read_bytes() == b"small\n", 4)
        self.until(lambda: self.read().get("children"), 4)      # before the second look

    def test_a_silent_job_has_no_output_time(self):
        self.python("import time; time.sleep(30)")
        seen = self.until(lambda: self.read().get("children") and self.read())      # also after a look at its processes
        self.assertEqual((seen["last_output"], seen["lines"], seen["survivors"], seen["ssh"]), (None, [], [], False))

    def test_lines_go_on_after_the_log_is_full(self):
        self.python("import os, time\nfor _ in range(200): os.write(1, b'x' * 8191 + b'\\n')\ntime.sleep(1)\n"
                    "print('after the limit', flush=True)\ntime.sleep(30)")
        seen = self.until(lambda: (r := self.read()) and r["lines"][-1:] == ["after the limit"] and r)
        self.assertEqual(self.base.stat().st_size, job_shim.LOG_LIMIT)
        self.assertNotIn(b"after the limit", self.base.read_bytes())
        self.assertEqual({len(line) for line in seen["lines"][:-1]}, {job_progress.LINE_BYTES})

    def test_children_with_name_id_and_age(self):
        self.python(self.spawn("print(1, flush=True); import time; time.sleep(60)") + "time.sleep(60)")
        self.until(self.children)
        child, = self.children()
        seen = self.until(lambda: any(f"(pid {child}, " in c for c in self.read().get("children", [])) and self.read())
        self.assertRegex(seen["children"][0], r"^\S.* \(pid \d+, \d+s\)$")
        self.assertEqual(len(seen["children"]), 2)
        self.cancel()
        self.assertEqual(self.read()["children"], [])

    def test_a_stop_ends_children_that_ignore_term_after_their_parent_ended(self):
        for own_group in (False, True):
            for how in ("cancel", "timeout"):
                with self.subTest(own_group=own_group, how=how):
                    self.setUp()
                    self.python(self.spawn(IGNORE, start_new_session=own_group) + "time.sleep(60)",
                                timeout=4 if how == "timeout" else 30)
                    child, = self.until(self.children)
                    self.assertTrue(alive(child))
                    got = self.cancel() if how == "cancel" else self.outcome()
                    self.assertEqual((got["rc"], got["result"]),
                                     (-signal.SIGTERM, "cancelled" if how == "cancel" else "timed out"))
                    self.assertNotIn("uncertain", got)
                    self.assertFalse(alive(child))
                    self.assertEqual(self.read()["survivors"], [])

    def test_a_stop_reports_a_detached_process_and_leaves_it_alone(self):
        """Its parent ended before the stop, so its place in the job is no longer proven."""
        middle = self.spawn(IGNORE, start_new_session=True) + "time.sleep(6)"
        self.python(f"import subprocess, sys, time\nsubprocess.run([sys.executable, '-c', {middle!r}])\ntime.sleep(60)")
        child, = self.until(self.children)
        self.until(lambda: any(f"(pid {child}, " in c for c in self.read().get("children", [])))
        parent = job_progress.processes()[child].parent
        self.until(lambda: not alive(parent), 15)
        got = self.cancel()
        self.assertTrue(alive(child))
        self.assertRegex(got["result"], rf"^cancelled; still alive: .* \(pid {child}, \d+s\)$")
        self.assertTrue(got["uncertain"])
        self.assertIn(f"(pid {child}, ", self.read()["survivors"][0])

    def test_a_normal_end_reports_what_it_left_in_the_background(self):
        self.python(self.spawn(IGNORE))
        got = self.outcome()
        child, = self.children()
        self.assertEqual(got["rc"], 0)
        self.assertRegex(got["result"], rf"^finished; still alive: .*\(pid {child}, ")
        self.assertNotIn("uncertain", got)
        self.assertTrue(alive(child))

    def test_a_pipeline_and_a_quick_job_leave_nothing(self):
        self.start("/bin/sh", "-c", "sleep 0.2 | cat; echo done")
        self.assertEqual(self.outcome()["result"], "finished")
        self.assertEqual((self.read()["lines"], self.read()["children"], self.read()["survivors"]), (["done"], [], []))

    def test_ssh_is_stopped_with_a_warning_about_the_remote_side(self):
        fake = Path(self.dir, "ssh")
        os.symlink("/bin/sleep", fake)              # the name is all that counts
        self.start(str(fake), "60")
        self.until(lambda: self.read())
        self.until(lambda: any(p.name == "ssh" and p.parent == self.shim.pid for p in (job_progress.processes() or {}).values()))
        got = self.cancel()
        self.assertEqual(got["result"], "cancelled; it used ssh, so the remote side may still run")
        self.assertTrue(self.read()["ssh"])
        self.assertEqual(self.read()["survivors"], [])

    def test_a_refused_and_a_missing_wrapper_end_with_a_reason(self):
        self.start("true", gate=(sys.executable, "-c", "print('not allowed'); raise SystemExit(126)"))
        got = self.outcome()
        self.assertEqual((got["rc"], got["result"], self.read()["lines"]), (126, "refused", ["not allowed"]))
        self.setUp()
        self.start("true", gate=(os.path.join(self.dir, "absent"),))
        self.assertIn("No such file", self.outcome()["result"])
        self.assertEqual(self.read(), {})

    def test_a_job_whose_processes_cannot_be_read_ends_as_uncertain(self):
        """A real job, with a ps that fails. Its group is ended, and the result says what isn't known."""
        fake = Path(self.dir, "bin", "ps")
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\necho '1 0 1 S Mon Jan 1 00:00:00 2024 sample'\nexit 1\n")
        fake.chmod(0o700)
        with patch.dict(os.environ, PATH=f"{fake.parent}:{os.environ['PATH']}"):
            self.python(self.spawn(IGNORE) + "time.sleep(60)")
        child, = self.until(self.children)
        got = self.cancel()
        self.assertFalse(alive(child))
        self.assertEqual(got["result"], "cancelled; still alive: " + job_progress.UNKNOWN)
        self.assertTrue(got["uncertain"])
        self.assertEqual(self.read()["survivors"], [job_progress.UNKNOWN])

    def test_other_processes_are_never_signalled(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.python(self.spawn(IGNORE) + "time.sleep(60)")
        self.until(self.children)
        self.cancel()
        self.assertIsNone(other.poll())


class Text(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.progress = job_progress.Progress(Path(temp.name, "run.log"))
        self.log = Path(temp.name, "run.log")

    def lines(self, *chunks):
        for chunk in chunks:
            self.progress.output(chunk)
        self.progress.save()
        return job_progress.read(self.log)["lines"]

    def test_lines_are_put_together_and_safe_to_show(self):
        self.assertEqual(self.lines(b"abc", b"\n", b"\n\n", b"d", b"ef\r\n", b"10%\r", b"20%\r", b"30%"), ["abc", "def", "30%"])
        self.assertEqual(self.lines(b"\n\x1b[31mred\x1b[0m \x07bell\x1b]0;title\x07\n", b"\xff\xc3\n"),
                         ["abc", "def", "30%", "red  bell", "\ufffd\ufffd"])

    def test_a_line_without_end_stays_small(self):
        self.lines(*[b"y" * 65536] * 4)
        self.assertEqual(len(self.progress.partial), job_progress.LINE_BYTES)

    def test_damaged_missing_or_old_snapshots(self):
        self.assertEqual(job_progress.read(self.log), {})
        self.progress.known = {5: job_progress.Process(5, 1, 5, time.time() - 125, "sample")}
        self.progress.save()
        self.assertEqual(job_progress.read(self.log)["children"], ["sample (pid 5, 2m)"])
        with patch("time.time", return_value=time.time() + job_progress.STALE + 5):
            self.assertEqual(job_progress.read(self.log)["children"], [])
        for text in ("", "{", "[]", "{}", "null"):
            self.log.with_suffix(".progress").write_text(text)
            self.assertEqual(job_progress.read(self.log), {})

    def test_a_reused_process_id_is_not_ours(self):
        old, new = job_progress.Process(5, 1, 5, 100, "sample"), job_progress.Process(5, 1, 5, 200, "other")
        self.progress.known = {5: old}
        second = old._replace(started=101)
        for found, rounding, known in ((new, 0, {}), (new, 1, {}), (second, 0, {}), (second, 1, {5: old})):
            with self.subTest(found=found, rounding=rounding), patch.object(job_progress, "ROUNDING", rounding), \
                    patch.object(job_progress, "processes", return_value={5: found}):
                self.progress.known = {5: old}
                self.assertEqual(self.progress.look(77), {})
                self.assertEqual(self.progress.known, known)            # the first start time stays, so it can't drift

    def test_a_failed_look_or_write_does_not_stop_the_job(self):
        with patch("subprocess.run", side_effect=OSError):
            self.assertIsNone(self.progress.look(1))
        with patch.object(Path, "write_text", side_effect=OSError):
            self.progress.save()
        self.assertTrue(self.progress.dirty)
        self.assertEqual(self.lines(b"later\n"), ["later"])

    def test_long_lists_are_cut(self):
        self.progress.known = {n: job_progress.Process(n, 1, 1, n, "sample") for n in range(1, 16)}
        self.progress.save()
        shown = job_progress.read(self.log)["children"]
        self.assertEqual((len(shown), shown[-1]), (job_progress.NAMES + 1, "and 5 more"))


class Signals(unittest.TestCase):
    """Process lists made for the test, and no real signal. The job is group 50. Process 60 left it for its own group."""
    ROOT = job_progress.Process(50, 1, 50, 100, "job")
    OUTSIDE = job_progress.Process(60, 50, 60, 110, "helper")
    ORPHAN = OUTSIDE._replace(parent=1)
    REUSED = job_progress.Process(60, 1, 60, 900, "stranger")
    LOST = "no list until the group got KILL"

    def stop(self, *looks):
        """Each look comes once, the last one again and again. Returns the signals in order and the progress."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        looks, sent = list(looks), []
        progress = job_progress.Progress(Path(temp.name, "run.log"))
        output = SimpleNamespace(progress=progress)

        def processes():
            if looks[0] == self.LOST and (-50, signal.SIGKILL) in sent:
                looks.pop(0)
            found = None if looks[0] == self.LOST else looks.pop(0) if len(looks) > 1 else looks[0]
            sent.append("look" if found is not None else "no look")
            return None if found is None else {p.pid: p for p in found}

        def pump(fd, output, wait):
            time.sleep(0.01)

        with patch.object(job_progress, "processes", processes), patch.object(job_shim, "pump", pump), \
                patch.object(job_shim, "GRACE", 0.1), \
                patch("os.kill", lambda pid, sig: sent.append((pid, sig))), \
                patch("os.killpg", lambda pid, sig: sent.append((-pid, sig))):
            job_shim.stop(50, None, output)
            left = job_shim.settle(50, progress)
        progress.finish(False, left is None)
        return sent, progress

    def signals(self, sent):
        return [s for s in sent if isinstance(s, tuple)]

    def test_a_verified_descendant_gets_term_then_kill_once_each(self):
        sent, progress = self.stop([self.ROOT, self.OUTSIDE], [self.ORPHAN])
        self.assertEqual(self.signals(sent), [(60, signal.SIGTERM), (-50, signal.SIGTERM), (60, signal.SIGKILL), (-50, signal.SIGKILL)])
        for i, event in enumerate(sent):
            if isinstance(event, tuple) and event[0] == 60:
                self.assertEqual(sent[i - 1], "look")
        self.assertRegex(progress.survivors[0], r"^helper \(pid 60, ")

    def test_no_single_kill_while_the_list_cannot_be_read(self):
        sent, progress = self.stop([self.ROOT, self.OUTSIDE], None)
        self.assertEqual(self.signals(sent), [(60, signal.SIGTERM), (-50, signal.SIGTERM), (-50, signal.SIGKILL)])
        self.assertEqual(progress.survivors, [job_progress.UNKNOWN])
        self.assertEqual(job_shim.summary("cancelled", progress), "cancelled; still alive: " + job_progress.UNKNOWN)

    def test_no_single_signal_at_all_without_a_first_look(self):
        sent, _ = self.stop(None)
        self.assertEqual(self.signals(sent), [(-50, signal.SIGTERM), (-50, signal.SIGKILL)])

    def test_the_kill_follows_when_the_same_process_is_seen_again(self):
        sent, _ = self.stop([self.ROOT, self.OUTSIDE], self.LOST, [self.ORPHAN])
        self.assertEqual(self.signals(sent)[-1], (60, signal.SIGKILL))
        self.assertEqual(sent[sent.index((60, signal.SIGKILL)) - 1], "look")

    def test_a_reused_id_is_never_signalled(self):
        for between in ([], [self.LOST]):
            with self.subTest(between=between):
                sent, progress = self.stop([self.ROOT, self.OUTSIDE], *between, [self.ROOT, self.REUSED])
                self.assertEqual([s for s in self.signals(sent) if s[0] == 60], [(60, signal.SIGTERM)])
                self.assertEqual([s.split()[0] for s in progress.survivors], ["job"])

    def test_a_reused_id_stays_foreign_when_it_is_seen_again(self):
        sent, _ = self.stop([self.ROOT, self.OUTSIDE], [self.ROOT, self.REUSED], *[None] * 3, [self.ROOT, self.REUSED])
        self.assertEqual([s for s in self.signals(sent) if s[0] == 60], [(60, signal.SIGTERM)])

    def test_an_id_reused_inside_the_group_gets_only_the_signals_of_the_group(self):
        inside = job_progress.Process(60, 50, 50, 900, "part")
        sent, _ = self.stop([self.ROOT, self.OUTSIDE], [self.ROOT, inside])
        self.assertEqual([s for s in self.signals(sent) if s[0] == 60], [(60, signal.SIGTERM)])

    def test_a_late_descendant_is_signalled_too(self):
        late = job_progress.Process(70, 50, 70, 120, "late")
        sent, _ = self.stop([self.ROOT], [self.ROOT, late])
        self.assertEqual([s for s in self.signals(sent) if s[0] == 70], [(70, signal.SIGTERM), (70, signal.SIGKILL)])

    def test_nothing_more_is_signalled_when_all_have_ended(self):
        sent, progress = self.stop([self.ROOT, self.OUTSIDE], [self.REUSED])
        self.assertEqual(self.signals(sent), [(60, signal.SIGTERM), (-50, signal.SIGTERM)])
        self.assertEqual(progress.survivors, [])


class Hosted(test_timed.Timed):
    def test_deadline_children_and_output_survive_a_restart_of_the_loop(self):
        self.gate()
        self.live()
        pids = Path(self.dir, "pids")
        code = (f"import subprocess, sys, time\np = subprocess.Popen([sys.executable, '-c', {IGNORE!r}])\n"
                f"open({str(pids)!r}, 'w').write(str(p.pid))\nprint('before', flush=True)\ntime.sleep(2)\nprint('after', flush=True)\n"
                "time.sleep(60)")
        self.cli("job", "run", "--eta", "1m", "--timeout", "5s", "--", sys.executable, "-c", code)
        self.tick()
        first, self.runner = self.runner, loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.assertEqual(self.runner.children, [])
        with eng.data() as db:
            log = TimedRepo(db).get(1)["last"]["log"]
        end = time.monotonic() + 8
        while "after" not in job_progress.read(log).get("lines", []):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        self.reap(first)                                        # it ends while no loop looks
        self.assertFalse(alive(int(pids.read_text())))
        self.finish("timed out")
        self.assertIn("timed out", eng.next_task("ada"))

    def test_a_cancelled_job_with_a_survivor_reaches_the_lead(self):
        self.gate()
        self.live()
        self.cli("job", "run", "--eta", "1m", "--", sys.executable, "-c", "import time; time.sleep(60)")
        self.tick()
        self.cli("job", "cancel", "1")
        self.tick()
        self.reap(self.runner)
        with eng.data() as db:
            path = Path(TimedRepo(db).get(1)["last"]["log"]).with_suffix(".exit")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), result="cancelled; still alive: sample (pid 5, 2m)", uncertain=True)))
        self.tick()
        self.assertIn("still alive: sample (pid 5, 2m)", self.cli("notices", who="lead"))


for name in dir(test_timed.Timed):                              # they run in their own module
    if name.startswith("test_"):
        setattr(Hosted, name, None)
del name


if __name__ == "__main__":
    unittest.main()
