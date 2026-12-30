"""Member agent selection and state observations."""

import os
import subprocess

from agents import agy, codex


def is_codex(m):
    return m.get("agent") == "codex"


def is_agy(m):
    return m.get("agent") == "agy"


def external(m):
    return is_codex(m) or is_agy(m) or bool(m.get("state"))


def agy_state(tmux, /, cfg, pane):
    """Observe only a live foreground agy in the selected pane."""
    if not pane:
        return dict(state="gone")
    try:
        where = tmux(cfg, "display-message", "-p", "-t", pane,
                     "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_current_command}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead, command = where.split()
        if int(dead):
            return dict(state="gone")
        if int(mode) or os.path.basename(command) != "agy":
            return dict(state="unreadable")
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        return agy.observe(text, int(y), int(x), int(mode))
    except (ImportError, ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def codex_state(tmux, /, cfg, pane):
    """Read the marked pane on this team's server. Never infer tokens or quota from a percentage."""
    if not pane:
        return dict(state="gone")
    try:
        where = tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead = map(int, where.split())
        if dead:
            return dict(state="gone")
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        return codex.observe(text, y, x, mode)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def look(team, asked, agy_state, codex_state, claude, /, m, seat):
    try:
        if is_agy(m):
            seen = asked(m["state"]) if m.get("state") else None
            observed = agy_state(team(), m.get("pane"))
            if seen is not None:
                if seen["state"] == "idle" and observed["state"] != "idle":
                    seen["state"] = observed["state"]
                if seen.get("model") and seen["model"] != observed.get("model"):
                    return seen  # The footer's effort belongs to a different model.
                return {**seen, **{k: observed[k] for k in ("model", "effort") if k in observed}}
            return dict(since=None, used=0, **observed)
        if m.get("state"):
            return asked(m["state"])
        if is_codex(m):
            return dict(since=None, used=0, **codex_state(team(), m.get("pane")))
        return claude(m["pane"], seat) if m.get("pane") else None
    except Exception:                                   # files of another program, in any shape: it hides nobody else
        return dict(state="unreadable", since=None, used=0)


def asked(command):
    """Read STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT [MODEL]. A ? means unknown."""
    try:
        words = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout.split(None, 3)
        number = lambda n: None if words[n] == "?" else float(words[n])
        context = number(1)
        seen = dict(state=words[0], since=None, used=int(context or 0), quota=number(2))
        if context is None:
            seen["context_unknown"] = True
        if len(words) == 4:
            model = "".join(c if c.isprintable() else " " for c in words[3]).strip()
            if model and model != "?":
                seen.update(model=model, model_source="state")
        return seen
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return dict(state="unreadable", since=None, used=0)
