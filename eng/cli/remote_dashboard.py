"""Read-only operator dashboard for a standalone connector."""
from contextlib import nullcontext
from pathlib import Path
import re
import shutil
import sys
import time

from agents import remote_display as display
from agents.remote_session import private
from domain.values import PLAIN
from views import adapter
from views.cells import ago
from views.dashboard_layout import plain
from views.navigation import _motion_delta


def _age(at, now):
    return f"{ago(now - at)} ago" if display.before(at, now) else "none"


class Screen:
    def __init__(self, root, interactive):
        self.root, self.interactive = root, interactive
        self.names, self.selected, self.hint = [], None, ""
        self.marks = False

    def paste_mode(self):
        return ""

    def data(self):
        data = display.read(self.root)
        rows = data.get("members")
        rows = {name: row for name, row in rows.items() if PLAIN.fullmatch(name) and isinstance(row, dict)} if isinstance(rows, dict) else {}
        self.names = sorted(rows)
        if self.selected not in rows:
            self.selected = next(iter(self.names), None)
        return data, rows

    def jump(self, data, rows, now):
        if self.interactive and self.selected in rows and display.fresh(data, now):
            return display.target(self.root, self.selected, rows[self.selected])

    def keys(self, data):
        self.hint = ""
        for key in re.findall(rb"\x1b(?:\[|O)[0-9;]*[A-Za-z~]|.", data, re.S):
            if key.lower() == b"q":
                return True
            if key in (b"\r", b"\n"):
                who = self.selected
                state, rows = self.data()
                target = self.jump(state, rows, time.time()) if who == self.selected else None
                if not target or not target[0].focus(target[1]):
                    self.hint = "Jump unavailable"
                return False
            if self.names and (delta := _motion_delta(key, 8)):
                self.selected = adapter.move(self.names, self.selected, delta)
        return False

    def lines(self, width, height):
        if width < 1 or height < 1:
            return []
        now = time.time()
        data, rows = self.data()
        team = display.label(data.get("team"), display.TEAM)
        host = display.label(data.get("host"), display.HOST)
        fresh = display.fresh(data, now)
        state = data.get("state") if data.get("state") in display.STATES else "unknown"
        status = state if fresh or state == "stopped" else "snapshot stale" if data else "waiting for snapshot"
        note = f"Local readings {_age(data.get('updated'), now)}" if data and not fresh else None
        members = {name: display.member(row) for name, row in rows.items()}
        seen = members.get(self.selected, {})
        detail = " · ".join(filter(None, (seen.get("terminal"), seen.get("pane"), f"PID {seen['pid']}" if seen.get("pid") else None)))
        footer = None
        if self.interactive:
            available = " · Enter jump" if self.jump(data, rows, now) else ""
            footer = self.hint or f"↑↓ select{available} · q close"
        return adapter.screen(("Connector", team, host),
                              f"{status} · central contact {_age(data.get('contact'), now)}",
                              "green" if fresh and state == "connected" else "yellow",
                              note, members, self.selected, detail, footer, width, height)


def watch(folder, watch_screen):
    root = Path(folder).resolve()
    private(root)
    interactive = sys.stdout.isatty() and sys.stdin.isatty()
    screen = Screen(root, interactive)
    if interactive:
        return watch_screen(screen, nullcontext(), True, sys.stdin.fileno())
    return plain(screen.lines(*shutil.get_terminal_size()))
