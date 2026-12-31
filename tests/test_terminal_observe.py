"""The core knows panes only through the terminal helpers, and an endpoint only through the settings."""
import ast
from contextlib import contextmanager
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_eng import ROOT, Case, eng
from agents import terminal_observe
from engine import eligibility, lead_refresh, side_wait, team_observation, team_round
from store import state
import loop
import window

TMUX = {"meta": {}}
EXPLICIT = {"meta": {"terminal": {"adapter": "tmux", "socket": "sample"}}}
ZELLIJ = {"meta": {"terminal": {"adapter": "zellij", "session": "sample"}}}
SERVER = ["10", "20"]


def row(pane="%1", **more):
    return {"pid": "10", "start_time": "20", "pane_id": pane, "pane_pid": "30", "pane_dead": "0", "pane_in_mode": "0",
            "pane_current_command": "agy", "pane_width": "80", **more}


def never(*args):
    raise AssertionError(f"unexpected command {args}")


@contextmanager
def driver(*rows):
    with patch.object(terminal_observe, "backend", return_value=Mock(**{"panes.return_value": list(rows)})) as made:
        yield made


class Helpers(unittest.TestCase):
    def test_client_activity_preserves_the_quiet_threshold_and_fails_closed(self):
        now = 10_000
        for raw, expected, quiet in (
            ("9100\n9000\n", (9100, 9000), True),
            ("9000\n9101\n", (9000, 9101), False),
            ("10001\n", (10001,), False),
            ("", (), True),
            ("\n", None, False),
            ("9000\nunknown\n", None, False),
            ("0\n", None, False),
            (None, None, False),
        ):
            with self.subTest(raw=raw), patch.object(window, "run", return_value=raw) as run:
                self.assertEqual(window.client_activity(EXPLICIT), expected)
                self.assertIs(lead_refresh.quiet(window, EXPLICIT, now), quiet)
                run.assert_called_with(EXPLICIT, "list-clients", "-F", "#{client_activity}")
        for error in (OSError(), subprocess.TimeoutExpired("sample", 1)):
            with self.subTest(error=error), patch.object(window, "run", side_effect=error):
                self.assertFalse(lead_refresh.quiet(window, TMUX, now))

    def test_client_activity_is_unknown_without_a_driver_capability(self):
        with patch.object(window, "run", side_effect=never), patch("agents.zellij.Zellij.run", side_effect=never):
            self.assertIsNone(window.client_activity(ZELLIJ))
            self.assertFalse(lead_refresh.quiet(window, ZELLIJ, 10_000))

    def test_a_driver_answers_for_other_terminals_and_without_a_runner(self):
        rows = row(), row("%2", pane_dead="1"), row("%3", pid="11"), row("%4", start_time="21")
        for cfg, run in ((ZELLIJ, never), (ZELLIJ, None), (TMUX, None), (EXPLICIT, None)):
            with self.subTest(cfg=cfg, run=run), driver(*rows) as made:
                self.assertEqual(terminal_observe.live_panes(run, cfg, SERVER), {"%1"})
                self.assertEqual(terminal_observe.target(run, cfg, "%1"), ("30", "agy", 80))
                self.assertIsNone(terminal_observe.target(run, cfg, "%2"))
                self.assertIsNone(terminal_observe.target(run, cfg, "%9"))
                self.assertTrue(terminal_observe.in_foreground(run, cfg, "%1", "agy"))
                made.assert_called_with(cfg)

    def test_a_runner_serves_tmux_teams(self):
        answers = {"list-panes": "10 20 %1 0\n10 20 %2 1\n11 20 %3 0\n10 20 %4\n10 20 %5 0 more\n", "display-message": "30 0 agy 80\n"}
        for cfg in (TMUX, EXPLICIT):
            with self.subTest(cfg=cfg), patch.object(terminal_observe, "backend", never):
                run = Mock(side_effect=lambda cfg, *words: answers[words[0]])
                self.assertEqual(terminal_observe.live_panes(run, cfg, SERVER), {"%1"})
                self.assertEqual(terminal_observe.target(run, cfg, "%1"), ("30", "agy", 80))
                self.assertEqual(run.call_args.args[:5], (cfg, "display-message", "-p", "-t", "%1"))
        for text, expected in (("30 0 agy", ("30", "agy", None)), ("30 1 agy 80", None), ("30 0", None), ("", None), (None, None),
                               ("30 0 agy 80 more", None)):
            with self.subTest(text=text):
                self.assertEqual(terminal_observe.target(lambda *args: text, TMUX, "%1"), expected)

    def test_foreground_needs_the_live_pane_outside_copy_mode(self):
        for bad in (dict(pane_in_mode="1"), dict(pane_dead="1"), dict(pane_current_command="sh")):
            with self.subTest(bad=bad), driver(row(**bad)):
                self.assertFalse(terminal_observe.in_foreground(never, ZELLIJ, "%1", "agy"))
        with driver(row("%2")):
            self.assertFalse(terminal_observe.in_foreground(never, ZELLIJ, "%1", "agy"))
        for text, good in (("0 0 agy", True), ("1 0 agy", False), ("0 1 agy", False), ("0 0 sh", False), ("0 0", False), (None, False)):
            with self.subTest(text=text):
                self.assertEqual(terminal_observe.in_foreground(lambda *args: text, TMUX, "%1", "agy"), good)

    def test_an_unknown_server_or_a_failed_command_has_no_live_pane(self):
        with driver(row()):
            for server in (None, [], ["10", "21"], ["11", "20"]):
                self.assertEqual(terminal_observe.live_panes(never, ZELLIJ, server), set())
        for error in (OSError(), subprocess.TimeoutExpired("sample", 1)):
            self.assertEqual(terminal_observe.live_panes(Mock(side_effect=error), TMUX, SERVER), set())


class Core(unittest.TestCase):
    def test_a_lead_in_another_terminal_is_observed_without_the_runner(self):
        cfg = {"meta": {**ZELLIJ["meta"], "lead": ["lead"], "lead_agents": {"lead": "agy"}}, "members": {}}
        def observe(rows, server=SERVER):
            with driver(*rows), patch.object(team_observation, "adapter") as chosen:
                chosen.return_value.lead.side_effect = lambda io, c, pane, seat, command, width: ({"state": "idle"}, True, (command, width))
                return team_observation.lead_agent(never, None, None, None, lambda pid: pid, cfg, "lead", "%1", None, server)
        self.assertEqual(observe([row()])["pin"], [SERVER, "%1", "30", "30", ("agy", 80)])
        for rows, server in (([row(pane_dead="1")], SERVER), ([row("%2")], SERVER), ([row()], ["10", "21"])):
            self.assertIsNone(observe(rows, server))

    def test_ready_compares_the_endpoint_and_asks_the_driver(self):
        member = {"agent": "agy", "pane": "%1"}
        @contextmanager
        def data():
            yield None
        def ready(cfg, now, *rows):
            cfg, now = ({**c, "members": {"m": member}, "numbered": ["m"]} for c in (cfg, now))
            with driver(*rows), patch("engine.eligibility.value", return_value=SERVER):
                return eligibility.agy_ready("m", cfg, member, False, data, lambda: now, lambda c: SERVER, never, lambda c: c, None)
        other = {"meta": {"terminal": {"adapter": "zellij", "session": "other"}}}
        self.assertTrue(ready(ZELLIJ, ZELLIJ, row()))
        for now in (other, TMUX, EXPLICIT):
            self.assertFalse(ready(ZELLIJ, now, row()))
        self.assertFalse(ready(ZELLIJ, ZELLIJ, row(pane_dead="1")))

    def test_a_prepared_send_stays_on_its_endpoint(self):
        legacy, same = {"meta": {"tmux": "sample"}}, EXPLICIT
        for cfg, now, kept in ((ZELLIJ, ZELLIJ, True), (legacy, same, True), (ZELLIJ, TMUX, False), (legacy, ZELLIJ, False), (TMUX, legacy, False)):
            with self.subTest(cfg=cfg, now=now):
                before, after = ({**c, "members": {"m": {}}} for c in (cfg, now))
                job = {"who": "m", "side_wait_target": (side_wait.endpoint(before), {})}
                flow = Mock()
                with patch.object(side_wait, "_claim_send", return_value=True):
                    self.assertEqual(side_wait.ready_to_send(job, flow, lambda: contextmanager(lambda: (yield))(), after, after, None), kept)

    def test_messages_name_the_terminal_of_the_team(self):
        for cfg, name in ((TMUX, "tmux"), (EXPLICIT, "tmux"), (ZELLIJ, "zellij")):
            seen = SimpleNamespace(cfg={**cfg, "members": {"m": {"name": "m"}}}, server=SERVER)
            [found] = team_round.PaneWatch.notices(seen, {"m"})
            with self.subTest(name=name):
                self.assertEqual(found["key"], f"{name} 10 20")
                self.assertTrue(found["text"].startswith(f"{name} restarted, the panes of m "))

    def test_the_core_names_no_driver_command_or_setting(self):
        root = Path(ROOT, "eng")
        files = {*root.glob("engine/*.py"), *(root / name for name in ("lead_wake.py", "eng.py", "shuffle.py"))}
        for path in files - {root / "engine/team_add.py", root / "engine/start_adoption.py"}:
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    with self.subTest(path=path.name, line=node.lineno):
                        self.assertNotRegex(node.value, r"(?i)tmux|zellij|#\{|list-panes|display-message|capture-pane")


class Saved(Case):
    def test_the_server_pin_keeps_its_saved_key_and_table(self):
        with eng.data() as db:
            loop.value(db, state.SERVER_PIN, SERVER)
            self.assertEqual(loop.value(db, "tmux"), SERVER)
            self.assertEqual(tuple(db.execute("SELECT pid, start FROM server_pin").fetchone()[:2]), tuple(SERVER))

    def test_remembering_follows_the_settings(self):
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%1"}
        for server in (SERVER, None):
            with patch("window.server", return_value=server), eng.data() as db:
                loop.remember_server(db, cfg)
                self.assertEqual(loop.value(db, state.SERVER_PIN), server)


if __name__ == "__main__":
    unittest.main()
