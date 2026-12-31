"""946: /compact while waiting in a task, and clean context between unrelated tasks."""
import glob, json, os, shutil, sqlite3, subprocess, sys, time, unittest
from types import SimpleNamespace
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop
from test_window import Windows
import loop, window

ENG = os.path.join(ROOT, "eng", "eng.py")
MIN = 60


class FakeLive(Loop):
    """Loop tests in live mode with a fake typer (no tmux, no live state)."""

    def setUp(self):
        super().setUp()
        self.typed = []
        self.fake_server = [4242, 1000]
        for target, new in (
            ("window.server", lambda cfg: self.fake_server),
            ("window.seats", lambda cfg: lambda pid, *, same_terminal=False: (None, 0)),
            ("agents.terminal_windows.subprocess", SimpleNamespace(run=self._process_listing)),
            ("window.type_line", self._type_line),
        ):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)
            loop.value(db, "mode", "live")

    def _process_listing(self, args, **kwargs):
        if args[:2] == ["ps", "-ww"] and args[-1] == "pid=,command=":
            # A marked process outside the fake team's panes exercises the seat callback.
            marker = " ENG_MEMBER=fixture" if "-E" in args else ""
            return subprocess.CompletedProcess(args, 0, f"991 fixture{marker}\n")
        return subprocess.run(args, **kwargs)

    def _type_line(self, cfg, pane, text, before_enter=None):
        if before_enter:
            before_enter()
        self.typed.append((pane, text))
        return None

    def set(self, who, state="idle", ago=0, **more):
        more.setdefault("session", f"sess-{who}")
        super().set(who, state, ago, **more)

    def typed_to(self, who="ada"):
        pane = eng.team()["members"][who]["pane"]
        return [text for p, text in self.typed if p == pane]

    def lead_notices(self):
        with eng.data() as db:
            return [dict(r) for r in db.execute("SELECT * FROM notice WHERE types IS NULL ORDER BY id")]


class Part1Compact(FakeLive):
    def test_compact_is_in_allowed_and_exact_line(self):
        self.assertIn(loop.COMPACT, loop.ALLOWED)
        self.assertEqual(loop.line(loop.COMPACT, "ada"), "/compact")

    def test_shell_207k_9min_types_one_compact_and_next_round_none(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        self.set("ada", "shell", 600, used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        self.assertEqual(self.lead_notices(), [])
        # Next round (even if used/cache_ends still show old values): no second /compact, no lead notice.
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        self.round(360)
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        self.assertEqual(self.lead_notices(), [])

    def test_11_min_80k_busy_dialog_and_expired_cache_type_nothing(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        cases = [
            ("11 min left", dict(state="shell", used=207_000, cache_ends=self.now + 11 * MIN)),
            ("80k context", dict(state="shell", used=80_000, cache_ends=self.now + 9 * MIN)),
            ("busy", dict(state="busy", used=207_000, cache_ends=self.now + 9 * MIN, wrote=self.now)),
            ("dialog", dict(state="waiting", used=207_000, cache_ends=self.now + 9 * MIN)),
            ("cache already over", dict(state="shell", used=207_000, cache_ends=self.now - 1)),
            ("cache ends at 0", dict(state="shell", used=207_000, cache_ends=self.now)),
        ]
        for label, kw in cases:
            with self.subTest(label):
                before = len(self.typed_to("ada"))
                self.set("ada", ago=60, **kw)
                self.round()
                self.assertEqual(len(self.typed_to("ada")), before, label)

    def test_waits_question_gets_compact_but_hold_gets_stop_first(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "keep old format?")
        end = self.now + 12 * MIN
        self.set("ada", used=207_000, cache_ends=end, user_prompt=True)
        c = self.add(only=["cleo"])
        self.gets("cleo", c)
        eng.report("cleo", c, "QUESTION", "keep old layout?")
        self.set("cleo", used=207_000, cache_ends=end, user_prompt=True)
        self.round(9 * MIN - loop.REMIND)
        eng.answer("lead", c, "Use the new layout")
        self.round(loop.REMIND - 1)
        self.assertEqual(self.typed_to("ada"), [])
        self.assertNotIn("/compact", self.typed_to("cleo"))

        b = self.add(only=["ben"])
        self.gets("ben", b)
        self.edit(b, hold="wait for owner")
        self.set("ben", "idle", 9 * MIN - 1, used=150_000, cache_ends=end, user_prompt=True)
        self.round(1)
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        self.assertEqual(self.typed_to("ben"), [loop.line(loop.STOP, "ben")])
        self.assertEqual(self.typed_to("cleo"), [loop.line(loop.NEXT, "cleo")])
        self.assertEqual(self.task(a)["state"], "WAITS")
        self.assertEqual((self.task(b)["state"], self.task(b)["hold"]), ("WAITS", "wait for owner"))
        self.round(15)
        self.assertEqual(self.typed_to("ada"), ["/compact"])

    def test_until_ended_same_round_types_wakeup_and_no_compact(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        log = os.path.join(self.dir, "run.log")
        by = time.strftime("%H:%M", time.localtime(self.now + 30 * MIN))
        eng.until("ada", a, log, ["DONE"], by)
        with open(log, "w", encoding="utf-8") as f:
            f.write("ALL DONE\n")
        self.set("ada", "shell", 600, used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])
        self.assertNotIn("/compact", self.typed_to("ada"))
        self.assertEqual(self.lead_notices(), [])

    def test_until_ends_after_compaction_still_types_wakeup(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        log = os.path.join(self.dir, "run.log")
        by = time.strftime("%H:%M", time.localtime(self.now + 30 * MIN))
        eng.until("ada", a, log, ["DONE"], by)
        self.set("ada", "shell", 600, used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        # Compaction finishes: session keeps same sessionId, used drops, cache_ends cleared.
        self.set("ada", "shell", 10, used=20_000)
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/compact"])
        # Log matches later: wake-up line still typed, task and until still intact.
        with open(log, "w", encoding="utf-8") as f:
            f.write("step finished: DONE\n")
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/compact", loop.line("next", "ada")])
        out = eng.next_task("ada")
        self.assertIn("WAIT ENDED:", out)
        self.assertIn("DONE", out)
        self.assertEqual(self.lead_notices(), [])

    def test_idle_without_task_gets_save_not_compact(self):
        self.set("ada", "idle", 60, used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

    def test_member_with_state_command_never_gets_compact(self):
        cfg = eng.team()
        cfg["members"]["ada"]["state"] = [sys.executable, "-c", "print('idle 207000 90.0')"]
        eng.config("lead", json.dumps(cfg))
        a = self.add(only=["ada"])
        self.gets("ada", a)
        self.set("ada", "shell", 600, used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        self.assertEqual(self.lead_notices(), [])


class CompactTranscript(Case):
    """Real Claude Code JSONL shape after /compact: compact_boundary, summary, command, stdout."""

    def write_jsonl(self, rows):
        p = os.path.join(self.dir, "tr.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        return p

    def test_compact_boundary_updates_used_clears_cache_ends_and_ignores_compact_as_asked(self):
        tr = self.write_jsonl([
            {"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "message": {"content": "Run: eng next"}},
            {"type": "assistant", "timestamp": "2026-01-01T00:01:00.000Z",
             "message": {"content": [], "usage": {"input_tokens": 207_000}}},
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-01-01T00:52:00.000Z",
             "compactMetadata": {"trigger": "manual", "preTokens": 207_000, "postTokens": 18_200}},
            {"type": "user", "isCompactSummary": True, "timestamp": "2026-01-01T00:52:00.000Z",
             "message": {"content": "This session is being continued from a previous conversation."}},
            {"type": "user", "isMeta": True, "timestamp": "2026-01-01T00:51:30.000Z",
             "message": {"content": "<local-command-caveat>The command below was run directly</local-command-caveat>"}},
            {"type": "user", "timestamp": "2026-01-01T00:51:30.000Z",
             "message": {"content": "<command-name>/compact</command-name>\n<command-message>compact</command-message>"}},
            {"type": "user", "timestamp": "2026-01-01T00:52:01.000Z",
             "message": {"content": "<local-command-stdout>Compacted (ctrl+o to see full summary)</local-command-stdout>"}},
        ])
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 18_200)
        self.assertNotIn("cache_ends", got)
        self.assertEqual(got["asked"], 1767225600)

    def test_compact_boundary_without_post_tokens_resets_used_to_zero(self):
        tr = self.write_jsonl([
            {"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "message": {"content": "work"}},
            {"type": "assistant", "timestamp": "2026-01-01T00:01:00.000Z",
             "message": {"content": [], "usage": {"input_tokens": 207_000}}},
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-01-01T00:52:00.000Z",
             "compactMetadata": {"trigger": "manual", "preTokens": 207_000}},
            {"type": "user", "timestamp": "2026-01-01T00:52:00.000Z", "message": {"content": "/compact"}},
        ])
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 0)
        self.assertNotIn("cache_ends", got)
        self.assertEqual(got["asked"], 1767225600)

    def test_assistant_turn_after_compact_reports_new_usage_and_cache_ends(self):
        tr = self.write_jsonl([
            {"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "message": {"content": "work"}},
            {"type": "assistant", "timestamp": "2026-01-01T00:01:00.000Z",
             "message": {"content": [], "usage": {"input_tokens": 207_000}}},
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-01-01T00:52:00.000Z",
             "compactMetadata": {"trigger": "manual", "preTokens": 207_000, "postTokens": 18_000}},
            {"type": "user", "timestamp": "2026-01-01T01:00:00.000Z", "message": {"content": "Run: eng next"}},
            {"type": "assistant", "timestamp": "2026-01-01T01:01:00.000Z",
             "message": {"content": [], "usage": {"input_tokens": 35_000}}},
        ])
        got = loop.last_step(tr)
        self.assertEqual(got["used"], 35_000)
        self.assertEqual(got["cache_ends"], 1767225600 + 3660 + 3600)
        self.assertEqual(got["asked"], 1767225600 + 3600)


class Part2CleanContext(FakeLive):
    def set_context(self, who, limit):
        cfg = eng.team()
        cfg["members"][who]["context"] = limit
        eng.config("lead", json.dumps(cfg))

    def set_used(self, who, used):
        with eng.data() as db:
            loop.value(db, "states", {who: dict(state="busy", since=self.now, used=used)})

    def typed_clear_warnings(self, observed, **evidence):
        first = self.now

        def saved():
            with eng.data() as db:
                loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file, "session": "sess-ada"}})

        self.set("ada", "idle", used=430_000, asked=first - 1)
        saved()
        self.round()
        self.assertEqual(self.typed_to(), ["/clear"])
        self.now += 60
        self.set("ada", "idle", 60, used=observed, asked=first - 1, **evidence)
        self.round()
        self.set("ada", "idle", 60, used=430_000, asked=first - 1)
        saved()
        self.round(loop.TELL)
        self.assertEqual(self.typed_to(), ["/clear"])
        return [n for n in self.lead_notices() if "nothing came of it" in n["text"]]

    def test_typed_clear_does_not_warn_after_verified_replacement(self):
        self.assertEqual(self.typed_clear_warnings(430_000, session="new", user_prompt=False), [])

    def test_typed_clear_warns_after_drop_in_same_session(self):
        self.assertEqual(len(self.typed_clear_warnings(0, user_prompt=False)), 1)

    def test_typed_clear_warns_with_unknown_replacement_history(self):
        self.assertEqual(len(self.typed_clear_warnings(0, session="new")), 1)

    def test_typed_clear_warns_when_context_does_not_drop(self):
        self.assertEqual(len(self.typed_clear_warnings(430_000)), 1)

    def test_150k_unrelated_ready_task_does_save_clear_next_in_order(self):
        self.set_context("ada", 300_000)
        a = self.add("first", only=["ada"])
        b = self.add("unrelated", only=["ada"])
        self.gets("ada", a)
        self.set_used("ada", 150_000)

        # Reporting DONE does not hand out unrelated task b at 150k.
        out = self.done("ada", a)
        self.assertNotIn("YOUR TASK", out)
        self.assertIn("clears it first", out)
        self.assertEqual(self.task(b)["state"], "READY")

        # 1) Idle >= REMIND -> save
        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

        # 2) Member saves handoff -> /clear
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=self.now + 10, file=self.file, session="sess-ada")})
        self.now += 20
        self.set("ada", "idle", 5, used=155_000, asked=self.now - 15)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada"), "/clear"])

        # 3) New session after /clear with 0 context -> next
        self.now += 150
        self.set("ada", "idle", 130, used=0, session="sess-ada-2")
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada"), "/clear", loop.line("next", "ada")])
        self.assertIn(f"Task {b} ", eng.next_task("ada"))
        self.assertEqual([n for n in self.lead_notices() if not n["text"].startswith("DONE:")], [])

    def test_60k_gives_next_at_once(self):
        self.set_context("ada", 300_000)
        a = self.add("first", only=["ada"])
        b = self.add("second", only=["ada"])
        self.gets("ada", a)
        self.set_used("ada", 60_000)
        out = self.done("ada", a)
        self.assertIn(f"YOUR TASK\nTask {b} ", out)
        self.assertEqual(self.task(b)["state"], "RUNNING")

        # Also when idle at 60k with a READY task -> next at once, no save.
        c = self.add("third", only=["ben"])
        self.set("ben", "idle", 130, used=60_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [loop.line("next", "ben")])
        self.assertEqual(self.task(c)["state"], "READY")

    def test_continues_last_task_no_clear(self):
        self.set_context("ada", 300_000)
        a = self.add("part 1", only=["ada"])
        b = self.add("part 2", only=["ada"], continues=a)
        self.gets("ada", a)
        self.set_used("ada", 150_000)
        out = self.done("ada", a)
        self.assertIn(f"YOUR TASK\nTask {b} ", out)
        self.assertEqual(self.task(b)["state"], "RUNNING")

        # Also when idle after finishing b and c continues b -> next directly, no save.
        self.done("ada", b)
        c = self.add("part 3", only=["ada"], continues=b)
        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])
        self.assertEqual(self.task(c)["state"], "READY")

    def test_continues_another_members_task_clears(self):
        self.set_context("ada", 300_000)
        a = self.add("bens work", only=["ben"])
        self.gets("ben", a)
        self.done("ben", a)
        x = self.add("adas earlier", only=["ada"])
        self.gets("ada", x)
        b = self.add("for ada", only=["ada"], continues=a)
        self.set_used("ada", 150_000)

        out = self.done("ada", x)
        self.assertNotIn("YOUR TASK", out)
        self.assertIn("clears it first", out)
        self.assertEqual(self.task(b)["state"], "READY")

        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

    def test_continues_older_task_of_same_member_clears(self):
        self.set_context("ada", 300_000)
        a = self.add("older", only=["ada"])
        self.gets("ada", a)
        self.done("ada", a)
        b = self.add("middle", only=["ada"])
        self.gets("ada", b)
        self.set_used("ada", 150_000)
        c = self.add("continues older", only=["ada"], continues=a)

        out = self.done("ada", b)
        self.assertNotIn("YOUR TASK", out)
        self.assertIn("clears it first", out)
        self.assertEqual(self.task(c)["state"], "READY")

        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

    def test_red_look_back_to_builder_no_clear(self):
        self.set_context("ada", 300_000)
        a = self.add("build", needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a)
        self.done("ada", a)
        look = a + 1
        self.gets("ben", look)
        self.done("ben", look, "RED", "fix edge case")
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("READY", "ada"))

        # Idle at 150k -> gets task a back via next without clear.
        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])

        # Also when finishing another task at 150k while RED task a is waiting -> gets a immediately.
        b = self.add("other", only=["ada"])
        eng.next_task("ada", b)
        self.set_used("ada", 150_000)
        out = self.done("ada", b)
        self.assertIn(f"YOUR TASK\nTask {a} ", out)
        self.assertEqual(self.task(a)["state"], "RUNNING")

    def test_answered_task_back_to_builder_no_clear(self):
        self.set_context("ada", 300_000)
        a = self.add("question task", only=["ada"])
        self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "which way?")
        b = self.add("side work", only=["ada"])
        self.gets("ada", b)
        eng.answer("lead", a, "go left")
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("READY", "ada"))
        self.set_used("ada", 150_000)
        out = self.done("ada", b)
        self.assertIn(f"YOUR TASK\nTask {a} ", out)
        self.assertEqual(self.task(a)["state"], "RUNNING")

    def test_continues_keeps_the_session_even_over_the_handoff_limit(self):
        self.set_context("ada", 130_000)
        a = self.add("part 1", only=["ada"])
        b = self.add("part 2", only=["ada"], continues=a)
        self.gets("ada", a)
        self.set_used("ada", 150_000)

        out = self.done("ada", a)
        self.assertIn(f"YOUR TASK\nTask {b} ", out)
        self.assertEqual(self.task(b)["state"], "RUNNING")

    def test_nothing_ready_types_nothing_before_cache_end(self):
        self.set_context("ada", 130_000)
        a = self.add("only task", only=["ada"])
        self.gets("ada", a)
        self.set_used("ada", 150_000)
        out = self.done("ada", a)
        self.assertIn("NO TASK FITS", out)
        self.assertNotIn("clears it first", out)

        # Idle at 150k for 5 min (< 10 min) with 20 min of cache left and nothing READY: nothing typed yet.
        self.set("ada", "idle", 5 * MIN, used=150_000, cache_ends=self.now + 20 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])

        # Ten idle minutes alone do not start a save.
        self.round(5 * MIN)
        self.assertEqual(self.typed_to("ada"), [])
        self.round(5 * MIN)
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

    def test_send_or_state_member_not_cleared_at_worth(self):
        cfg = eng.team()
        cfg["members"]["ada"]["state"] = [sys.executable, "-c", "print('idle 150000 90.0')"]
        cfg["members"]["ada"]["send"] = ["/bin/echo"]
        cfg["members"]["ada"]["context"] = 300_000
        eng.config("lead", json.dumps(cfg))
        a = self.add("first", only=["ada"])
        b = self.add("second", only=["ada"])
        self.gets("ada", a)
        self.set_used("ada", 150_000)
        out = self.done("ada", a)
        self.assertIn(f"YOUR TASK\nTask {b} ", out)


class ContinuesCLIAndMigration(Case):
    def test_continues_cli_show_help_and_validation(self):
        r = subprocess.run([sys.executable, ENG, "--help"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--continues", r.stdout)

        r1 = subprocess.run([sys.executable, ENG, "add", "step 1", "--kind", "code", "--from", "lead"],
                            capture_output=True, text=True, timeout=20)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = subprocess.run([sys.executable, ENG, "add", "step 2", "--kind", "code", "--continues", "1", "--from", "lead"],
                            capture_output=True, text=True, timeout=20)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("Continues: 1", r2.stdout)
        self.assertIn("Continues: 1", eng.show(2))

        r3 = subprocess.run([sys.executable, ENG, "edit", "2", "--continues", "1", "--from", "lead"],
                            capture_output=True, text=True, timeout=20)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("Continues: 1", r3.stdout)

        self.no("no task 99", self.add, continues=99)
        self.no("cannot continue itself", self.edit, 2, continues=2)

    def test_v5_database_copy_upgrades_to_current_and_preserves_data(self):
        a = self.add("old task", only=["ada"], look_level="high")
        self.gets("ada", a)
        self.done("ada", a)

        # Build an actual v5 DB copy (without continues column, user_version=5).
        v5_dir = os.path.join(self.dir, "v5copy")
        shutil.copytree(self.team, v5_dir)
        db_path = os.path.join(v5_dir, "eng.db")
        conn = sqlite3.connect(db_path)
        from store.rollback import restore_v6
        conn.execute("BEGIN EXCLUSIVE")
        restore_v6(conn)
        conn.execute("ALTER TABLE task DROP COLUMN continues")
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
        conn.close()

        os.environ["ENG_DIR"] = v5_dir
        self.assertIn("old task", eng.show(a))
        b = self.add("follow-up", only=["ada"], continues=a)
        self.assertIn(f"Continues: {a}", eng.show(b))
        conn = sqlite3.connect(db_path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], eng.VERSION)
        self.assertEqual(conn.execute("SELECT continues FROM task WHERE id = ?", (b,)).fetchone()[0], a)


class EndToEndTmux(Windows):
    """Real fake_member.py in tmux: verifies /compact transcript update + until wake-up, and save -> /clear -> next."""

    def set_session(self, who="ada", **fields):
        files = glob.glob(os.path.join(self.dir, ".claude", "sessions", "*.json"))
        self.assertTrue(files)
        for p in files:
            with open(p, encoding="utf-8") as f:
                s = json.load(f)
            s.update(fields)
            with open(p + ".new", "w", encoding="utf-8") as f:
                json.dump(s, f)
            os.replace(p + ".new", p)

    def test_live_tmux_compact_updates_status_and_until_wakeup_works(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        log = os.path.join(self.dir, "run.log")
        self.live()
        # Generate a 200k assistant turn in the fake Claude Code session.
        self.tmux("send-keys", "-t", self.pane(), "start run", "Enter")
        self.assertEqual(self.got(), ["start run"])
        eng.until("ada", a, log, ["FINISHED"], time.strftime("%H:%M", time.localtime(time.time() + 120 * MIN)))
        self.set_session(status="shell")
        # Advance 52 minutes so cache ends in 8 minutes.
        self.later += 52 * MIN
        self.round()
        self.until(lambda: len(self.got_raw()) == 2)
        self.assertEqual(self.got_raw(), ["start run", "/compact"])
        # Wait for fake_member to return to shell after /compact.
        self.until(lambda: loop.look(eng.team()["members"]["ada"], window.seats(eng.team()))["state"] == "shell")
        # Next round: status shows post-compaction 20k, NOT 200k, and no second /compact.
        self.round(60)
        self.assertEqual(eng.status()["states"]["ada"]["used"], 20_000)
        self.assertEqual(self.got_raw(), ["start run", "/compact"])
        # Log matches: wake-up line typed into shell pane.
        with open(log, "w", encoding="utf-8") as f:
            f.write("ALL FINISHED\n")
        self.round(60)
        self.until(lambda: len(self.got_raw()) == 3)
        self.assertEqual(self.got_raw()[2], self.line("next"))

    def got_raw(self, who="ada"):
        p = os.path.join(self.dir, who + ".got")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().splitlines()

    def test_live_tmux_part2_save_clear_next_at_150k(self):
        self.settings(lambda c: c["members"]["ada"].update(context=300_000))
        a = self.add("old", only=["ada"])
        b = self.add("new", only=["ada"])
        self.gets("ada", a)
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.assertEqual(self.got(), ["work"])  # fake_member records 200k (< 300k limit, >= 100k WORTH)
        self.round()  # populate loop states with used=200k
        out = self.done("ada", a)
        self.assertIn("clears it first", out)
        self.assertEqual(self.task(b)["state"], "READY")

        # 1) save
        self.round(130)
        self.assertEqual(self.got()[1:], [self.line("save")])
        # 2) member saves -> /clear
        self.later = 0
        loop.save("ada", self.file)
        self.round()
        self.assertEqual(self.got()[2:], ["/clear"])
        # 3) fresh session -> next
        self.round(130)
        self.assertEqual(self.got()[3:], [self.line("next")])
        self.assertIn(f"Task {b} ", eng.next_task("ada"))


if __name__ == "__main__":
    unittest.main()
