"""The dashboard: a full screen picture of the team that redraws itself. It only reads.
`aem run` starts it as a program of its own, so that nothing here can slow or stop the loop."""
import os, re, select, shutil, signal, subprocess, sys, termios, time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Callable
from domain.errors import No
from domain.machine import holder_label
from domain.team import called
from store.dashboard import done_since, look_tasks
from store.db import DatabaseError, folder, snapshot_db
from store.notices import typed_history
from store.state import read
from store.timed import TimedRepo
from views import dashboard_layout, dashboard_parts
from views.cells import ago, cells, clean, cut, line
from views.dashboard_layout import COLOURS, MODES, TALL, WIDE, focused_index, navigation_footer, panel, plain, share
from views.dashboard_parts import GROUPS, STATES, TYPED, group, lead_part, lead_rows, typed_part
from views.navigation import POPUP_HELP, Navigation, Row, Rows
from views.plugins import plugins_part
from views.timed import dashboard_item
from views.timers import stamp, timers_part

import window

READ_EVERY = 2          # seconds between two looks at the data. The clocks move every second


@dataclass(frozen=True)
class DashboardSource:
    team: Callable
    status: Callable
    pending_red_keep: Callable
    placed: Callable
    log: Callable
    hm: Callable
    quota: Callable
    cadence: Callable


_source = None


def bind(source):
    global _source
    _source = source


def _configured():
    if _source is None:
        raise No("the dashboard needs AEM startup")
    return _source


# --- what it shows
def copied():
    return snapshot_db(folder(), _configured().team().get("machines_db"))


def snapshot():
    source = _configured()
    cfg, day = source.team(), time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
    with copied() as db:
        s = source.status(lambda: nullcontext(db))
        for key in ("untils", "deferred", "reservations"):
            s[key] = read(db, key) or {}
        s["timed"] = [dashboard_item(r) for r in TimedRepo(db).items(active=True)]
        s["checks"] = cfg.get("checks", [])
        s["check_state"] = read(db, "checks") or {}
        s["machine_plugins"] = cfg.get("machine_plugins", [])
        s["machine_plugin_state"] = read(db, "machine_plugins") or {}
        s["done"] = done_since(db, day)
        s["typed"] = typed_history(db)
        going = {t["id"] for t in s["tasks"] if source.pending_red_keep(db, t)}
        looks = look_tasks(db)
    s["folder"] = folder()
    s["called"] = {w: called(cfg, w) for w in cfg["members"]}
    s["context"] = {w: m.get("context") for w, m in cfg["members"].items()}
    s["lead"] = [t for t in s["tasks"] if not t["hold"] and (
        t["state"] == "WAITS" or (t["state"] == "RED" and t["id"] not in looks)
        or t["id"] in going)]
    return s


def members_part(s, now, width):
    return dashboard_parts.members_part(s, now, width, quota=_configured().quota(), lead_rows=lead_rows)


def tasks_part(s, now, width):
    return dashboard_parts.tasks_part(s, now, width, group=group, share=share)


def machines_part(s):
    return dashboard_parts.machines_part(s, hm=_configured().hm)


def header(s, now, width):
    every = 15 if _source is None else _source.cadence()
    return dashboard_layout.header(s, now, width, every=every)


def column(parts, width, height, frame, got=None, nav=None):
    return dashboard_layout.column(parts, width, height, frame, got, nav, allocate=share,
                                   locate_focus=focused_index, draw_panel=panel)


def picture(s, width, height, now, nav=None):
    """Draw the team with the dashboard's current rendering entry points."""
    wide = width >= WIDE
    full = not nav or nav.layout == "C"
    left = width * 3 // 5 if full and wide else width
    lead = lead_part(s, now)

    def heading():
        if nav and nav.layout == "A" and not lead[4] and width >= 80:
            badge = f" {lead[0]} {lead[1]} "
            return header(s, now, width - cells(badge)) + [(badge, lead[2])]
        return header(s, now, width)

    primary = [members_part(s, now, left), tasks_part(s, now, left)]
    side = [timers_part(s, now), machines_part(s), typed_part(s), plugins_part(s, now)]
    return dashboard_layout.picture(
        lead, primary, side, width, height, nav, wide=wide, full=full, frame=wide and height >= TALL,
        header=heading, footer=lambda: navigation_footer(nav, width, height, now),
        draw_panel=panel, draw_column=column, allocate=share, locate_focus=focused_index,
    )


def painted(lines):
    return dashboard_layout.painted(lines, colours=COLOURS)


# --- the window
def member_window(key, switch=False):
    """Resolve the selected ID on demand, using a read-only copy of the team's pins."""
    try:
        source = _configured()
        cfg = source.team()
        with copied() as db:
            if isinstance(key, tuple):
                pane = cfg["meta"].get("lead_panes", {}).get(key[1]) if key[1] in cfg["meta"]["lead"] else None
                numbered = True
            else:
                placement = source.placed(cfg, db)
                pane = placement["members"].get(key, {}).get("pane")
                numbered = key in placement["numbered"]
            server = read(db, "tmux")
            if not pane or (numbered and (not server or window.server(cfg) != server)):
                return None
        if switch:
            return window.select_window(cfg, pane)
        location = window.tmux(cfg, "display-message", "-p", "-t", pane,
                               "#{pane_dead} #{session_name}:#{window_index} #{window_name} #{pane_id}")
        if location and location.startswith("0 ") and location.rstrip().endswith(" " + pane):
            return location[2:]
    except (No, DatabaseError, OSError, subprocess.SubprocessError):
        return None


class Screen:
    """The last good data and the faults. A fault is shown, and written to loop.log once."""
    def __init__(self, logs):
        self.nav = Navigation()
        self.logs, self.data, self.read, self.unread, self.fault = logs, None, 0, "", ""

    def keys(self, data):
        before = self.nav.popup
        quit_now = self.nav.keys(data, lambda key: member_window(key, switch=True))
        row = self.nav.popup
        if row and row is not before and self.nav.pane == "Members":
            location = (member_window(row.key) or "").strip() or "unavailable"
            self.nav.popup = Row(row, row.key, row.title, "tmux   " + location, *row.details)
        return quit_now

    def lines(self, width, height):
        now = time.time()
        if not 0 <= now - self.read < READ_EVERY:
            self.read, self.unread = now, ""
            try:
                self.data = snapshot()
            except Exception as e:
                self.unread = f"{type(e).__name__}: {e}"
        fault = self.unread
        out = []
        if self.data:
            try:
                out = picture(self.data, width, height, now, self.nav)
            except Exception as e:
                fault = f"{type(e).__name__}: {e}"
        if fault and fault != self.fault and self.logs:
            try:
                _configured().log(now, f"DASHBOARD {fault}")
            except (OSError, No):
                pass
        self.fault = fault
        out = out or [line([], width)] * height
        return ([line([(f"💥 the dashboard: {fault}", "alarm")], width)] + out[1:])[:height] if fault else out


def watch():
    """`aem dash`: until q. Beside a loop its input is a pipe, and it ends when the loop does."""
    os.environ["ENG_DIR"] = folder()
    _configured().team()
    if not sys.stdout.isatty():
        return plain(picture(snapshot(), *shutil.get_terminal_size(), time.time()))
    own = sys.stdin.isatty()
    screen = Screen(logs=not own)
    # The embedded dashboard also watches stdin for EOF when the loop exits.
    keys = sys.stdin.fileno() if own else int(os.environ.pop("ENG_DASH_KEYS", "-1"))
    inputs = [sys.stdin.fileno()] if keys < 0 or own else [sys.stdin.fileno(), keys]
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    try:
        with window.dashboard_title(sys.stdout), keys_quiet(sys.stdin if own else sys.stdout):
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
            before = None
            while True:
                size = os.get_terminal_size(sys.stdout.fileno())
                if (size, int(time.time())) != before:
                    if not before or before[0] != size:
                        sys.stdout.write("\x1b[2J")
                    before = size, int(time.time())
                    sys.stdout.write(painted(screen.lines(*size)))
                    sys.stdout.flush()
                for fd in select.select(inputs, [], [], 0.1)[0]:
                    data = os.read(fd, 4096)
                    if not data:
                        return None
                    if fd != keys:
                        continue
                    data = _complete_keys(fd, data)
                    if not data or (screen.keys(data) and own):
                        return None
                    before = None
    except (KeyboardInterrupt, OSError):            # OSError: the window is closed
        return None
    finally:
        # Restore keyboard input before handing the screen back.
        try:
            sys.stdout.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        except OSError:
            pass


def _complete_keys(fd, data):
    """Read the rest of a terminal key sequence split across reads."""
    while re.search(rb"\x1b(?:(?:\[|O)[0-9;]*)?$", data) and select.select([fd], [], [], 0.05)[0]:
        more = os.read(fd, 64)
        if not more:
            return b""
        data += more
    return data


@contextmanager
def keys_quiet(tty):
    """Keys come at once and aren't shown. The terminal is as before at the end."""
    fd = tty.fileno()
    before = termios.tcgetattr(fd)
    now = termios.tcgetattr(fd)
    now[3] &= ~(termios.ECHO | termios.ICANON)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, now)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)


@contextmanager
def beside():
    """The dashboard in the window of a loop, for as long as the loop runs. Only in a real terminal."""
    p, keys = None, -1
    if sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
        try:
            d = folder()
            keys = os.dup(sys.stdin.fileno()) if sys.stdin.isatty() else -1
            with open(os.path.join(d, "loop.log"), "a") as log:
                p = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "eng.py"), "dash", "--dir", d],
                                     stdin=subprocess.PIPE, stderr=log, pass_fds=(keys,) if keys >= 0 else (),
                                     env={**os.environ, "ENG_DASH_KEYS": str(keys)})
        except (OSError, No, subprocess.SubprocessError) as e:
            print("no dashboard:", e, flush=True)
        finally:
            if keys >= 0:
                os.close(keys)
    try:
        yield
    finally:
        if p:
            p.stdin.close()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
