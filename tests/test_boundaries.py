"""Identity and delivery checks using temporary teams and simulated panes."""
import ast
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import lead_wake
import loop
import window
from domain.values import FixedLine
from store.state import read, value


class Boundaries(Case):
    def test_wake_modules_are_small_and_step_has_explicit_dependencies(self):
        entry = Path(lead_wake.__file__)
        for path in [entry, *sorted((entry.parent / "engine").glob("lead*.py"))]:
            with self.subTest(path=path.name):
                source = path.read_text()
                self.assertLessEqual(len(source.splitlines()), 350)
                for func in ast.walk(ast.parse(source)):
                    if isinstance(func, ast.FunctionDef):
                        start = func.body[0].end_lineno + 1 if ast.get_docstring(func) else func.lineno
                        self.assertLessEqual(func.end_lineno - start + 1, 50, func.name)
                        if path == entry and func.name == "step":
                            self.assertFalse(any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(func)))

    def pending_lead_wake(self):
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%9"}
        pin = ["1", "2"]
        with patch("window.server", return_value=pin):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            value(db, "mode", "live")
            loop.keep(db, [loop.notice("NOW", "pending", None, None, "pending", "lead")], 990)
        return cfg, pin

    def test_lead_wake_checks_live_mode_and_pending_notices_again_at_delivery(self):
        for change in ("mode", "read", "retry", "waiter"):
            with self.subTest(change=change):
                self.team = self.new_team(change)
                cfg, pin = self.pending_lead_wake()
                changed = False

                def prepare_path():
                    nonlocal changed
                    if changed:
                        return self.team
                    changed = True
                    with eng.data() as db:
                        if change == "mode":
                            value(db, "mode", "dry")
                        elif change == "read":
                            db.execute("UPDATE notice SET told = 1000 WHERE key = 'pending'")
                        elif change == "retry":
                            value(db, "lead_wake", {"tries": 1, "last_at": 1000})
                        else:
                            value(db, "waiter", "new-waiter")
                            value(db, "waiter_live", {"id": "new-waiter", "pid": os.getpid(), "at": 1000})
                    return self.team

                with patch("lead_wake.folder", side_effect=prepare_path), \
                     patch("window.server", return_value=pin), patch("window.seats"), \
                     patch("loop.claude", return_value={"state": "idle", "session": "lead-session"}), \
                     patch("window.type_line", return_value=None) as send:
                    self.assertFalse(lead_wake.LeadWake().step(cfg, None, 1000))
                send.assert_not_called()

    def test_lead_wake_commits_attempt_before_enter_without_reading_the_notice(self):
        cfg, pin = self.pending_lead_wake()

        def guarded_type(cfg, pane, line, before_enter):
            self.assertEqual(pane, "%9")
            self.assertIsInstance(line, FixedLine)
            self.assertEqual(line, f"Run: {eng.command('notices', 'lead')}")
            with closing(sqlite3.connect(Path(self.team, "eng.db"))) as reader:
                self.assertIsNone(read(reader, "lead_wake"))
                before_enter()
                self.assertEqual(read(reader, "lead_wake")["tries"], 1)
                self.assertIsNone(reader.execute("SELECT told FROM notice WHERE key = 'pending'").fetchone()[0])
            return None

        with patch("window.server", return_value=pin), patch("window.seats"), \
             patch("loop.claude", return_value={"state": "idle", "session": "lead-session"}), \
             patch("window.type_line", side_effect=guarded_type) as send:
            self.assertTrue(lead_wake.LeadWake().step(cfg, None, 1000))
        send.assert_called_once()

    def test_lead_wake_rejects_a_replaced_or_member_session_at_delivery(self):
        cfg, pin = self.pending_lead_wake()
        first = {"state": "idle", "session": "first", "name": "lead"}
        for again in ({**first, "session": "second"}, {**first, "name": "ada"}):
            with self.subTest(again=again), patch("window.server", return_value=pin), patch("window.seats"), \
                 patch("loop.claude", side_effect=[first, again]), patch("window.type_line", return_value=None) as send:
                self.assertFalse(lead_wake.LeadWake().step(cfg, None, 1000))
                send.assert_not_called()

    def test_lead_identity_and_target_are_unambiguous(self):
        original = eng.team()
        member = next(iter(original["members"]))
        for change in (dict(lead=[member]), dict(lead_panes={"lead": "0"}),
                       dict(lead=["lead", "other"], lead_panes={"lead": "%9", "other": "%9"}),
                       dict(lead=["bad id"], lead_panes={"bad id": "%9"})):
            cfg = eng.team()
            cfg["meta"].update(change)
            with self.subTest(change=change):
                self.no("nothing was changed", eng.config, "lead", json.dumps(cfg))
                self.assertEqual(eng.team(), original)

    def test_raw_text_never_reaches_an_empty_pane(self):
        cfg = eng.team()
        with patch("window.input_line", side_effect=["", "anything"]), patch("window.tmux") as tmux:
            with self.assertRaises(TypeError):
                window.type_line(cfg, "%9", "anything")
            tmux.assert_not_called()

    def test_lead_only_pane_pins_server(self):
        cfg = eng.team()
        for member in cfg["members"].values():
            member.pop("pane", None)
        cfg["meta"]["lead_panes"] = {"lead": "%9"}
        with patch("window.server", return_value=["1", "2"]):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            self.assertEqual(loop.value(db, "tmux"), ["1", "2"])

    def test_wake_rechecks_pin_config_and_session_before_typing(self):
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%9"}
        pin = ["1", "2"]
        with patch("window.server", return_value=pin):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.keep(db, [loop.notice("NOW", "pending", None, None, "pending", "lead")], 100)
        for fault in ("unreachable", "restart", "reassigned", "missing session", "unconfirmed"):
            with self.subTest(fault=fault):
                probed = eng.team()
                if fault == "reassigned":
                    probed["meta"]["lead_panes"]["lead"] = "%8"
                if fault == "unconfirmed":
                    with eng.data() as db:
                        loop.value(db, "tmux", [])
                session = dict(state="busy", session=None if fault == "missing session" else "active")
                servers = [None, None] if fault == "unreachable" else [pin, ["3", "4"] if fault == "restart" else pin]
                with patch("window.server", side_effect=servers), patch("loop.claude", return_value=session), \
                     patch("window.seats"), patch("lead_wake._cache_step", return_value=False), \
                     patch("lead_wake._external_notice_step", return_value=False), \
                     patch("window.type_line", return_value=None) as send:
                    lead_wake.LeadWake().step(probed, None, 1000)
                    send.assert_not_called()
                with eng.data() as db:
                    self.assertEqual(lead_wake.LeadWake.status(db, 1000)["tries"], 0)
