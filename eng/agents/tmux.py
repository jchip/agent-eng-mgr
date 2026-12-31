"""Tmux commands behind the terminal driver interface."""
import os
import re
import subprocess

from domain.values import FixedLine, PANE
from .guard import InputLineGuard
from .shell import FIELDS as LAUNCH_FIELDS, LaunchLine


_PANE_FIELDS = (
    "pid", "start_time", "session_id", "session_name", "window_id", "window_index", "window_name",
    "window_active", "pane_id", "pane_pid", "pane_tty", "pane_dead", "pane_active", "pane_current_command",
    "pane_in_mode", "pane_width", "pane_height", "cursor_x", "cursor_y", "history_size",
)
_PANES = "\t".join(f"#{{{field}}}" for field in _PANE_FIELDS)
_CONTROL = {"0": InputLineGuard.skip_agy_survey, "C-o": InputLineGuard.restore_claude_composer}


class Tmux:
    def __init__(self, socket=None):
        self.socket = socket

    def _run(self, *args):
        socket = os.path.expanduser(self.socket) if self.socket else None
        target = ["-S" if "/" in socket else "-L", socket] if socket else []
        env = dict(os.environ)
        env.pop("TMUX", None)
        try:
            result = subprocess.run(["tmux", "-N", *target, *args], env=env, capture_output=True,
                                    text=True, errors="replace", timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    def server(self):
        result = self._run("display-message", "-p", "#{pid} #{start_time}")
        fields = (result or "").split()
        if len(fields) == 2 and all(re.fullmatch(r"[0-9]+", field) for field in fields):
            return fields
        return None

    def panes(self):
        result = self._run("list-panes", "-a", "-F", _PANES)
        return [dict(zip(_PANE_FIELDS, fields)) for line in (result or "").split("\n")
                if len(fields := line.split("\t")) == len(_PANE_FIELDS)]

    def capture(self, pane, styled=False):
        if isinstance(pane, str) and PANE.fullmatch(pane):
            return self._run("capture-pane", "-pe" if styled else "-p", "-t", pane)
        return None

    def _here(self, rows):
        pane = os.environ.get("TMUX_PANE", "")
        source = os.environ.get("TMUX", "").rsplit(",", 2)
        if not PANE.fullmatch(pane) or len(source) != 3 or not re.fullmatch(r"[0-9]+", source[2]):
            return None
        return next((row for row in rows if row["pane_id"] == pane and row["pid"] == source[1]
                     and row["session_id"] == "$" + source[2] and row["pane_dead"] == "0"), None)

    def current_pane(self):
        here = self._here(self.panes())
        return here["pane_id"] if here else None

    def focus(self, pane):
        if not isinstance(pane, str) or not PANE.fullmatch(pane):
            return False
        rows = self.panes()
        here = self._here(rows)
        if not here:
            return False
        for row in rows:
            if row["pane_id"] == pane and row["session_id"] == here["session_id"] and row["pane_dead"] == "0":
                window = f"{row['session_id']}:{row['window_id']}"
                return (self._run("select-pane", "-t", f"{window}.{pane}") is not None
                        and self._run("select-window", "-t", window) is not None)
        return False

    def send(self, pane, key, fields):
        if not isinstance(pane, str) or not PANE.fullmatch(pane) or not isinstance(fields, dict) or not fields:
            return False
        expected = {"pane_id": pane, "pane_dead": "0", "pane_in_mode": "0"}
        if any(fields.get(name, value) != value for name, value in expected.items()):
            return False
        if any(not isinstance(name, str) or not isinstance(value, str) for name, value in fields.items()):
            return False
        if type(key) is LaunchLine:
            if fields.keys() != set(LAUNCH_FIELDS):
                return False
            return InputLineGuard.launch(pane, key, [(name, fields[name]) for name in LAUNCH_FIELDS], self._run)
        checked = {**fields, **expected}.items()
        if key is None or type(key) is FixedLine and FixedLine.is_fixed(FixedLine.unlabelled(key)):
            return InputLineGuard.send_if(pane, key, checked, self._run)
        if type(key) is str and key in _CONTROL:
            return _CONTROL[key](pane, checked, self._run)
        return False
