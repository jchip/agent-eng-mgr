"""The dashboard: a full screen picture of the team that redraws itself. It only reads, but for chat actions.
`aem run` starts it as a program of its own, so that nothing here can slow or stop the loop."""
import os, re, select, shutil, signal, subprocess, sys, termios, time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Callable
from domain.errors import No
from domain.machine import holder_label
from domain.team import called
from engine import chat_dashboard, job_progress, remote_hub
from engine.lead_items import open_items
from store.dashboard import done_since
from store.db import DatabaseError, folder, snapshot_db, transaction
from store.notices import typed_history
from store.state import SERVER_PIN, read
from store.timed import TimedRepo
from views import adapter, chat, dashboard_layout, dashboard_parts, jobs
from views.cells import ago, cells, clean, cut, line
from views.dashboard_layout import COLOURS, MODES, TALL, WIDE, focused_index, navigation_footer, panel, plain, share
from views.dashboard_parts import GROUPS, STATES, TYPED, group, lead_part, lead_rows, typed_part
from views.navigation import POPUP_HELP, Navigation, Row, Rows, has_window
from views.plugins import plugins_part
from views.timed import dashboard_item
from views.timers import stamp, timers_part
from views.usage import usage_part

import window

READ_EVERY = 2          # seconds between two looks at the data. The clocks move every second


@dataclass(frozen=True)
class DashboardSource:
    team: Callable
    status: Callable
    placed: Callable
    log: Callable
    hm: Callable
    quota: Callable
    cadence: Callable
    chat: Callable = None
    refresh_failed: Callable = lambda db: {}


_source = None

def bind(source):
    global _source
    _source = source

def _configured():
    if _source is None:
        raise No("the dashboard needs AEM startup")
    return _source

def copied():
    return snapshot_db(folder(), _configured().team().get("machines_db"))

def snapshot():
    source = _configured()
    cfg, day = source.team(), time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
    with copied() as db:
        s = source.status(lambda: nullcontext(db))
        for key in ("untils", "deferred", "reservations", "job_watch", "job_answers", "job_process"):
            s[key] = read(db, key) or {}
        s["timed"] = [dashboard_item(r) for r in TimedRepo(db).items(active=True)]
        s["jobs"] = TimedRepo(db).jobs(s["job_watch"])
        s["checks"] = cfg.get("checks", [])
        s["check_state"] = read(db, "checks") or {}
        s["machine_plugins"] = cfg.get("machine_plugins", [])
        s["machine_plugin_state"] = read(db, "machine_plugins") or {}
        s["done"] = done_since(db, day)
        s["typed"] = typed_history(db)
        s["token_use"], s["lead_wakes"] = read(db, "token_use"), read(db, "lead_wakes")
        s["lead"], s["refresh_failed"] = open_items(db, s["tasks"]), source.refresh_failed(db)
        s["adapters"] = adapter.facts(cfg, remote_hub.load(db) if cfg.get("remotes") else {})
    s["folder"] = folder()
    s["terminal"] = window.terminal_name(cfg)
    s["called"] = {w: called(cfg, w) for w in cfg["members"]}
    s["context"] = {w: m.get("context") for w, m in cfg["members"].items()}
    s["job_progress"] = {j["last"]["token"]: job_progress.read(j["last"]["log"])
                         for j in s["jobs"] if j["last"].get("token") and j["last"].get("log")}
    return s

def chat_source():
    source = _configured()

    @contextmanager
    def write():
        with transaction(folder(), source.team().get("machines_db"), 2) as db:
            yield db
    return chat_dashboard.Source(source.chat, source.team, copied, write)

def members_part(s, now, width, *, frame=False):
    return dashboard_parts.members_part(s, now, width, quota=_configured().quota(), lead_rows=lead_rows, frame=frame)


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
    if nav and nav.layout == "D":
        return chat.picture(nav.chat, width, height)
    if nav and nav.view:
        return nav.view.lines(s, width, height, now)
    wide = width >= WIDE
    full = not nav or nav.layout == "C"
    left = width * 3 // 5 if full and wide else width
    lead = lead_part(s, now)

    def heading():
        badges = []
        if nav and nav.layout == "A":
            if not lead[4] and width >= 80:
                badges.append((f" {lead[0]} {lead[1]} ", lead[2]))
            if summary := chat.badge(nav.chat.data, width):
                badges.append((summary, "head"))
        return header(s, now, width - sum(cells(text) for text, _ in badges)) + badges

    frame = wide and height >= TALL
    primary = [members_part(s, now, left, frame=frame), tasks_part(s, now, left)]
    side = [timers_part(s, now), machines_part(s), typed_part(s), plugins_part(s, now)]
    if (jobs_p := jobs.jobs_part(s, now, width - left - 1 if wide else width))[4] or (nav and nav.pane == "Jobs"):
        side.append(jobs_p)
    if (usage := usage_part(s, now))[4]:
        side.append(usage)
    adapter.add(side, s, now, nav)
    return dashboard_layout.picture(
        lead, primary, side, width, height, nav, wide=wide, full=full, frame=frame,
        header=heading, footer=lambda: navigation_footer(nav, width, height, now),
        draw_panel=panel, draw_column=column, allocate=share, locate_focus=focused_index,
    )


def painted(lines, *, clear=False, previous=()):
    return dashboard_layout.painted(lines, colours=COLOURS, clear=clear, previous=previous)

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
                if remote_hub.owner(cfg.get("remotes", {}), key):
                    return None
                placement = source.placed(cfg, db)
                pane = placement["members"].get(key, {}).get("pane")
                numbered = key in placement["numbered"]
            server = read(db, SERVER_PIN)
            if not pane or (numbered and (not server or window.server(cfg) != server)):
                return None
        if switch:
            return window.select_window(cfg, pane)
        return window.location(cfg, pane)
    except (No, DatabaseError, OSError, subprocess.SubprocessError):
        return None

class Screen:
    """The last good data and the faults. A fault is shown, and written to loop.log once."""
    def __init__(self, logs):
        self.nav = Navigation()
        self.logs, self.data, self.read, self.unread, self.fault = logs, None, 0, "", ""
        self.marks = False

    def paste_mode(self):
        """While chat is shown the terminal marks a paste, so that its text isn't taken for keys."""
        if self.marks == (self.nav.layout == "D"):
            return ""
        self.marks = not self.marks
        return "\x1b[?2004h" if self.marks else "\x1b[?2004l"

    def keys(self, data):
        before, layout = self.nav.popup, self.nav.layout
        quit_now = self.nav.keys(data, lambda key: member_window(key, switch=True))
        chat_dashboard.perform(self.nav.chat, chat_source)
        if self.nav.chat.dirty or self.nav.layout != layout and self.nav.layout in ("A", "D"):
            self.read, self.nav.chat.dirty = 0, False
        row = self.nav.popup
        if row and row is not before and self.nav.pane == "Members" and has_window(row.key):
            location = (member_window(row.key) or "").strip() or "unavailable"
            terminal = (self.data or {}).get("terminal", "terminal")
            self.nav.popup = Row(row, row.key, row.title, terminal + "   " + location, *row.details)
        return quit_now

    def lines(self, width, height):
        now = time.time()
        if not 0 <= now - self.read < READ_EVERY:
            self.read, self.unread = now, ""
            try:
                self.data = snapshot()
            except Exception as e:
                self.unread = f"{type(e).__name__}: {e}"
            if self.nav.layout in ("A", "D"):
                chat_dashboard.refresh(self.nav.chat, chat_source)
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


def watch(connector=None, serve=None):
    """`aem dash`: until q. Beside a loop its input is a pipe, and it ends when the loop does."""
    if connector is not None:
        from cli.remote_dashboard import watch as watch_connector
        return watch_connector(connector, watch_screen, serve)
    os.environ["ENG_DIR"] = folder()
    cfg = _configured().team()
    if not sys.stdout.isatty():
        return plain(picture(snapshot(), *shutil.get_terminal_size(), time.time()))
    own = sys.stdin.isatty()
    screen = Screen(logs=not own)
    keys = sys.stdin.fileno() if own else int(os.environ.pop("ENG_DASH_KEYS", "-1"))
    return watch_screen(screen, window.team_dashboard_title(cfg, sys.stdout), own, keys)

def watch_screen(screen, title, own, keys, *, done=lambda: False):
    inputs = [sys.stdin.fileno()] if keys < 0 or own else [sys.stdin.fileno(), keys]
    handlers = {sig: signal.signal(sig, lambda *_: sys.exit(0)) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with title, keys_quiet(sys.stdin if own else sys.stdout):
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
            last_size = last_second = None
            previous, next_draw = (), 0
            while not done():
                size = os.get_terminal_size(sys.stdout.fileno())
                second, now = int(time.time()), time.monotonic()
                pending = size != last_size or second != last_second
                if pending and now >= next_draw:
                    lines = screen.lines(*size)
                    frame = screen.paste_mode() + painted(lines, clear=size != last_size, previous=previous)
                    if frame:
                        sys.stdout.write(frame)
                        sys.stdout.flush()
                    last_size, last_second, previous = size, second, lines
                    next_draw = now + 1 / 30
                    pending = False
                changed = _drain(screen, inputs, keys, own, next_draw - now if pending else 0.1)
                if changed is None:
                    return None
                if changed:
                    last_second = None
    except (KeyboardInterrupt, OSError, termios.error):            # the window may have closed
        return None
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        try:
            sys.stdout.write(("\x1b[?2004l" if screen.marks else "") + "\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        except OSError:
            pass

def _drain(screen, inputs, keys, own, timeout):
    """Process queued input in order. None ends the dashboard on EOF or an explicit quit."""
    changed = False
    while ready := select.select(inputs, [], [], timeout)[0]:
        timeout = 0
        for fd in ready:
            data = os.read(fd, 4096)
            if not data:
                return None
            if fd == keys:
                data = _complete_keys(fd, data)
                if not data or (screen.keys(data) and own):
                    return None
                changed = True
    return changed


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
