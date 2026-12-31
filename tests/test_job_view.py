"""Jobs pane, prioritization, Needs the Lead job escalations, and narrow rendering."""
import ast
import contextlib
import io
import json
from pathlib import Path
import sys
import time
import unicodedata
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop
from store.state import value as state_value
from store.timed import TimedRepo
from views import jobs as jobs_view


class JobView(Case):
    def setUp(self):
        super().setUp()
        self.runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.addCleanup(self.reap, self.runner)

    def reap(self, runner):
        for child in runner.children:
            child.wait(timeout=10)

    def cli(self, *args, who="ada", body=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch("sys.stdin", io.StringIO(body)):
            eng.main([args[0], "--from", who, *args[1:]])
        return out.getvalue()

    def gate(self):
        cfg = eng.team()
        gate = Path(self.dir, "gate.py")
        gate.write_text("import sys, os\nos.execvp(sys.argv[1], sys.argv[1:])")
        cfg["meta"]["shell_gate"] = [sys.executable, str(gate)]
        eng.config("lead", json.dumps(cfg))

    def render(self, data, now, keys=b"", width=130, height=36, nav=None):
        nav = nav or dash.Navigation()
        if keys:
            if not nav._all_panes:
                dash.picture(data, width, height, now, nav)
            nav.keys(keys)
        frame = dash.picture(data, width, height, now, nav)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(t for t, _ in row)) for row in frame}, {width})
        return dash.plain(frame), nav

    def test_empty_case_key_binding_and_no_confusion_with_monitors_or_timers(self):
        self.gate()
        self.cli("monitor", "add", "--every", "30s", "--name", "sample-mon", "--", sys.executable, "-V")
        self.cli("schedule", "add", "--in", "1h", "--name", "sample-sched", "--message", "check status")
        data = dash.snapshot()
        data["states"]["ada"] = dict(agent="codex", state="idle", timer_end=time.time() + 120)
        now = time.time()
        text, nav = self.render(data, now, b"j")
        self.assertEqual(nav.pane, "Jobs")
        self.assertIn("[j] 🔧 Jobs", text)
        self.assertIn("no jobs", text)
        self.assertEqual(jobs_view.jobs_part(data, now)[4], [])
        self.assertGreaterEqual(len(dash.timers_part(data, now)[4]), 3)
        # Tab skips empty Jobs pane.
        _, nav = self.render(data, now, b"\t", nav=nav)
        self.assertNotEqual(nav.pane, "Jobs")
        # In chat layout D, j and g stay with chat rather than switching panes.
        _, nav = self.render(data, now, b"m", nav=nav)
        self.assertEqual(nav.layout, "D")
        _, nav = self.render(data, now, b"jg", nav=nav)
        self.assertEqual(nav.layout, "D")
        _, nav = self.render(data, now, b"mj", nav=nav)
        self.assertEqual((nav.layout, nav.pane), ("C", "Jobs"))

    def test_distinguishes_scheduled_and_paused_jobs(self):
        self.gate()
        self.cli("job", "run", "--eta", "1m", "--stdin", "--in", "1h", "--name", "future-job", body="echo hi\n")
        self.cli("job", "run", "--eta", "1m", "--stdin", "--in", "2h", "--name", "paused-job", body="echo pause\n")
        with eng.data() as db:
            TimedRepo(db).change(2, "paused")
        data = dash.snapshot()
        now = time.time()
        rows = jobs_view.jobs_part(data, now)[4]
        self.assertEqual(len(rows), 2)
        lines = ["".join(t for t, _ in row) for row in rows]
        self.assertIn("scheduled", lines[0])
        self.assertIn("future-job", lines[0])
        self.assertIn("paused", lines[1])
        self.assertIn("resume", lines[1])
        text, nav = self.render(data, now, b"j ")
        self.assertIn("Due   ", text)
        self.assertIn("aem job pause 1", text)

    def test_temporary_real_job_transitions_priority_narrow_retention_and_close(self):
        self.gate()
        with eng.data() as db:
            loop.value(db, "mode", "live")
        marker = Path(self.dir, "done.flag")
        script = (f"import pathlib, time\n"
                  f"print('step 1', flush=True)\n"
                  f"while not pathlib.Path({str(marker)!r}).exists():\n"
                  f"    time.sleep(0.05)\n")
        self.cli("job", "run", "--eta", "1m", "--timeout", "8s", "--name", "real-work",
                 "--", sys.executable, "-c", script)
        self.addCleanup(marker.touch)
        loop.run_timed(time.time(), self.runner)
        end = time.monotonic() + 5
        while True:
            data = dash.snapshot()
            token = data["jobs"][0]["last"]["token"]
            progress = data["job_progress"].get(token, {})
            if progress.get("lines") and progress.get("children"):
                break
            self.assertLess(time.monotonic(), end, progress)
            time.sleep(0.05)
        self.assertEqual(data["jobs"][0]["status"], "running")
        self.assertEqual(progress["lines"], ["step 1"])
        started = data["jobs"][0]["last"]["started"]

        # Without a heartbeat the Jobs pane still tracks the latest output.
        data["job_watch"][token]["last_output"] = started - 20
        rows = jobs_view.jobs_part(data, started + 10)[4]
        row_text = "".join(t for t, _ in rows[0])
        self.assertIn("on time", row_text)
        self.assertIn("ada", row_text)
        self.assertIn("10s/1m", row_text)
        self.assertIn(f"out {dash.ago(started + 10 - progress['last_output'])}", row_text)

        # Add a silent job and a late job; verify silent & late sort before on time.
        with eng.data() as db:
            state_value(db, "job_watch", {
                token: state_value(db, "job_watch")[token],
                "tok-late": {"notice": "late", "escalated_at": started, "item": 2, "name": "slow-build", "owner": "ada", "started": started - 120,
                             "eta_at": started - 60, "last_output": started - 10, "state": "late",
                             "escalated": True, "detail": "missed ETA", "closed": False},
                "tok-silent": {"notice": "silent", "escalated_at": started, "item": 3, "name": "hung-ssh", "owner": "ada", "started": started - 300,
                               "eta_at": started + 300, "last_output": None, "state": "silent",
                               "escalated": True, "detail": "no output", "closed": False},
            })
            state_value(db, "job_answers", {
                "tok-late": {"op": "extend", "at": started - 5, "eta_at": started + 30, "reason": "waiting on lock"}
            })
        data = dash.snapshot()
        data["states"]["ada"] = {"state": "shell", "job_blocker": "ssh 4m"}
        rows = jobs_view.jobs_part(data, started + 10)[4]
        self.assertEqual([r.key[1] for r in rows], [3, 2, 1])
        self.assertIn("out none", "".join(t for t, _ in rows[0]))
        self.assertIn("lead! extend/log/cancel", "".join(t for t, _ in rows[0]))

        # Unresolved escalations appear in Needs the Lead across layouts (including A).
        for layout_keys in (b"", b"ll"):
            text, _ = self.render(data, started + 10, layout_keys, width=80, height=24)
            self.assertIn("NEEDS THE LEAD", text)
            self.assertIn("job #3", text)
            self.assertIn("job #2", text)

        # Narrow display (40x24) and Space details popup preserve alignment and details.
        narrow, nav = self.render(data, started + 10, b"j ", width=40, height=24)
        self.assertIn("Job #3", narrow)
        self.assertIn("Blocker   ssh 4m", narrow)

        # Finish the real temporary job, retain ended escalation until closed.
        marker.write_text("done")
        end = time.monotonic() + 10
        while time.monotonic() < end:
            loop.run_timed(time.time(), self.runner)
            with eng.data() as db:
                if TimedRepo(db).get(1, "job")["status"] == "done":
                    break
            time.sleep(0.05)
        with eng.data() as db:
            self.assertEqual(TimedRepo(db).get(1, "job")["status"], "done")
            watches = json.loads(json.dumps(dash.read(db, "job_watch")))
            watches[token].update(state="ended", escalated=True, notice="sample", escalated_at=started, detail="ended after escalation", closed=False)
            watches["tok-late"]["closed"] = True
            watches["tok-silent"]["closed"] = True
            state_value(db, "job_watch", watches)
        data = dash.snapshot()
        text, _ = self.render(data, time.time(), width=80, height=24)
        self.assertIn("NEEDS THE LEAD", text)
        self.assertIn("job #1", text)
        self.assertNotIn("job #2", text.split("NEEDS THE LEAD")[1].split("Members")[0])

        # Closing the escalation removes it from Needs the Lead while retaining ended job in Jobs.
        with eng.data() as db:
            watches[token]["closed"] = True
            state_value(db, "job_watch", watches)
        data = dash.snapshot()
        text, _ = self.render(data, time.time(), b"j", width=80, height=24)
        self.assertIn("Nothing needs the lead", text)
        self.assertIn("real-work", text)
        self.assertIn("ended", text)

    def test_unmanaged_job_process_escalations_in_needs_the_lead(self):
        now = time.time()
        with eng.data() as db:
            # Owner-only (told set, lead None) must not appear in Needs the Lead.
            state_value(db, "job_process", {
                "101:10": {"owner": "ada", "name": "ada", "program": "sleep", "started": now - 650,
                           "told": now - 30, "lead": None, "blocked": False},
            })
        data = dash.snapshot()
        text, _ = self.render(data, now, width=80, height=24)
        self.assertIn("Nothing needs the lead", text)

        # Lead-escalated (blocked + unblocked) alongside concurrent job_watch escalation.
        with eng.data() as db:
            state_value(db, "job_watch", {
                "tok-w": {"notice": "silent", "escalated_at": now, "item": 7, "name": "build", "owner": "ben", "started": now - 900,
                          "eta_at": now - 300, "last_output": None, "state": "silent",
                          "escalated": True, "detail": "no output", "closed": False},
            })
            state_value(db, "job_process", {
                "101:10": {"owner": "ada", "name": "ada", "program": "ssh", "started": now - 720,
                           "told": now - 400, "lead": now - 100, "blocked": True},
                "202:20": {"owner": "cleo", "name": "cleo", "program": "python3", "started": now - 960,
                           "told": now - 360, "lead": now - 60, "blocked": False},
                "303:30": {"owner": "dora", "name": "dora", "program": "make", "started": now - 800,
                           "told": now - 200, "lead": None, "blocked": False},
            })
        data = dash.snapshot()
        text, _ = self.render(data, now, width=80, height=24)
        self.assertIn("NEEDS THE LEAD  3", text)
        self.assertIn("job #7", text)
        self.assertIn("proc #101 ada ssh 12m blocked", text)
        self.assertIn("proc #202 cleo python3 16m outside AEM", text)
        self.assertNotIn("proc #303", text)

        # Narrow display keeps owner, safe program name, age, and blocked visible.
        narrow, _ = self.render(data, now, width=40, height=24)
        self.assertIn("proc #101 ada ssh 12m blocked", narrow)
        self.assertIn("job #7", narrow)

        # Resolved (closed=True) and disappeared entries leave Needs the Lead.
        with eng.data() as db:
            state_value(db, "job_watch", {})
            state_value(db, "job_process", {
                "101:10": {"owner": "ada", "name": "ada", "program": "ssh", "started": now - 720,
                           "told": now - 400, "lead": now - 100, "blocked": True, "closed": True},
            })
        data = dash.snapshot()
        text, _ = self.render(data, now, width=80, height=24)
        self.assertIn("Nothing needs the lead", text)
        with eng.data() as db:
            state_value(db, "job_process", {})
        data = dash.snapshot()
        text, _ = self.render(data, now, width=80, height=24)
        self.assertIn("Nothing needs the lead", text)

        # Empty Jobs is hidden in layout C unless directly focused, preserving 80x24 task paging.
        for i in range(50):
            self.add(f"Sample row {i + 1:02}")
        paged = dash.snapshot()
        text, pnav = self.render(paged, now, b"b", width=80, height=24)
        self.assertNotIn("Jobs", text)
        text, pnav = self.render(paged, now, b"\x1b[6~", width=80, height=24, nav=pnav)
        self.assertIn("10/50", text)
        # Directly focusing empty Jobs works even in tiny windows.
        tiny, _ = self.render(paged, now, b"j", width=20, height=2)
        self.assertIn("Jobs", tiny)

    def test_pure_render_size_and_emoji_rules(self):
        source = Path(jobs_view.__file__).read_text(encoding="utf-8")
        self.assertLessEqual(len(source.splitlines()), 350)
        tree = ast.parse(source)
        forbidden = {"eng", "loop", "dash", "lead_wake", "shuffle", "window", "type_line", "os", "sqlite3", "subprocess"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 50, node.name)
            if isinstance(node, ast.Import):
                self.assertTrue(forbidden.isdisjoint(n.name.split(".")[0] for n in node.names))
            if isinstance(node, ast.ImportFrom) and not node.level:
                self.assertNotIn(node.module.split(".")[0], forbidden)
        signs = {c for c in source if unicodedata.category(c) == "So"}
        self.assertEqual([c for c in signs if unicodedata.east_asian_width(c) != "W"], [])
        self.assertNotIn("\ufe0f", source)
