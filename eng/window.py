"""Window operations for the team's configured terminal."""
import os
import subprocess

from agents import terminal_windows
from agents.pane_timer import timer_reading
from agents.terminal_windows import PROMPT, RULE, carriers, strip_dim
from engine import embedded_runtime


tmux = terminal_windows.legacy_command       # callers and tests know these two names
dashboard_title = terminal_windows.legacy_title


def run(cfg, *words):
    """Resolve the legacy runner at call time so existing injections still apply."""
    return tmux(cfg, *words)


def operations(cfg):
    return terminal_windows.operations(cfg, run)


def server(cfg):
    return operations(cfg).server()


def client_activity(cfg):
    """Return verified client timestamps, or None when the terminal cannot supply them."""
    observe = getattr(operations(cfg), "client_activity", None)
    return observe() if observe else None


def select_window(cfg, pane):
    return operations(cfg).focus(pane)


def location(cfg, pane):
    return operations(cfg).location(pane)


def terminal_name(cfg):
    return terminal_windows.name(cfg)


def team_dashboard_title(cfg, tty):
    return terminal_windows.dashboard_title(cfg, tty, dashboard_title)


def seats(cfg):
    return operations(cfg).seats()


def title(cfg, *, pin):
    """Give member windows the names of their assigned members."""
    embedded_runtime.lifecycle().labels(operations(cfg), cfg, pin)


def wanted(cfg):
    """({member: (window, session, number)} where the number isn't the one that "window" says, all windows by pane)"""
    at = operations(cfg).windows()
    want = {}
    for who, m in cfg["members"].items():
        if "window" in m:
            w, s, i, _ = at.get(m.get("pane"), (None, None, None, None))
            if i != m["window"]:
                want[who] = (w, s, m["window"])
    return want, at


def moves(cfg):
    """([(window, session, number)] to move, why it can't be done)"""
    (want, at), wrong = wanted(cfg), []
    goes, has = {w: n for w, s, n in want.values()}, {(s, i): w for w, s, i, a in at.values()}
    for who, (w, s, n) in want.items():
        name, other = cfg["members"][who]["name"], has.get((s, n))
        if not w:
            wrong.append(f"{name}: " + (cfg.get("lost", {}).get(who) or f"its pane {cfg['members'][who].get('pane')} isn't there"))
        elif goes[w] != n:
            wrong.append(f"{name}: it shares its window with another member, and they want two numbers")
        elif other and other not in goes:
            wrong.append(f"{name}: window {n} is taken by another window")
        elif [x for x in want if x != who and want[x][1:] == (s, n) and want[x][0] != w]:
            wrong.append(f"{name}: two members want window {n}")
    todo = sorted(set(want.values()), key=str)
    return todo, wrong or (operations(cfg).move_issues(todo) if todo else [])


def move(cfg, todo):
    if todo:
        operations(cfg).move(todo)


def input_line(cfg, pane, prompt=PROMPT):
    return operations(cfg).input_line(pane, prompt)


def type_line(cfg, pane, text, before_enter=None, prompt=PROMPT):
    return operations(cfg).type_line(pane, text, before_enter, prompt, lambda: input_line(cfg, pane, prompt))


def parse_timer_line(text, now=None):
    """The estimated deadline of a running timer below the last prompt, if present."""
    reading = timer_reading(text, now)
    return reading and reading[0]


def screen_timer(cfg, pane, now=None, *, details=False):
    """The current deadline, or the full reading to distinguish absence from failed capture."""
    if not pane:
        return None
    text = operations(cfg).capture(pane)
    return timer_reading(text, now) if details else parse_timer_line(text, now)
