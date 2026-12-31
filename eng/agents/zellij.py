"""Native Zellij pane observations and guarded, explicitly addressed input."""
import ctypes
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from domain.values import FixedLine, PLAIN
from .claude_probe import ProcessInfo, process_started
from .codex_layout import _invocation
from .shell import LaunchLine


_PANE = re.compile(r"%(0|[1-9][0-9]*)")
_CONTROLS = {"0": "48", "C-o": "15"}
_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def _output(*cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return result.stdout if result.returncode == 0 else None
    except _ERRORS:
        return None


def _darwin_ttys():
    """Match the kernel terminal device number to a real pseudoterminal node."""
    devices = {}
    with os.scandir("/dev") as entries:
        for entry in entries:
            if not re.fullmatch("ttys[0-9]+", entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISCHR(info.st_mode):
                devices[info.st_rdev] = entry.name
    return devices


def _darwin_processes():
    """Read the same kernel process records used for birth tokens, without ps resolving every tty."""
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    count = lib.proc_listallpids(None, 0)
    if count <= 0:
        return {}
    pids = (ctypes.c_int * (count + 128))()
    size = lib.proc_listallpids(pids, ctypes.sizeof(pids))
    if not 0 < size < len(pids):
        return {}  # Refuse a truncated list.
    devices, table = _darwin_ttys(), {}
    info = ProcessInfo()
    for pid in pids[:size]:
        if pid <= 0:
            continue
        got = lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
        if got != ctypes.sizeof(info) or info.pid != pid:
            continue
        table[str(pid)] = (str(info.ppid), str(info.pgid), str(info.tpgid),
                           devices.get(info.tdev, "?"), os.fsdecode(info.name or info.comm))
    return table


def _processes():
    if sys.platform == "darwin":
        try:
            return _darwin_processes()
        except (OSError, AttributeError):
            return {}
    rows = _output("ps", "-axo", "pid=,ppid=,pgid=,tpgid=,tty=,comm=")
    table = {}
    for row in (rows or "").splitlines():
        fields = row.split(None, 5)
        if len(fields) == 6 and fields[0].isdigit():
            pid, parent, group, foreground, tty, command = fields
            table[pid] = parent, group, foreground, tty, os.path.basename(command)
    return table


def _server(session, table):
    """Require a unique server process whose socket names this exact session."""
    matches = []
    directory = os.environ.get("ZELLIJ_SOCKET_DIR")
    for pid, (_, _, _, _, command) in table.items():
        if command != "zellij":
            continue
        try:
            args, _ = _invocation(int(pid))
            if len(args) != 3 or args[1] != b"--server" or os.path.basename(args[0]) != b"zellij":
                continue
            socket = Path(os.fsdecode(args[2]))
            if socket.name != session or not socket.is_socket() or socket.stat().st_uid != os.getuid():
                continue
            if directory and not socket.parent.parent.samefile(directory):
                continue
            birth = process_started(int(pid))
            if birth:
                start = birth[0] * 1000000 + birth[1] if isinstance(birth[0], int) else birth[1]
                matches.append([pid, str(start)])
        except _ERRORS:
            continue
    return matches[0] if len(matches) == 1 else None


def _marker(pid, session):
    try:
        _, env = _invocation(int(pid))
    except _ERRORS:
        return None
    names = [entry for entry in env if entry.startswith(b"ZELLIJ_SESSION_NAME=")]
    numbers = [entry.split(b"=", 1)[1] for entry in env if entry.startswith(b"ZELLIJ_PANE_ID=")]
    if not names and not numbers:
        return None
    if (names != [b"ZELLIJ_SESSION_NAME=" + session.encode()] or len(numbers) != 1
            or not re.fullmatch(b"0|[1-9][0-9]{0,9}", numbers[0])):
        return -1  # Conflicting evidence cannot be replaced by a child's marker.
    return int(numbers[0])


def _roots(table, server, session):
    """Match the server's terminal children by their own pane markers, never by process order."""
    roots = {}
    for pid, (parent, group, foreground, tty, _) in table.items():
        if parent != server or tty in ("?", "??"):
            continue
        job = table.get(foreground)
        if not job or job[1:4] != (foreground, foreground, tty):
            job = None
        number = _marker(pid, session)
        # Some system shells hide their environment. Their direct foreground
        # child can still prove the inherited pane ID on the very same tty.
        if number is None and job and job[0] == pid:
            number = _marker(foreground, session)
        if number is None or number < 0:
            continue
        command = job[-1] if job else ""
        roots[number] = (pid, "/dev/" + tty, command) if number not in roots else ("", "", "")
    return roots


def _number(value):
    return str(value) if type(value) is int and value >= 0 else ""


def _flag(value):
    return str(int(value)) if type(value) is bool else ""


def _cursor(pane):
    coords = pane.get("cursor_coordinates_in_pane")
    if not isinstance(coords, list) or len(coords) != 2:
        return "", ""
    result = []
    for at, axis, size in zip(coords, "xy", ("columns", "rows")):
        origin, content = pane.get("pane_" + axis), pane.get("pane_content_" + axis)
        limit = pane.get("pane_content_" + size)
        if not all(map(_number, (at, origin, content, limit))) or content < origin:
            return "", ""
        pos = at - (content - origin)
        if not 0 <= pos < limit:
            return "", ""
        result.append(str(pos))
    return result


def _json_rows(raw):
    rows = json.loads(raw or "[]")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid Zellij listing")
    return rows


class Zellij:
    def __init__(self, session):
        if not isinstance(session, str) or not PLAIN.fullmatch(session):
            raise ValueError("expected an explicit session name")
        self.session = session

    def _action(self, *args):
        return _output("zellij", "--session", self.session, "action", *args)

    def run(self, *args):
        """Explicit inspection and tab actions. Input and focus require their own guards."""
        inspect = args and args[0] in ("list-panes", "list-tabs", "current-tab-info", "list-clients", "dump-layout")
        create = (len(args) == 4 and args[:2] == ("new-tab", "--name") and args[3] == "--no-focus"
                  and isinstance(args[2], str) and PLAIN.fullmatch(args[2]))
        move = (len(args) == 4 and args[:2] == ("move-tab", "-t") and args[3] in ("left", "right")
                and isinstance(args[2], str) and re.fullmatch("[0-9]+", args[2]))
        if inspect:
            return self._read(*args)
        return self._action(*args) if (create or move) and self.server() else None

    def _read(self, *args):
        pin = _server(self.session, _processes())
        if pin:
            result = self._action(*args)
            if _server(self.session, _processes()) == pin:
                return result

    def server(self):
        pin = _server(self.session, _processes())
        try:
            if pin and _json_rows(self._action("list-tabs", "--json")) and _server(self.session, _processes()) == pin:
                return pin
            return None
        except ValueError:
            return None

    def _snapshot(self):
        table = _processes()
        pin = _server(self.session, table)
        if not pin:
            return []
        try:
            panes = _json_rows(self._action("list-panes", "--all", "--json"))
            tabs = _json_rows(self._action("list-tabs", "--all", "--json"))
        except ValueError:
            return []
        by_id = {_number(tab.get("tab_id")): tab for tab in tabs}
        if "" in by_id or len(by_id) != len(tabs):
            return []
        table = _processes()
        if _server(self.session, table) != pin:
            return []
        roots = _roots(table, pin[0], self.session)
        result, ids = [], set()
        for pane in panes:
            if pane.get("is_plugin") is not False:
                continue
            number, tab_id = _number(pane.get("id")), _number(pane.get("tab_id"))
            if not number or number in ids or tab_id not in by_id:
                return []
            ids.add(number)
            tab = by_id[tab_id]
            index = _number(tab.get("position"))
            pid, tty, command = roots.get(int(number), ("", "", ""))
            x, y = _cursor(pane)
            native = pane.get("pane_command")
            if not command and isinstance(native, str) and re.fullmatch(r"[\w./+-]+", native):
                command = os.path.basename(native)
            row = dict(pid=pin[0], start_time=pin[1], session_id="$" + pin[0], session_name=self.session,
                       window_id="@" + tab_id, window_index=str(int(index) + 1) if index else "",
                       window_name=tab.get("name") if isinstance(tab.get("name"), str) else "",
                       window_active=_flag(tab.get("active")), pane_id="%" + number, pane_pid=pid,
                       pane_tty=tty, pane_dead=_flag(pane.get("exited")), pane_active=_flag(pane.get("is_focused")),
                       pane_current_command=command, pane_in_mode="", history_size="", cursor_x=x, cursor_y=y,
                       pane_width=_number(pane.get("pane_content_columns")), pane_height=_number(pane.get("pane_content_rows")))
            writable = (tab.get("is_sync_panes_active") is False and pane.get("is_held") is False
                        and pane.get("is_suppressed") is False and pane.get("is_selectable") is True)
            result.append((row, writable))
        return result

    def panes(self):
        return [row for row, _ in self._snapshot()]

    def capture(self, pane, styled=False):
        if not isinstance(pane, str) or not _PANE.fullmatch(pane):
            return None
        pin = _server(self.session, _processes())
        if not pin:
            return None
        # A missing terminal can still produce a successful, blank dump.
        try:
            rows = _json_rows(self._action("list-panes", "--all", "--json"))
        except ValueError:
            return None
        if sum(r.get("is_plugin") is False and _number(r.get("id")) == pane[1:] for r in rows) != 1:
            return None
        screen = self._action("dump-screen", "--pane-id", "terminal_" + pane[1:], *(["--ansi"] if styled else []))
        return screen if _server(self.session, _processes()) == pin else None

    def focus(self, pane):
        if not isinstance(pane, str) or not _PANE.fullmatch(pane) or os.environ.get("ZELLIJ_SESSION_NAME") != self.session:
            return False
        here = "%" + os.environ.get("ZELLIJ_PANE_ID", "")
        live = {row["pane_id"]: row["window_id"] for row in self.panes() if row["pane_dead"] == "0"}
        if here not in live or pane not in live:
            return False
        if live[here] != live[pane] and self._action("go-to-tab-by-id", live[pane][1:]) is None:
            return False
        return self._action("focus-pane-id", "terminal_" + pane[1:]) is not None

    def send(self, pane, key, fields):
        if not isinstance(pane, str) or not _PANE.fullmatch(pane):
            return False
        try:
            expected = list(fields.items() if isinstance(fields, dict) else fields)
            if not expected or len(dict(expected)) != len(expected):
                return False
        except (TypeError, ValueError):
            return False
        target = ("--pane-id", "terminal_" + pane[1:])
        if type(key) is LaunchLine or type(key) is FixedLine and FixedLine.is_fixed(FixedLine.unlabelled(key)):
            args = ("write-chars", *target, "--", key)
        elif key is None or type(key) is str and key in _CONTROLS:
            args = ("write", *target, *("13" if key is None else _CONTROLS[key]).split())
        else:
            return False
        for row, writable in self._snapshot():
            if row["pane_id"] != pane or row["pane_dead"] != "0" or not writable:
                continue
            if all(type(k) is str and type(v) is str and v and row.get(k) == v for k, v in expected):
                return self._action(*args) is not None
        return False
