"""The connector's bounded local display data and verified terminal targets."""
from collections import Counter
import json
import os
import re
import stat
import subprocess
import time

from domain import remote
from domain.errors import No
from domain.terminal import selection
from domain.values import PANE, PLAIN
from . import claude_probe, terminal, terminal_windows

FILE = "dashboard.json"
VERSION = 1
STALE = 30
DEADLINES = ("timer_end", "last_timer_end")
LAST = 253402214400    # the last day of year 9999 in every time zone
STATES = ("connecting", "connected", "disconnected", "stopped")
ASSISTANTS = ("claude", "codex", "agy")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+ -]{0,79}")
EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 -]{0,19}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,159}")
TEAM = re.compile(r"\w[\w .-]{0,79}")


def label(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def positive(value):
    return type(value) is int and 0 < value < 2**63


def before(value, now):
    return type(value) in (float, int) and 0 < value <= now


def fresh(data, now):
    return before(data.get("updated"), now) and now - data["updated"] <= STALE


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (path.name == FILE and info.st_mode & 0o077):
            return {}
        text = stream.read(remote.LIMIT)
        return json.loads(text) if len(text) < remote.LIMIT else {}


def read(root):
    try:
        data = _read(root / FILE)
        return data if isinstance(data, dict) and type(data.get("version")) is int and data["version"] == VERSION else {}
    except (OSError, ValueError, RecursionError):
        return {}


def member(seen):
    """Only these fields are viewable. In particular, no session or protocol contents."""
    row = {
        "assistant": seen.get("assistant") if seen.get("assistant") in ASSISTANTS else None,
        "state": seen.get("state") if seen.get("state") in remote.STATES else "unreadable",
        "model": label(seen.get("model"), MODEL),
        "effort": label(seen.get("effort"), EFFORT),
        "used": seen.get("used") if positive(seen.get("used")) else None,
        "percent": seen.get("percent") if type(seen.get("percent")) is int and 0 <= seen["percent"] <= 100 else None,
        "pending": seen.get("pending") is True,
        "delivery": seen.get("delivery") if seen.get("delivery") in ("pending", "uncertain") else None,
        "pid": seen.get("pid") if positive(seen.get("pid")) and seen["pid"] < 2**31 else None,
        "terminal": seen.get("terminal") if seen.get("terminal") in ("tmux", "zellij") else None,
        "pane": label(seen.get("pane"), PANE),
    }
    if row["state"] not in ("gone", "unreadable"):
        now = time.time()
        row.update((name, seen[name]) for name in DEADLINES
                   if type(seen.get(name)) in (int, float) and now < seen[name] <= LAST)
        if name := label(seen.get("session_name"), PLAIN):
            row["session_name"] = name
    elif row["state"] == "unreadable" and (name := label(seen.get("last_session_name"), PLAIN)):
        row["last_session_name"] = name
    return row


def names(members):
    """{member: the name of its session}. Only names that stand for one member: not two alike, and none that is another's ID.
    The others keep their ID. It is for display: selection, jumps and commands always use the ID.
    Current names go first, so a name from the reading before never takes one away."""
    taken, shown = Counter(who.casefold() for who in members), {}
    for key in ("session_name", "last_session_name"):
        found = {who: row[key] for who, row in members.items() if row.get(key)}
        taken.update(name.casefold() for who, name in found.items() if name.casefold() != who.casefold())
        shown.update((who, name) for who, name in found.items() if name != who and taken[name.casefold()] == 1)
    return shown


class Snapshot:
    def __init__(self, cfg, write, previous=None):
        self.write, self.rows, self.last = write, {}, None
        self.named = {}         # {member: (driver, its process, name)} of the reading just before
        self.team, self.host = label(cfg["team"], TEAM), label(cfg["host"], HOST)
        self.connector = cfg.get("connector")
        self.state, self.contact = "disconnected", None
        if (previous and (previous.get("team"), previous.get("host"), previous.get("connector"))
                == (self.team, self.host, self.connector) and before(previous.get("contact"), time.time())):
            self.contact = previous["contact"]

    def observe(self, who, driver, seen):
        profile = getattr(getattr(driver, "adapter", None), "profile", None)
        row = member({**seen, "assistant": getattr(profile, "name", getattr(driver, "agent", None)),
                      "pid": getattr(driver, "pid", None)})
        pane, pin, cfg = label(getattr(driver, "pane", None), PANE), getattr(driver, "server", None), getattr(driver, "cfg", None)
        birth = getattr(driver, "birth", None)
        if pane and pin and birth and cfg and row["state"] not in ("gone", "unreadable"):
            try:
                row.update(pane=pane, terminal=selection(cfg)[0], pin=list(pin), birth=list(birth))
            except (No, TypeError, ValueError):
                pass
        before = self.named.pop(who, None)
        if name := row.get("session_name"):
            self.named[who] = driver, (row["pid"], birth), name
        elif row["state"] == "unreadable" and before and before[0] is driver and before[1] == (row["pid"], birth):
            row["last_session_name"] = before[2]        # one missed reading keeps the label, and nothing else
        self.rows[who] = row

    def publish(self, members, delivering=None):
        now = time.time()
        rows = {}
        for who, row in self.rows.items():
            entry = members.get(who, {})
            actions = entry.get("actions", {})
            latest = next(reversed(actions.values()), (None, ""))[0]
            delivery = "pending" if who == delivering else "uncertain" if latest == remote.UNCERTAIN else None
            rows[who] = dict(row, delivery=delivery, pending=bool(entry.get("open")))
        data = dict(version=VERSION, team=self.team, host=self.host, connector=self.connector,
                    state=self.state, contact=self.contact, members=rows)
        if self.last and self.last[0] == data and before(self.last[1], now) and now - self.last[1] < 2:
            return
        try:
            self.write(dict(data, updated=now))
        except (OSError, No):
            return                 # this optional display cannot interrupt the connector
        self.last = data, now


def target(root, who, row):
    """A locally configured, still pinned pane in the viewing terminal session."""
    safe = member(row)
    if not safe["pane"] or not safe["pid"] or not safe["terminal"] or not row.get("pin") or not row.get("birth"):
        return None
    try:
        item = _read(root / "members.json").get(who)
        if not isinstance(item, dict) or (item.get("pane"), item.get("pid")) != (safe["pane"], safe["pid"]):
            return None
        cfg = {"meta": {"terminal": item["terminal"]}}
        if selection(cfg)[0] != safe["terminal"]:
            return None
        driver = terminal.backend(cfg)
        if (not callable(getattr(driver, "focus", None)) or list(driver.server() or ()) != row["pin"]
                or claude_probe.process_started(safe["pid"]) != row["birth"]):
            return None
        current = getattr(driver, "current_pane", lambda: terminal.current_pane(cfg))()
        sessions = {r["pane_id"]: r["session_id"] for r in driver.panes() if r["pane_dead"] == "0"}
        if not current or current not in sessions or sessions.get(safe["pane"]) != sessions[current]:
            return None
        ops = terminal_windows.operations(cfg, terminal_windows.legacy_command)
        if (ops.seats()(safe["pid"], same_terminal=True)[0] == safe["pane"] and list(driver.server() or ()) == row["pin"]
                and claude_probe.process_started(safe["pid"]) == row["birth"]):
            return driver, safe["pane"]
    except (No, OSError, ValueError, RecursionError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return None
