"""Read-only operator dashboard for a standalone connector."""
from contextlib import nullcontext
from pathlib import Path
import shutil
import sys
import time

from agents import remote_display as display
from agents.remote_session import private
from domain.values import PLAIN
from views import adapter
from views.cells import ago
from views.dashboard_layout import plain
from views.timers import adapter_timers_part


def _age(at, now):
    return f"{ago(now - at)} ago" if display.before(at, now) else "none"


class Screen:
    def __init__(self, root, interactive):
        self.root = root
        self.board = adapter.Board(adapter.PaneNavigation() if interactive else None)
        self.marks = False

    def paste_mode(self):
        return ""

    def data(self):
        data = display.read(self.root)
        rows = data.get("members")
        rows = {name: row for name, row in rows.items() if PLAIN.fullmatch(name) and isinstance(row, dict)} if isinstance(rows, dict) else {}
        return data, rows

    def target(self, who, data, rows, now):
        if who in rows and display.fresh(data, now):
            return display.target(self.root, who, rows[who])

    def jump(self, who):
        """Everything is read and verified again at the key. Returns why not."""
        target = self.target(who, *self.data(), time.time())
        if not target or not target[0].focus(target[1]):
            return "Jump unavailable"

    def keys(self, data):
        return self.board.nav.keys(data, self.jump)

    def lines(self, width, height):
        now = time.time()
        data, rows = self.data()
        team = display.label(data.get("team"), display.TEAM)
        host = display.label(data.get("host"), display.HOST)
        fresh = display.fresh(data, now)
        state = data.get("state") if data.get("state") in display.STATES else "unknown"
        status = state if fresh or state == "stopped" else "snapshot stale" if data else "waiting for snapshot"
        note = f"Local readings {_age(data.get('updated'), now)}" if data and not fresh else None
        members = {name: display.member(row) for name, row in rows.items()}
        timers = adapter_timers_part(None, members, now, current=fresh and state == "connected")
        return self.board.lines(("Connector", team, host), f"{status} · central contact {_age(data.get('contact'), now)}",
                                "green" if fresh and state == "connected" else "yellow", note,
                                members, timers, width, height, now,
                                window=lambda who: bool(self.target(who, data, rows, now)))


def watch(folder, watch_screen):
    root = Path(folder).resolve()
    private(root)
    interactive = sys.stdout.isatty() and sys.stdin.isatty()
    screen = Screen(root, interactive)
    if interactive:
        return watch_screen(screen, nullcontext(), True, sys.stdin.fileno())
    return plain(screen.lines(*shutil.get_terminal_size()))
