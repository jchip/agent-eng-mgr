"""Terminal observations and guarded input for Codex delivery."""
from dataclasses import dataclass, field
import os
import re

from domain.terminal import selection
from domain.values import PANE
from . import terminal
from .codex_input import Refused, _SGR
from .guard import InputLineGuard


PANE_FIELDS = ("pid", "start_time", "pane_id", "pane_pid", "pane_tty", "pane_dead",
               "pane_in_mode", "pane_active", "pane_current_command")
FRAME_FIELDS = ("cursor_y", "cursor_x", "pane_width", "pane_height")
_ZELLIJ_FIELDS = (*PANE_FIELDS, "session_id", "window_id")


def sender_environment():
    """Run the sender without inheriting the caller's terminal target."""
    return {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}


def connect(cfg, run, remaining):
    adapter, endpoint = selection(cfg)
    if adapter == "tmux":
        return TmuxCodex(os.path.expanduser(endpoint or ""), run)
    driver = terminal.backend(cfg)
    action = getattr(driver, "_action", None)
    if action is not None:
        # Check the delivery deadline at the native call, including after send's pane snapshot.
        def checked(*words):
            remaining()
            return action(*words)
        driver._action = checked
    return ZellijCodex(endpoint, driver, remaining)


def _format(fields):
    return "\t".join("#{" + name + "}" for name in fields)


def _panes(rows, pin, adapter, count):
    panes = {}
    for fields in rows:
        if len(fields) != count or list(fields[:2]) != pin or not PANE.fullmatch(fields[2]):
            raise Refused(f"{adapter} server does not match its pin")
        pane = fields[2]
        if fields[5] == "0":
            if pane in panes and panes[pane] != fields:
                raise Refused(f"inconsistent {adapter} pane listing")
            panes[pane] = fields
    pids = [fields[3] for fields in panes.values() if fields[3] or adapter == "tmux"]
    if len(set(pids)) != len(pids):
        raise Refused(f"ambiguous {adapter} pane process")
    return panes


@dataclass(frozen=True)
class TmuxCodex:
    socket: str
    run: object = field(compare=False)

    @property
    def arguments(self):
        where = ("-S" if "/" in self.socket else "-L", self.socket) if self.socket else ()
        return ("tmux", "-N", *where)

    def panes(self, pin):
        listing = self.run(*self.arguments, "list-panes", "-a", "-F", _format(PANE_FIELDS))
        return _panes((tuple(row.split("\t")) for row in listing.splitlines()), pin, "tmux", len(PANE_FIELDS))

    def eligible(self, fields):
        if fields[6:8] != ("0", "1"):
            raise Refused("pane is not active or is in a tmux mode", 2)

    def screen(self, fields, selection_y, stable):
        pane = fields[2]
        selection = () if selection_y is None else (
            ";", "capture-pane", "-p", "-e", "-t", pane, "-S", str(selection_y), "-E", str(selection_y))
        output = self.run(*self.arguments, "display-message", "-p", "-t", pane, _format(PANE_FIELDS + FRAME_FIELDS),
                          ";", "capture-pane", "-p", "-t", pane, *selection)
        info, _, screen = output.partition("\n")
        values = tuple(info.split("\t"))
        if values[:-4] != fields:
            raise Refused("tmux pane changed before capture")
        return values[-4:], screen

    def send(self, fields, geometry, line):
        if not InputLineGuard.send_if(fields[2], line, zip(PANE_FIELDS + FRAME_FIELDS, fields + geometry),
                                      lambda *args: self.run(*self.arguments, *args)):
            raise Refused("tmux pane changed before delivery")


@dataclass(frozen=True)
class ZellijCodex:
    session: str
    driver: object = field(compare=False)
    remaining: object = field(compare=False)

    def _rows(self):
        self.remaining()
        rows = self.driver.panes()
        self.remaining()
        if not rows or any(row.get("session_name") != self.session for row in rows):
            raise Refused("Zellij session does not match its pin")
        return rows

    def _fields(self, row):
        return tuple(row.get(name, "") for name in _ZELLIJ_FIELDS)

    def panes(self, pin):
        return _panes((self._fields(row) for row in self._rows()), pin, "Zellij", len(_ZELLIJ_FIELDS))

    def eligible(self, fields):
        if fields[6] not in ("", "0") or fields[7] != "1":
            raise Refused("pane is not active or is in a terminal mode", 2)
        if not re.fullmatch(r"\$[0-9]+", fields[9]) or not re.fullmatch(r"@[0-9]+", fields[10]):
            raise Refused("Zellij pane has no stable session or tab ID")

    def _geometry(self, fields):
        matches = [row for row in self._rows() if row.get("pane_id") == fields[2]]
        if len(matches) != 1 or self._fields(matches[0]) != fields:
            raise Refused("Zellij pane changed before capture")
        return tuple(matches[0].get(name, "") for name in FRAME_FIELDS)

    def screen(self, fields, selection_y, stable):
        geometry = self._geometry(fields)
        pane = fields[2]
        screen = self.driver.capture(pane)
        if screen is None:
            raise Refused("Zellij pane capture unavailable")
        rows = [row.rstrip(" \r") for row in screen.splitlines()]
        if selection_y is not None:
            styled = self.driver.capture(pane, styled=True)
            styled_rows = (styled or "").splitlines()
            if not 0 <= selection_y < min(len(rows), len(styled_rows)):
                raise Refused("Zellij styled composer row unavailable", 2)
            row = re.sub(r" +((?:\x1b\[[0-9;]*m)*)$", r"\1", styled_rows[selection_y])
            if _SGR.sub("", row) != rows[selection_y]:
                raise Refused("Zellij styled composer row changed", 2)
            rows.append(row)
        after = self._geometry(fields)
        if stable and (not all(value.isdecimal() for value in geometry) or after != geometry):
            raise Refused("Zellij composer geometry is unverified or changed", 2)
        return geometry, "\n".join(rows) + "\n"

    def send(self, fields, geometry, line):
        self.remaining()
        expected = dict(zip(_ZELLIJ_FIELDS + FRAME_FIELDS, fields + geometry))
        if not expected["pane_in_mode"]:
            expected.pop("pane_in_mode")
        if not self.driver.send(fields[2], line, expected):
            raise Refused("Zellij pane changed before delivery")
