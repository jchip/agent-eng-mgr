"""Operator dashboard shared by the standalone connector and a read-only viewer."""
from contextlib import nullcontext
from pathlib import Path
import shutil
import sys
import time

from agents import remote_display as display, remote_transport
from agents.remote_session import private
from domain.values import PLAIN
from views import adapter
from views.cells import ago
from views.dashboard_layout import plain
from views.timers import adapter_timers_part


def _age(at, now):
    return f"{ago(now - at)} ago" if display.before(at, now) else "none"


class Screen:
    def __init__(self, root, interactive, control=None):
        self.root, self.control = root, control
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
        return b"\x03" in data or self.board.nav.keys(data, self.jump)

    def lines(self, width, height):
        now = time.time()
        data, rows = self.data()
        team = display.label(data.get("team"), display.TEAM)
        host = display.label(data.get("host"), display.HOST)
        fresh = display.fresh(data, now)
        state = data.get("state") if data.get("state") in display.STATES else "unknown"
        status = state if fresh or state == "stopped" else "snapshot stale" if data else "waiting for snapshot"
        note = f"Local readings {_age(data.get('updated'), now)}" if data and not fresh else None
        members = {who: display.member(row) for who, row in rows.items()}
        names = display.names(members)
        for who, name in names.items():
            members[who]["name"] = name
        if names and not self.board.nav:       # a plain picture has no details that could tell the IDs
            note = " · ".join(filter(None, (note, "Member IDs: " + ", ".join(f"{name} is {who}" for who, name in sorted(names.items())))))
        timers = adapter_timers_part(None, members, now, current=fresh and state == "connected")
        if self.control:
            note = self.control.note or note

        def window(who):
            # The running connector already checked its panes. Jump still verifies the live target at the key.
            if self.control:
                return fresh and bool(members.get(who, {}).get("pane"))
            return bool(self.target(who, data, rows, now))

        return self.board.lines(("Connector", team, host), f"{status} · central contact {_age(data.get('contact'), now)}",
                                "green" if fresh and state == "connected" else "yellow", note,
                                members, timers, width, height, now, window=window)


def watch(folder, watch_screen, serve=None):
    if serve:
        return _run(folder, watch_screen, serve)
    root = Path(folder).resolve()
    private(root)
    interactive = sys.stdout.isatty() and sys.stdin.isatty()
    screen = Screen(root, interactive)
    if interactive:
        return watch_screen(screen, nullcontext(), True, sys.stdin.fileno())
    return plain(screen.lines(*shutil.get_terminal_size()))


def _run(root, watch_screen, serve):
    """The main thread owns the terminal and signals. Join the connector before releasing its journal."""
    from concurrent.futures import ThreadPoolExecutor
    control = remote_transport.Control()
    screen = Screen(root, True, control)
    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            task = worker.submit(control.run, serve)
            watch_screen(screen, nullcontext(), True, sys.stdin.fileno(), done=task.done)
        finally:
            control.stop.set()
    task.result()       # show fatal errors only after the terminal is restored
