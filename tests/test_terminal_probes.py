"""Validate all three assistants' observations on a synthetic non-tmux backend."""
from functools import partial
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_agy import screen as agy_screen

import window
from agents import (
    adapters,
    agy_model,
    claude_probe,
    member_probe,
    terminal,
    terminal_read,
)
from agents.agy_hint import AUTO_PROMPT
from agents.tmux import Tmux
from domain.errors import ValidationError


class Startup(unittest.TestCase):
    def test_eng_imports_first_in_a_fresh_process(self):
        checkout = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": str(checkout / "eng")}
        imported = subprocess.run([sys.executable, "-B", "-c", "import eng"], cwd=checkout,
                                  env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(imported.returncode, 0, imported.stderr)


class SyntheticBackend:
    """Minimal non-tmux terminal backend matching the Terminal API."""

    def __init__(self, rows, plain_by_pane, styled_by_pane=None, pin=("10", "20")):
        self._rows = rows
        self._plain = plain_by_pane
        self._styled = styled_by_pane or {}
        self._pin = list(pin)
        self.calls = []

    def server(self):
        self.calls.append(("server",))
        return list(self._pin)

    def panes(self):
        self.calls.append(("panes",))
        return [dict(row) for row in self._rows]

    def capture(self, pane, styled=False):
        self.calls.append(("capture", pane, styled))
        return self._styled.get(pane) if styled else self._plain.get(pane)

    def focus(self, pane):
        return True

    def send(self, pane, key, fields):
        return True


def codex_screen(prompt="› Ask Codex to do anything", footer="? for shortcuts   gpt-5.4 high · 95% context left", before=(), width=100):
    rule = "─" * width
    rows = [*before, rule, prompt, rule, f"  {footer}"]
    y = len(before) + 1
    return "\n".join(rows), y


def _row(**overrides):
    base = {
        "pid": "10",
        "start_time": "20",
        "session_id": "$10",
        "session_name": "example",
        "window_id": "@1",
        "window_index": "1",
        "window_name": "lead",
        "window_active": "1",
        "pane_id": "%1",
        "pane_pid": "100",
        "pane_tty": "/dev/ttys001",
        "pane_dead": "0",
        "pane_active": "1",
        "pane_current_command": "agy",
        "pane_in_mode": "",
        "pane_width": "100",
        "pane_height": "30",
        "cursor_x": "",
        "cursor_y": "",
        "history_size": "",
    }
    base.update(overrides)
    return base


class NonTmuxBackendProbes(unittest.TestCase):
    def setUp(self):
        self.cfg = {"meta": {"terminal": {"adapter": "zellij", "session": "example"}}}

    def _forbid_tmux(self):
        return patch("window.tmux", side_effect=AssertionError("must not fall back to window.tmux"))

    def test_agy_on_synthetic_non_tmux_backend_without_fallback(self):
        text, y = agy_screen(footer="? for shortcuts    Gemini Neon · high", before=("New chat",))
        backend = SyntheticBackend([_row(cursor_y=str(y), cursor_x="2", history_size="")], {"%1": text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            seen = member_probe.agy_state(window.tmux, self.cfg, "%1")
            wrapped = member_probe.agy_state(partial(window.tmux), self.cfg, "%1")
        self.assertEqual(seen["state"], "idle")
        self.assertEqual(seen["model"], "Gemini Neon")
        self.assertEqual(seen["effort"], "high")
        self.assertNotIn("user_prompt", seen)  # Unavailable history_size must not be invented as 0.
        self.assertEqual(wrapped, seen)

    def test_agy_without_cursor_verifies_exact_native_unique_auto_prompt(self):
        text, y = agy_screen(prompt=AUTO_PROMPT, footer="? for shortcuts    Gemini Neon · high")
        rows = text.split("\n")
        styled_rows = list(rows)
        styled_rows[y] = f"\x1b[1m>\x1b[0m \x1b[2m{AUTO_PROMPT[2:]}\x1b[0m"
        styled = "\n".join(styled_rows)

        backend = SyntheticBackend([_row(cursor_y="", cursor_x="")], {"%1": text}, {"%1": styled})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            seen = member_probe.agy_state(window.tmux, self.cfg, "%1")
        self.assertEqual(seen["state"], "idle")
        self.assertEqual(seen["model"], "Gemini Neon")

        # Without dim/grey hint styling, cursorless observation must refuse rather than invent cursor.
        plain_styled = SyntheticBackend([_row(cursor_y="", cursor_x="")], {"%1": text}, {"%1": text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=plain_styled):
            unverified = member_probe.agy_state(window.tmux, self.cfg, "%1")
        self.assertEqual(unverified["state"], "unreadable")

        # A user draft without cursor cannot be guessed.
        draft_text, _ = agy_screen(prompt="> hello", footer="? for shortcuts    Gemini Neon · high")
        draft_backend = SyntheticBackend([_row(cursor_y="", cursor_x="")], {"%1": draft_text}, {"%1": draft_text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=draft_backend):
            self.assertEqual(member_probe.agy_state(window.tmux, self.cfg, "%1")["state"], "unreadable")

    def test_codex_on_synthetic_non_tmux_backend_without_fallback(self):
        text, y = codex_screen(
            prompt="› Ask Codex to do anything",
            before=(">_ OpenAI Codex", "local  ⌃x b cycle"),
        )
        backend = SyntheticBackend(
            [_row(pane_current_command="codex", cursor_y=str(y), cursor_x="2", history_size="")],
            {"%1": text},
        )
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            seen = member_probe.codex_state(window.tmux, self.cfg, "%1")
        self.assertEqual(seen["state"], "idle")
        self.assertEqual(seen["model"], "gpt-5.4")
        self.assertEqual(seen["effort"], "high")
        self.assertEqual(seen["context_left"], 95)
        self.assertNotIn("user_prompt", seen)  # Unavailable history_size must not be invented as 0.

    def test_codex_without_cursor_verifies_exact_native_unique_placeholder(self):
        text, y = codex_screen(prompt="› Ask Codex to do anything")
        rows = text.split("\n")
        styled_rows = list(rows)
        styled_rows[y] = "› \x1b[2mAsk Codex to do anything\x1b[0m"
        styled = "\n".join(styled_rows)

        backend = SyntheticBackend(
            [_row(pane_current_command="codex", cursor_y="", cursor_x="")],
            {"%1": text},
            {"%1": styled},
        )
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            seen = member_probe.codex_state(window.tmux, self.cfg, "%1")
        self.assertEqual(seen["state"], "idle")
        self.assertEqual(seen["model"], "gpt-5.4")

        # Unstyled placeholder without cursor must not invent cursor.
        plain_backend = SyntheticBackend(
            [_row(pane_current_command="codex", cursor_y="", cursor_x="")],
            {"%1": text},
            {"%1": text},
        )
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=plain_backend):
            self.assertEqual(member_probe.codex_state(window.tmux, self.cfg, "%1")["state"], "unreadable")

    def test_unavailable_pane_dead_or_copy_mode_is_never_invented(self):
        text, y = codex_screen(prompt="› Ask Codex to do anything", footer="gpt-5.4 high · 95% context left")
        unknown_dead = SyntheticBackend([_row(pane_dead="", cursor_y=str(y), cursor_x="2")], {"%1": text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=unknown_dead):
            self.assertEqual(member_probe.codex_state(window.tmux, self.cfg, "%1")["state"], "unreadable")

        copy_mode = SyntheticBackend([_row(pane_in_mode="1", cursor_y=str(y), cursor_x="2")], {"%1": text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=copy_mode):
            self.assertEqual(member_probe.codex_state(window.tmux, self.cfg, "%1")["state"], "unreadable")

    def test_claude_on_synthetic_non_tmux_backend_with_seats(self):
        backend = SyntheticBackend([_row(pane_id="%7", pane_pid="500", pane_current_command="claude")], {})
        ps_out = "  500     1\n  501   500\n"
        session = {
            "pid": 501,
            "sessionId": "sess-123",
            "status": "idle",
            "statusUpdatedAt": 1700000000000,
            "name": "ada",
        }
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend), \
             patch.object(terminal_read.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ps_out, "")), \
             patch.object(claude_probe, "transcripts_readable", return_value=False):
            seat = terminal_read.seats(window.tmux, self.cfg)
            seen = claude_probe.claude(
                lambda s: [(s(501)[0], s(501)[1], session)],
                lambda pane, s: [501, [1, 2], None, pane, s.get("name")],
                lambda file: {},
                "%7",
                seat,
                started=lambda pid: [1, 2],
            )
        self.assertEqual(seen["state"], "idle")
        self.assertEqual(seen["session"], "sess-123")
        self.assertEqual(seen["name"], "ada")

    def test_adapter_lead_and_pane_activity_route_to_backend(self):
        text, y = agy_screen(
            prompt="> ",
            footer="? for shortcuts    Gemini Neon · high",
            before=("New chat", "─" * 60, "> Real user prompt"),
        )
        rows = text.split("\n")
        styled_rows = list(rows)
        prompt_idx = rows.index("> Real user prompt")
        styled_rows[prompt_idx] = "\x1b[1m> Real user prompt\x1b[0m"
        styled = "\n".join(styled_rows)
        backend = SyntheticBackend([_row(cursor_y=str(y), cursor_x="2", history_size="0")], {"%1": text}, {"%1": styled})
        io = adapters.ProbeIO(window.tmux, lambda p, s: None)
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            result = adapters.adapter("agy").lead(io, self.cfg, "%1", None, "agy", 100)
        self.assertIsNotNone(result)
        seen, nonempty, cmd = result
        self.assertEqual(seen["state"], "idle")
        self.assertTrue(seen["user_prompt"])
        self.assertTrue(nonempty)
        self.assertEqual(cmd, "agy")

    def test_process_and_model_helpers_route_to_backend(self):
        text, y = agy_screen(footer="? for shortcuts    Gemini Helium · low")
        backend = SyntheticBackend([_row(cursor_y=str(y), cursor_x="2", pane_pid="30")], {"%1": text}, {"%1": text})
        with self._forbid_tmux(), patch.object(terminal, "backend", return_value=backend):
            self.assertEqual(terminal_read.pane_process(window.tmux, self.cfg, "%1"), ("30", "/dev/ttys001"))
            self.assertEqual(
                terminal_read.hook_foreground_fields(window.tmux, self.cfg, "%1"),
                ["10", "20", "30", "0", "/dev/ttys001"],
            )
            with patch.object(agy_model, "_foreground", return_value=["40", 50, 60]):
                reading = agy_model.reading(window.tmux, self.cfg, "%1", ["10", "20"])
        self.assertEqual(reading, {"session": ["10", "20", "%1", "40", 50, 60], "model": "Gemini Helium", "effort": "low"})

    def test_tmux_uses_the_supplied_callable(self):
        text, y = agy_screen(footer="? for shortcuts    Gemini Helium · low")
        calls = []

        def legacy_tmux(cfg, *args):
            calls.append(args)
            if "capture-pane" in args:
                return text
            return f"{y} 2 0 0 agy\t0"

        for meta in ({}, {"terminal": {"adapter": "tmux", "socket": "example"}}):
            with patch.object(terminal, "backend", side_effect=AssertionError("unexpected backend")):
                seen = member_probe.agy_state(legacy_tmux, {"meta": meta}, "%1")
            self.assertEqual(seen["state"], "idle")
        self.assertTrue(any("display-message" in c for c in calls))
        self.assertTrue(any("capture-pane" in c for c in calls))

    def test_wrapped_callback_never_runs_for_zellij(self):
        def forbidden(*args):
            raise AssertionError("unexpected tmux command")

        callback = partial(forbidden, "wrapped")
        backend = SyntheticBackend([_row(cursor_y="1", cursor_x="2")], {"%1": "screen"}, {"%1": "styled"})
        with patch.object(terminal, "backend", return_value=backend):
            self.assertEqual(terminal_read.capture(callback, self.cfg, "%1"), "screen")
            pos = terminal_read.agy_pane(callback, self.cfg, "%1", "")[0]
            self.assertEqual(terminal_read.agy_styled_proof(callback, self.cfg, "%1", "", pos), "styled")
            self.assertEqual(terminal_read.codex_pane(callback, self.cfg, "%1", "")[1:3], (1, 2))
            self.assertEqual(terminal_read.pane_process(callback, self.cfg, "%1"), ("100", "/dev/ttys001"))
            self.assertEqual(terminal_read.hook_foreground_fields(callback, self.cfg, "%1")[2], "100")
            self.assertEqual(terminal_read.legacy_pane_pid(callback, self.cfg, "%1"), "100")
            backend._plain.clear()
            self.assertIsNone(terminal_read.capture(callback, self.cfg, "%1"))

    def test_explicit_backend_is_used_directly(self):
        backend = SyntheticBackend([_row()], {"%1": "screen"})
        with patch.object(terminal, "backend", side_effect=AssertionError("unexpected backend")):
            self.assertEqual(terminal_read.capture(backend, self.cfg, "%1"), "screen")
            self.assertEqual(terminal_read.pane_process(backend, self.cfg, "%1"), ("100", "/dev/ttys001"))

    def test_unknown_fields_and_duplicate_identities_are_not_evidence(self):
        backend = SyntheticBackend([_row()], {})
        self.assertEqual(terminal_read.codex_pane(backend, self.cfg, "%1", "")[1:4], (None, None, None))
        self.assertIsNone(terminal_read.agy_pane(backend, self.cfg, "%1", "")[3])
        backend._rows.append(_row(pane_pid="101"))
        with self.assertRaises(ValueError):
            terminal_read.pane_process(backend, self.cfg, "%1")
        backend._rows = [_row(), _row(pane_id="%2"), _row(pane_id="%3", pane_pid="101", pane_dead="1")]
        ps = subprocess.CompletedProcess([], 0, "100 1\n101 1\n", "")
        with patch.object(terminal_read.subprocess, "run", return_value=ps):
            seat = terminal_read.seats(backend, self.cfg)
        self.assertEqual(seat(100), (None, 0))
        self.assertEqual(seat(101), (None, 0))

    def test_explicit_tmux_client_cannot_override_zellij(self):
        backend = SyntheticBackend([_row()], {"%1": "screen"})
        client = Tmux("example")
        with patch.object(client, "_run", side_effect=AssertionError("unexpected tmux command")), \
                patch.object(terminal, "backend", return_value=backend):
            self.assertEqual(terminal_read.capture(client, self.cfg, "%1"), "screen")

    def test_tmux_row_lookup_uses_supplied_runner(self):
        calls = []

        def read(cfg, *args):
            calls.append(args)
            return ""

        with patch.object(terminal, "backend", side_effect=AssertionError("unexpected backend")):
            self.assertIsNone(terminal_read.pane_row(read, {}, "%1"))
            self.assertEqual(calls[0][0], "list-panes")
            with self.assertRaises(ValueError):
                terminal_read.pane_process(read, {}, "%1")

    def test_ambiguous_selection_never_reaches_the_callback(self):
        cfg = {"meta": dict(self.cfg["meta"], tmux="example")}
        with self._forbid_tmux(), self.assertRaises(ValidationError):
            terminal_read.capture(window.tmux, cfg, "%1")
