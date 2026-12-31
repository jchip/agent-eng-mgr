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
from views.cells import ago, line
from views.dashboard_layout import plain
from views.navigation import _motion_delta


def _age(at, now):
    return f"{ago(now - at)} ago" if display.before(at, now) else "none"


def _label(row):
    detail = " ".join(filter(None, (row["assistant"], row["model"], row["effort"])))
    context = f"{row['used']:,} tokens" if row["used"] is not None else ""
    if row["percent"] is not None:
        context = " ".join(filter(None, (context, f"{row['percent']}% left")))
    delivery = " · ".join(filter(None, (row["delivery"], "request pending" if row["pending"] else "")))
    return " · ".join(filter(None, (detail, row["state"], context, delivery)))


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
                current = self.names.index(self.selected)
                self.selected = self.names[min(len(self.names) - 1, max(0, current + delta))]
        return False

    def lines(self, width, height):
        if width < 1 or height < 1:
            return []
        now = time.time()
        data, rows = self.data()
        draw = lambda text, colour="": line([(text, colour)], width)
        team = display.label(data.get("team"), display.TEAM)
        host = display.label(data.get("host"), display.HOST)
        fresh = display.fresh(data, now)
        state = data.get("state") if data.get("state") in display.STATES else "unknown"
        status = state if fresh or state == "stopped" else "snapshot stale" if data else "waiting for snapshot"
        out = [draw(" · ".join(filter(None, ("Connector", team, host))), "head"),
               draw(f"{status} · central contact {_age(data.get('contact'), now)}", "green" if fresh and state == "connected" else "yellow")]
        if data and not fresh:
            out.append(draw(f"Local readings {_age(data.get('updated'), now)}", "dim"))
        out.extend(self.members(rows, draw, height - len(out) - int(self.interactive)))
        if self.interactive:
            available = " · Enter jump" if self.jump(data, rows, now) else ""
            out = out[:height - 1] + [draw(self.hint or f"↑↓ select{available} · q close", "dim")]
        return out[:height]

    def members(self, rows, draw, room):
        if not rows or room <= 0:
            return []
        row = display.member(rows[self.selected])
        detail = " · ".join(filter(None, (row["terminal"], row["pane"], f"PID {row['pid']}" if row["pid"] else None)))
        size = room - int(bool(detail) and room > 1)
        start = max(0, self.names.index(self.selected) - size + 1)
        lines = [draw(f"{name:<10}  {_label(display.member(rows[name]))}", "focus" if name == self.selected else "")
                 for name in self.names[start:start + size]]
        if detail and room > 1:
            lines.append(draw(f"{self.selected} · {detail}", "dim"))
        return lines


def watch(folder, watch_screen):
    root = Path(folder).resolve()
    private(root)
    interactive = sys.stdout.isatty() and sys.stdin.isatty()
    screen = Screen(root, interactive)
    if interactive:
        return watch_screen(screen, nullcontext(), True, sys.stdin.fileno())
    return plain(screen.lines(*shutil.get_terminal_size()))
