"""Launch trusted interactive programs directly in tmux. A pane number alone grants no ownership."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import time

from agents.adapters import ProbeIO, adapter
from agents.claude_probe import process_started
from agents.codex_input import _executable
from domain.errors import No
from domain.team import called
from domain.values import ActionKind, FixedLine, PLAIN
from store.db import folder
import loop
import window


PROGRAM = str(Path(__file__).resolve().with_name("eng.py"))
LOOP = ":loop"
FORM = "#{pid} #{start_time} #{session_id} #{window_id} #{pane_id} #{pane_pid} #{pane_dead} #{session_name}"


def command(cfg, who):
    from domain.model_roles import configured_model

    meta, member = cfg["meta"], cfg["members"].get(who)
    if not PLAIN.fullmatch(who) or not PLAIN.fullmatch(called(cfg, who)):
        raise No("invalid assistant id")
    if member:
        if not member.get("agent") and any(member.get(k) for k in ("state", "send", "restart")):
            raise No(f"{who}: custom assistants have no launch adapter")
        agent, prompt = member.get("agent"), None
    elif who in meta["lead"]:
        agent = meta.get("lead_agents", {}).get(who)
        prompt = FixedLine(ActionKind.WAKE_LEAD, who, program=PROGRAM, folder=folder())
    else:
        raise No(f"unknown assistant {who}")
    build = adapter(agent).launch
    if not callable(build):
        raise No(f"{who}: no launch adapter")
    args = build(called(cfg, who), configured_model(cfg, who), prompt)
    path = shutil.which(args[0])
    if not path:
        raise No(f"{who}: cannot find {args[0]} on PATH")
    return [os.path.abspath(path), *args[1:]]


def records():
    try:
        data = json.loads(Path(folder(), "launch.json").read_text())
        if (data["folder"] == folder() and isinstance(data["panes"], dict)
                and all(isinstance(item, dict) for item in data["panes"].values())):
            return data
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, KeyError):
        pass
    raise No("cannot verify ownership in launch.json")


def session_name(cfg):
    return "aem-" + re.sub("[^a-zA-Z0-9_-]", "-", cfg["meta"]["project"])[:60]


def panes(cfg):
    listed = window.tmux(cfg, "list-panes", "-a", "-F", FORM)
    return [line.split(" ", 7) for line in (listed or "").splitlines()]


def session_record(cfg, row):
    return dict(folder=folder(), server=cfg["meta"].get("tmux"), session=row[:3],
                project=cfg["meta"]["project"], name=row[7], panes={})


def same_session(cfg, state, row):
    return (row[:3] == state.get("session") and row[7] == state.get("name")
            and state.get("server") == cfg["meta"].get("tmux"))


def identity(row):
    pid = int(row[5])
    birth = process_started(pid)
    if birth and row[6] == "0":
        try:
            image = _executable(pid)
        except OSError:
            return None
        if os.path.basename(image) not in ("env", "tmux"):
            return dict(window=row[3], pane=row[4], pid=pid, birth=birth, image=image)


def verified(cfg, state, who, pane, rows):
    record = state.get("panes", {}).get(who)
    matches = [row for row in rows if row[4] == pane]
    return bool(record and len(matches) == 1 and same_session(cfg, state, matches[0])
                and identity(matches[0]) == record)


def owned(cfg, who, pane):
    """Verify the live pane process even after the caller or tmux has restarted."""
    try:
        return verified(cfg, records(), who, pane, panes(cfg))
    except (No, OSError, ValueError):
        return False


def stop_owned(cfg, who, pane):
    """The caller fences assignments. Check live idle and the exact process again before TERM."""
    member = cfg["members"].get(who)
    if not member or member.get("pane") != pane or not owned(cfg, who, pane):
        return False
    tool = adapter(member.get("agent"))
    seen = tool.observe(ProbeIO(window.tmux, loop.claude), cfg, pane, window.seats(cfg))
    if not seen or seen.get("state") != "idle":
        return False
    if not tool.profile.external and window.input_line(cfg, pane) != "":
        return False
    state = records()
    if not verified(cfg, state, who, pane, panes(cfg)):
        return False
    record = state["panes"][who]
    try:
        os.kill(record["pid"], signal.SIGTERM)
    except OSError:
        return False
    for _ in range(40):
        if process_started(record["pid"]) != record["birth"]:
            return True
        time.sleep(.05)
    return False


def launch(cfg, who, session):
    """Add a member or lead to an existing start session. The caller holds the team write lock."""
    if not isinstance(session, str) or not re.fullmatch(r"\$[0-9]+", session):
        raise No("expected a tmux session id")
    return _spawn(cfg, who, session, command(cfg, who))


def _spawn(cfg, who, session, args, initial=None):
    state = records() or initial or {}
    name = state.get("name", session_name(cfg)) if session else session_name(cfg)
    if session is None:
        create = ["new-session", "-s", name, "-e", "ENG_MEMBER="]
    else:
        rows = panes(cfg)
        if not any(row[2] == session and same_session(cfg, state, row) for row in rows):
            raise No("cannot verify team session ownership")
        prior = state["panes"].get(who, {}).get("pane")
        if any(row[4] == prior and row[6] == "0" for row in rows):
            raise No(f"{who} already has a live pane")
        create = ["new-window", "-t", session + ":"]
    repo = os.path.abspath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    title = "loop" if who == LOOP else called(cfg, who)
    marker = who if who in cfg["members"] else ""
    # tmux treats a single argument as shell source. Always supply a program and arguments.
    argv = [*create, "-d", "-P", "-F", FORM, "-n", title, "-c", repo,
            "-e", "ENG_DIR=" + folder(), "--", "/usr/bin/env", "ENG_MEMBER=" + marker, *args]
    if not os.path.isdir(repo) or "#" in repo or any(";" in word or "\0" in word for word in argv):
        raise No("invalid project directory or launch arguments")
    result = window.tmux(cfg, *argv)
    if not result:
        raise No(f"cannot start {title} in {name}, check tmux and session ownership")
    row = result.rstrip("\n").split(" ", 7)
    if session is None:
        state = session_record(cfg, row)
    record = None
    for _ in range(10):  # A launcher may exec more than once before the assistant is running.
        current = identity(row)
        if current and current == record:
            break
        record = current
        time.sleep(.15)
    else:
        raise No(f"{title} did not start")
    if not same_session(cfg, state, row):
        raise No(f"cannot verify startup of {title}")
    state["panes"][who] = record
    path = Path(folder(), "launch.json")
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(state))
    temp.replace(path)
    return row[4]
