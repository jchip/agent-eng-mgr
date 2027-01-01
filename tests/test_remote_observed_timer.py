"""A timer on a bound member's screen reaches the connector's own dashboard. Real tmux, simulated assistants."""
import json
import time
import unittest
from unittest.mock import patch

from test_eng import eng        # first: it makes the modules of AEM importable
from agents import member_probe, pane_timer, remote_display, terminal_windows
from agents.remote_connector import Connector
from agents.remote_session import write
from cli.remote_dashboard import Screen
from views.dashboard_layout import plain
import test_remote_panes as panes
import window


def line(start, text="20m"):
    return time.strftime("[%H:%M:%S] ", time.localtime(start)) + text + " timer running"


class Pane(panes.Panes):
    def connect(self, who):
        self.driver = self.bind(who)
        display = remote_display.Snapshot(dict(host="sample.example", team="Sample"), lambda data: write(self.root / remote_display.FILE, data))
        connector = Connector(self.root / "journal.json", {who: self.driver}, dashboard=display)
        self.addCleanup(connector.close)
        self.connector, self.sent_up = connector, []
        connector.connect(self.sent_up.append)
        connector.receive(dict(type="welcome", members=[who]))

    def draw(self, who, frame):
        """The assistant shows this when its composer is cleared."""
        (self.shown[who] / "empty").write_text(frame)
        self.mark = getattr(self, "mark", 0) + 1
        self.tmux.run("send-keys", "-t", self.items[who]["pane"], "C-u")
        want = [row for row in frame.split("\r\n") if "timer" in row or "Answer" in row]
        self.until(lambda: all(row.split("\033[H")[-1] in self.screen(self.items[who]["pane"]) for row in want))

    def timers(self, who):
        """(the saved deadlines, the rows of the Timers pane) after one more round."""
        self.connector.beat()
        row = remote_display.member(remote_display.read(self.root)["members"][who])
        text = plain(Screen(self.root, True).lines(120, 20))
        for message in self.sent_up:
            self.assertNotIn("timer", json.dumps(message))
        return {name: row[name] for name in remote_display.DEADLINES if name in row}, "Timers" in text

    def codex(self, above, draft=""):
        top, end = f"\033[2J\033[H{above}\r\n\r\n› ", f"\r\n\r\n  gpt-0.1-sample high · Context 37% left · {panes.THREAD} · Ready\r\n  ? for shortcuts"
        rows = above.count("\n") + 3
        return f"{top}\033[2mAsk Codex to do anything\033[22m{end}\033[{rows};3H" if not draft else f"{top}{draft}{end}\033[{rows + draft.count(chr(10))};5H"

    def agy(self, *tasks, above="Answer"):
        label = "auto · Example Model · high" + (f" · {len(tasks)} task(s) · /tasks" if tasks else "")
        foot = "esc to cancel" + label.rjust(len(panes.RULE) - 13) if tasks else panes.AGY_FOOTER
        below = "".join(f"\r\n  ● {task}" for task in tasks) + (f"\r\n{panes.RULE}" if tasks else "")
        return f"\033[2J\033[H{above}\r\n{panes.RULE}\r\n> \r\n{panes.RULE}{below}\r\n{foot}\033[{above.count(chr(10)) + 3};3H"

    def follow(self, who, shown, empty):
        """One timer from its first look to its end."""
        start = int(time.time()) - 60
        self.connect(who)
        self.assertEqual(self.timers(who), ({}, False))
        self.draw(who, shown(line(start)))
        for _ in range(2):
            self.assertEqual(self.timers(who), (dict(timer_end=start + 1200), True))
        now = time.time()
        with patch("time.time", return_value=now + 1300):       # the screen still shows it
            self.assertEqual(self.driver.timer.fields(), {})
        self.draw(who, empty)
        self.assertEqual(self.timers(who), ({}, False))
        self.draw(who, shown(line(start - 7200)))                # it was over before the first look
        self.assertEqual(self.timers(who), ({}, False))

    def test_a_codex_status_row_above_the_composer(self):
        self.follow("cora", lambda row: self.codex(f"• Answer\r\n\r\n{row}"), self.codex("• Answer"))

    def test_an_agy_task_row_below_the_composer(self):
        self.follow("gil", lambda row: self.agy(row), self.agy())

    def test_timer_words_elsewhere_or_without_a_start_are_no_timer(self):
        now = line(time.time())
        self.connect("cora")
        for above in (f"• {now}", f"• Answer\r\n  {now}", f"{now}\r\n\r\n• Answer", f"{now}\r\n• Answer", f"› {now}", f"{now} soon", f"see {now}", "20m timer running", "• 20m timer running",
                      now.replace("20m", "0m"), now.replace("[", "[9")):
            with self.subTest(codex=above):
                self.draw("cora", self.codex(above))
                self.assertEqual(self.timers("cora"), ({}, False))
        self.connector.close()
        (self.root / "journal.json").unlink()
        self.connect("gil")
        for frame in (self.agy(above=f"  ● {now}"), self.agy("20m timer running"), self.agy(f"see {now}"), self.agy(f"{now} x")):
            with self.subTest(agy=frame):
                self.draw("gil", frame)
                self.assertEqual(self.timers("gil"), ({}, False))

    def test_a_screen_that_cannot_tell_keeps_the_last_deadline(self):
        start = int(time.time())
        self.connect("cora")
        self.draw("cora", self.codex(line(start)))
        self.assertEqual(self.timers("cora")[0], dict(timer_end=start + 1200))
        self.draw("cora", self.codex("• Answer", draft="two\r\n  rows"))
        self.assertEqual(self.timers("cora")[0], dict(last_timer_end=start + 1200))

    def test_a_look_asks_the_terminal_no_more_than_before(self):
        for who in ("cora", "gil"):
            driver, counts = self.bind(who), []
            for on_screen in (driver.timer.screen, None):
                calls = []
                def tmux(*args):
                    calls.append(args)
                    return terminal_windows.legacy_command(*args)
                probe = dict(cora=member_probe.codex_state, gil=member_probe.agy_state)[who]
                with patch.dict("os.environ", ENG_DIR=str(driver.folder)):
                    seen = probe(tmux, driver.cfg, driver.pane, folder=lambda: str(driver.folder), on_screen=on_screen)
                counts.append(len(calls))
                self.assertEqual(seen["state"], "idle")
                self.assertNotIn("timer_end", seen)
            self.assertEqual(*counts)


class Lines(unittest.TestCase):
    def test_the_same_line_never_gets_a_later_deadline(self):
        """After a day the same clock time would count as today's."""
        shown, start = pane_timer.Shown("codex"), time.mktime((2030, 6, 3, 10, 0, 0, 0, 0, -1))
        screen = lambda: shown.screen(f"{line(start)}\n\n› \n", 2, 2, 80)
        for now, end in ((start + 60, start + 1200), (start + 1300, None), (start + 86400 + 60, None)):
            with patch("time.time", return_value=now):
                screen()
                self.assertEqual(shown.fields().get("timer_end"), end)

    def test_only_a_whole_and_ordered_duration_counts(self):
        """The shared reader searches, so it would take the end of a malformed one, without its start."""
        start, rule = int(time.time()), "─" * 60
        for text, seconds in (("1h 2m 3s", 3723), ("2m 3s", 123), ("1h 3s", 3603), ("5m 2h", 0), ("5m 5m", 0), ("3s 1m", 0), ("0s", 0), ("0h 0m 0s", 0),
                              ("", 0), ("-5m", 0), ("5x", 0), ("99999m", 0), ("5m  2m", 0)):
            row = line(start, text).replace("]  ", "] ")
            codex, agy = pane_timer.Shown("codex"), pane_timer.Shown("agy")
            codex.screen(f"{row}\n\n› \n", 2, 2, 80)
            agy.screen("\n".join((rule, "> ", rule, "  ● " + row)), 1, 2)
            for shown in (codex, agy):
                with self.subTest(text=text):
                    self.assertEqual(shown.fields(), dict(timer_end=start + seconds) if seconds else {})

    def test_of_two_timers_the_next_one_counts(self):
        shown, start = pane_timer.Shown("agy"), int(time.time())
        rule = "─" * 60
        shown.screen("\n".join((rule, "> ", rule, "  ● " + line(start, "1h 5s"), "  ● " + line(start, "10m"))), 1, 2)
        self.assertEqual(shown.fields(), dict(timer_end=start + 600))
        with patch("time.time", return_value=start + 700):
            self.assertEqual(shown.fields(), dict(last_timer_end=start + 3605))

    def test_the_window_keeps_its_reader(self):
        now = time.time()
        for prompt in (">", "❯"):
            self.assertEqual(window.timer_reading(f"5m timer running\n{prompt}\n  10m timer running", now), (now + 600, 600))
            self.assertEqual(window.timer_reading(f"5m timer running\n{prompt}\n0m timer running", now), (None, None))
        self.assertIsNone(window.timer_reading("› \n10m timer running", now))
        self.assertEqual(window.parse_timer_line(">\n" + line(int(now) - 60), now), int(now) + 1140)


for _name in dir(panes.Panes):
    if _name.startswith("test_") and _name not in vars(Pane):
        setattr(Pane, _name, None)      # only its own tests run here


if __name__ == "__main__":
    unittest.main()
