"""Window operations addressed by stable IDs in one configured Zellij session."""
from contextlib import contextmanager
import json
import os
import re
import time

from domain.errors import No
from domain.values import FixedLine, PANE
from .terminal_windows import composer_text, seats


_WINDOW = re.compile(r"@[0-9]+")
_IDENTITY = ("pid", "start_time", "session_id", "window_id", "pane_id", "pane_pid", "pane_tty", "pane_dead")
_POSITION = ("pane_width", "pane_height", "cursor_x", "cursor_y")


def _list(raw):
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        return []
    return rows if isinstance(rows, list) and all(isinstance(r, dict) for r in rows) else []


class ZellijWindows:
    def __init__(self, driver):
        self.driver = driver
        self.server = driver.server
        self.capture = driver.capture
        self.focus = driver.focus

    def _pane(self, pane):
        if not isinstance(pane, str) or not PANE.fullmatch(pane):
            return None
        return next((row for row in self.driver.panes() if row["pane_id"] == pane and row["pane_dead"] == "0"
                     and row["session_name"] == self.driver.session), None)

    def seats(self):
        return seats((row["pane_id"], row["pane_pid"]) for row in self.driver.panes() if row["pane_dead"] == "0")

    def pane_ids(self):
        return [row["pane_id"] for row in self.driver.panes()]

    def windows(self):
        return {r["pane_id"]: (r["window_id"], r["session_id"], int(r["window_index"]), r["window_active"])
                for r in self.driver.panes() if r["pane_dead"] == "0" and r["window_index"].isdecimal()}

    def location(self, pane):
        row = self._pane(pane)
        if row:
            label = "{session_name}:{window_index} {window_name} {pane_id}".format_map(row)
            return "".join(ch if ch.isprintable() else " " for ch in label)
        return None

    def _frame(self, pane, prompt):
        row = self._pane(pane)
        if not row or any(not row.get(k) for k in (*_IDENTITY, *_POSITION)) or not row["cursor_y"].isdecimal():
            return None, None
        screen = self.capture(pane, styled=True)
        if self._pane(pane) != row:
            return None, None
        return composer_text(screen, int(row["cursor_y"]), prompt), row

    def input_line(self, pane, prompt):
        return self._frame(pane, prompt)[0]

    def type_line(self, pane, text, before_enter, prompt, read):
        if type(text) is not FixedLine:
            raise TypeError("expected a fixed line")
        before, row = self._frame(pane, prompt)
        if before is None:
            return "no input line is to be seen"
        if before:
            return "a text stands in its input line"
        identity = {k: row[k] for k in _IDENTITY}
        if not self._send(pane, text, row):
            return "could not type the line"
        echo = "".join(text.split())
        for _ in range(30):
            time.sleep(0.1)
            shown, current = self._frame(pane, prompt)
            if current and any(current[k] != v for k, v in identity.items()):
                break
            if shown == echo:
                if before_enter:
                    before_enter()
                    if self._frame(pane, prompt) != (shown, current):
                        return "the typed line changed before Enter"
                return None if self._send(pane, None, current) else "could not send Enter"
        return "the typed line doesn't stand there as it should"

    def _send(self, pane, key, row):
        fields = {name: row[name] for name in (*_IDENTITY, *_POSITION)}
        return self.driver.send(pane, key, fields)

    def rename(self, window, members, *, pin=None):
        if not _WINDOW.fullmatch(window):
            return
        pin = self.server() if pin is None else pin
        panes = {row["pane_id"] for row in self.driver.panes() if row["window_id"] == window and row["pane_dead"] == "0"
                 and [row["pid"], row["start_time"]] == pin}
        if pin and all(pane in panes for pane, _ in members) and self.server() == pin:
            self.driver._action("rename-tab", "--tab-id", window[1:], "--", "+".join(name for _, name in members))

    def _tabs(self):
        pin = self.server()
        raw = _list(self.driver._action("list-tabs", "--all", "--json")) if pin else []
        if not raw or not all(type(r.get("tab_id")) is int and r["tab_id"] >= 0
                              and type(r.get("position")) is int and type(r.get("active")) is bool for r in raw):
            raise No("could not verify the tabs of the configured Zellij session")
        raw.sort(key=lambda r: r["position"])
        order = tuple("@" + str(r["tab_id"]) for r in raw)
        active = [w for w, r in zip(order, raw) if r["active"]]
        if ([r["position"] for r in raw] != list(range(len(raw))) or len(set(order)) != len(raw)
                or len(active) > 1 or self.server() != pin):
            raise No("could not verify tab order in the configured Zellij session")
        return pin, order, active[0] if active else None

    def read_order(self, pane):
        snapshot = self._tabs()
        pin, order, active = snapshot
        panes = {w: [] for w in order}
        for row in self.driver.panes():
            if [row["pid"], row["start_time"]] != pin or row["window_id"] not in panes:
                raise No("the tabs changed while reading the Zellij session")
            if row["pane_dead"] == "0":
                panes[row["window_id"]].append(row["pane_id"])
        if not any(pane in found for found in panes.values()):
            raise No(f"the lead's pane {pane} isn't there")
        if self._tabs() != snapshot:
            raise No("the tabs changed while reading the Zellij session")
        rows = [[str(i), w, "1" if w == active else "0", "1", *sorted(panes[w])]
                for i, w in enumerate(order, 1)]
        return snapshot, 1, rows

    def _memberships(self, pin, owned):
        return sorted((row["window_id"], row["pane_id"], row["pane_pid"]) for row in self.driver.panes()
                      if row["window_id"] in owned and row["pane_dead"] == "0"
                      and [row["pid"], row["start_time"]] == pin)

    def _move_order(self, snapshot, after, owned, memberships):
        pin, before, active = snapshot
        rank = {w: i for i, w in enumerate(after)}
        if set(before) != rank.keys() or [w for w in before if w not in owned] != [w for w in after if w not in owned]:
            raise No("moving those tabs would change the order of other tabs")
        current = list(before)
        if {w for w, _, _ in memberships} != owned:
            raise No("could not verify the panes in each Zellij tab to move")
        if self._tabs() != snapshot:
            raise No("the tabs changed meanwhile. Nothing was moved. Run it again")
        after = list(after)
        while current != after:
            i = next(i for i, (a, b) in enumerate(zip(current, current[1:])) if rank[a] > rank[b])
            a, b = current[i:i + 2]
            tab, direction = (b, "left") if b in owned else (a, "right")
            if self._memberships(pin, owned) != memberships:
                raise No("the panes changed during tab reordering. Check the tab order and run it again")
            if tab not in owned or self.driver.run("move-tab", "-t", tab[1:], direction) is None:
                raise No("Zellij refused a tab move. Check the tab order and run it again")
            current[i:i + 2] = [b, a]
            if self._tabs() != (pin, tuple(current), active):
                raise No("the tabs changed during a move. Check the tab order and run it again")

    def _destinations(self, todo, snapshot):
        order = snapshot[1]
        session = "$" + snapshot[0][0]
        wanted = {n: w for w, s, n in todo if s == session and w in order and 1 <= n <= len(order)}
        if len(wanted) != len(todo) or len(set(wanted.values())) != len(todo):
            raise No(f"Zellij can only move known tabs to positions 1 through {len(order)} in this session")
        others = iter(w for w in order if w not in wanted.values())
        return [wanted[i] if i in wanted else next(others) for i in range(1, len(order) + 1)]

    def move_issues(self, todo):
        try:
            self._destinations(todo, self._tabs())
        except No as e:
            return [str(e)]
        return []

    def move(self, todo):
        snapshot = self._tabs()
        owned = {w for w, _, _ in todo}
        self._move_order(snapshot, self._destinations(todo, snapshot), owned, self._memberships(snapshot[0], owned))

    def apply_order(self, pane, snapshot, after, owned, plan):
        pin = snapshot[0][0]
        memberships = self._memberships(pin, owned)
        planned = {(row[1], pane) for row in snapshot[2] if row[1] in owned for pane in row[4:]}
        if {(w, p) for w, p, _ in memberships} != planned:
            raise No("the panes changed meanwhile. Nothing was moved. Run it again")
        self._move_order(snapshot[0], after, set(owned), memberships)

    def _own_title(self, pane, tty):
        row = self._pane(pane)
        if not row or not row["pane_pid"] or row["pane_tty"] != tty:
            return None
        titles = [r.get("title") for r in _list(self.driver.run("list-panes", "--all", "--json"))
                  if r.get("is_plugin") is False and "%" + str(r.get("id")) == pane]
        if len(titles) == 1 and isinstance(titles[0], str) and self._pane(pane) == row:
            return tuple(row[k] for k in _IDENTITY), titles[0]
        return None

    @contextmanager
    def dashboard_title(self, tty):
        if os.environ.get("ZELLIJ_SESSION_NAME") != self.driver.session:
            yield
            return
        pane = "%" + os.environ.get("ZELLIJ_PANE_ID", "")
        try:
            device = os.ttyname(tty.fileno())
        except (OSError, ValueError):
            yield
            return
        before = self._own_title(pane, device)
        changed = before and self.driver._action("rename-pane", "--pane-id", "terminal_" + pane[1:], "--", "AEM") is not None
        try:
            yield
        finally:
            if changed and self._own_title(pane, device) == (before[0], "AEM"):
                self.driver._action("rename-pane", "--pane-id", "terminal_" + pane[1:], "--", before[1])
