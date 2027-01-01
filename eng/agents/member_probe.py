"""Member agent selection and state observations."""

import subprocess
from functools import partial

from agents.adapters import adapter
from agents.agy_snapshot import with_context
from domain.assistants import member


def is_agy(m):
    return member(m).name == "agy"


def external(m):
    return member(m).external or bool(m.get("state") or m.get("remote"))


def _pane_state(name, tmux, /, cfg, pane, **more):
    return adapter(name).probe(tmux, cfg, pane, **more)


def agy_state(tmux, /, cfg, pane, *, folder=None, **more):
    """`folder` returns the team folder. Without one the reading has no context use."""
    probe = partial(_pane_state, "agy", **more)
    return with_context(probe, tmux, cfg, pane, folder) if folder else probe(tmux, cfg, pane)


def codex_state(tmux, /, cfg, pane, *, folder=None, **more):
    probe = partial(adapter("codex").probe, **more)
    return probe(tmux, cfg, pane, folder=folder) if folder else probe(tmux, cfg, pane)


def look(io, team, asked, /, m, seat):
    try:
        if "remote" in m:
            return dict(m["remote"])
        return adapter(m.get("agent")).member(io, team, asked, m, seat)
    except Exception:                                   # files of another program, in any shape: it hides nobody else
        return dict(state="unreadable", since=None, used=0)


def output(command, timeout):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=True).stdout


def asked(command, run=output):
    """Read STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT [MODEL]. A ? means unknown."""
    try:
        words = run(command, 20).split(None, 3)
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
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return dict(state="unreadable", since=None, used=0)
