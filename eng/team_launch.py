"""Launch trusted interactive programs directly in tmux. A pane number alone grants no ownership."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

from agents.adapters import ProbeIO, adapter
from agents.claude_probe import process_started
from agents.codex_input import _executable
from domain.assistants import member as assistant
from domain.errors import No
from domain.team import called
from domain.values import ActionKind, FixedLine, PLAIN
from store.db import folder
import loop
import window


PROGRAM = str(Path(__file__).resolve().with_name("eng.py"))
LOOP = ":loop"
FORM = "#{pid} #{start_time} #{session_id} #{window_id} #{pane_id} #{pane_pid} #{pane_dead} #{session_name}"


def interpreter():
    """This Python as arguments of /usr/bin/env, without a launcher that execs another image while startup looks.
    A macOS framework Python does that. Its launcher sets this variable too, so a virtual environment stays in use."""
    try:
        image = _executable(os.getpid())
    except OSError:
        image = ""
    if sys.platform == "darwin" and image.endswith("/Python.app/Contents/MacOS/Python"):
        return ["__PYVENV_LAUNCHER__=" + sys.executable, image]
    return [sys.executable]


def command(cfg, who):
    from domain.model_roles import MODEL_ID, blocked, configured_model

    meta, member = cfg["meta"], cfg["members"].get(who)
    if not PLAIN.fullmatch(who) or not PLAIN.fullmatch(called(cfg, who)):
        raise No("invalid assistant id")
    if member:
        if not assistant(member).external and any(member.get(k) for k in ("state", "send", "restart")):
            raise No(f"{who}: custom assistants have no launch adapter")
        agent, prompt = member.get("agent"), None
    elif who in meta["lead"]:
        agent = meta.get("lead_agents", {}).get(who)
        prompt = FixedLine(ActionKind.WAKE_LEAD, who, program=PROGRAM, folder=folder())
    else:
        raise No(f"unknown assistant {who}")
    tool = adapter(agent)
    build = tool.launch
    if not callable(build):
        raise No(f"{who}: no launch adapter")
    model = configured_model(cfg, who)
    if member and "model" in member and not member["model"]:
        raise No(f"{who}: empty model")
    if model is not None and (not isinstance(model, str) or not MODEL_ID.fullmatch(model) or blocked(model)):
        raise No(f"{who}: invalid or reserved model")
    args = build(called(cfg, who), model, prompt)
    if tool.launch_overrides:
        args[1:1] = tool.launch_overrides(Path(folder(), "status", who + ".json"))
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
            and state.get("server") == cfg["meta"].get("tmux") and state.get("project") == cfg["meta"]["project"])


def identity(row):
    if row[6] != "0" or not row[5].isdigit():
        return None
    pid = int(row[5])
    birth = process_started(pid)
    if birth:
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


def _slot(cfg, state, who, pane):
    record = state.get("panes", {}).get(who, {})
    rows = [r for r in panes(cfg) if r[3] == record.get("window")]
    if (len(rows) == 1 and rows[0][4] == pane == record.get("pane")
            and same_session(cfg, state, rows[0])):
        return rows[0]


def _stop(cfg, who, pane, keep):
    state = records()
    member = cfg["members"].get(who)
    row = _slot(cfg, state, who, pane)
    if not member or member.get("pane") != pane or not row or not verified(cfg, state, who, pane, [row]):
        raise No(f"cannot verify ownership of {who} in {pane}")
    record = state["panes"][who]
    prior = window.tmux(cfg, "show-options", "-pv", "-t", pane, "remain-on-exit")
    original = window.tmux(cfg, "display-message", "-pt", pane, "#{pane_start_command}")
    tool = adapter(member.get("agent"))
    seen = tool.observe(ProbeIO(window.tmux, loop.claude), cfg, pane, window.seats(cfg))
    if (not seen or seen.get("state") != "idle"
            or (not tool.profile.external and window.input_line(cfg, pane) != "")):
        raise No(f"cannot verify {who} is idle with empty input")
    option = ["-t", pane, "remain-on-exit"]
    if (prior is None or not original
            or window.tmux(cfg, "set-option", "-p", *option, "on" if keep else "off") is None):
        raise No(f"cannot set exit behavior for {pane}")
    try:
        row = _slot(cfg, state, who, pane)
        if not row or not verified(cfg, state, who, pane, [row]):
            raise No(f"cannot verify ownership of {who} in {pane}")
        os.kill(record["pid"], signal.SIGTERM)
        for _ in range(40):
            if process_started(record["pid"]) != record["birth"]:
                rows = [r for r in panes(cfg) if r[4] == pane]
                if (not keep and not rows) or (keep and len(rows) == 1 and rows[0][6] == "1"):
                    return state, original
            time.sleep(.05)
        raise No(f"cannot confirm exit of {who} in {pane}")
    finally:
        if any(r[4] == pane and same_session(cfg, state, r) for r in panes(cfg)):
            restore = ["-p", *option, prior.strip()] if prior.strip() else ["-pu", *option]
            if window.tmux(cfg, "set-option", *restore) is None:
                raise No(f"cannot restore remain-on-exit for {pane}")


def stop_owned(cfg, who, pane):
    """Remove only a verified idle assistant, even when the server retains dead panes."""
    try:
        _stop(cfg, who, pane, False)
        return True
    except (No, OSError, ValueError, subprocess.SubprocessError):
        return False


def restart_owned(old_cfg, who, pane, new_cfg):
    """The caller holds the team write lock and fences tasks before switching models."""
    try:
        if any(old_cfg["meta"].get(k) != new_cfg["meta"].get(k) for k in ("project", "tmux")):
            raise No("cannot restart across projects or tmux servers")
        member = new_cfg["members"].get(who)
        if not member or member.get("pane", pane) != pane:
            raise No(f"invalid replacement pane for {who}")
        program = _program(new_cfg, who, command(new_cfg, who))
        state, original = _stop(old_cfg, who, pane, True)
        row = _slot(old_cfg, state, who, pane)
        if (not row or row[6] != "1"
                or window.tmux(old_cfg, "display-message", "-pt", pane, "#{pane_start_command}") != original):
            raise No(f"cannot verify dead pane {pane} for {who}")
        result = window.tmux(new_cfg, "respawn-pane", "-t", pane, *program,
                             ";", "display-message", "-pt", pane, FORM)
        if not result:
            raise No(f"cannot restart {who} in {pane}")
        started = result.rstrip("\n").split(" ", 7)
        if started[:5] != row[:5]:
            raise No(f"cannot verify restart of {who} in {pane}")
        return _record(new_cfg, state, who, started)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise No(f"cannot restart {who} in {pane}: {exc}") from exc


def launch(cfg, who, session):
    """Add a member or lead to an existing start session. The caller holds the team write lock."""
    if not isinstance(session, str) or not re.fullmatch(r"\$[0-9]+", session):
        raise No("expected a tmux session id")
    return _spawn(cfg, who, session, command(cfg, who))


def _spawn(cfg, who, session, args, initial=None, *, caller=None, token=None):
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
    title = "loop" if who == LOOP else called(cfg, who)
    argv = [*create, "-d", "-P", "-F", FORM, "-n", title, *_program(cfg, who, args, token)]
    result = _new_window(cfg, caller, argv, {who, title}) if caller else window.tmux(cfg, *argv)
    if not result:
        raise No(f"cannot start {title} in {name}, check tmux and session ownership")
    row = result.rstrip("\n").split(" ", 7)
    if session is None:
        state = session_record(cfg, row)
    return _record(cfg, state, who, row)


def _new_window(cfg, caller, argv, names):
    """Check the pinned caller in the same tmux command that opens its new window."""
    fields = zip(("pid", "start_time", "session_id", "window_id", "pane_id", "pane_pid", "pane_dead"), caller[:7])
    gate = "#{&&:#{==:#{session_grouped},0},#{==:#{W:#{?#{==:#{window_linked_sessions},1},,1}},}}"
    for name, expected in fields:
        if not re.fullmatch(r"[$@%]?[0-9]+", expected):
            raise No("cannot verify the tmux caller")
        gate = f"#{{&&:{gate},#{{==:#{{{name}}},{expected}}}}}"
    for name in sorted(names):
        if not PLAIN.fullmatch(name):
            raise No("invalid launch name")
        duplicates = f"#{{W:#{{?#{{==:#{{window_name}},{name}}},1,}}}}"
        gate = f"#{{&&:{gate},#{{==:{duplicates},}}}}"
    result = window.tmux(cfg, "if-shell", "-F", "-t", caller[4], gate, shlex.join(argv), "display-message -p refused")
    if not result or result.strip() == "refused":
        raise No("tmux caller or target session changed before launch")
    return result


def _program(cfg, who, args, token=None):
    repo = os.path.abspath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    marker = who if who in cfg["members"] else ""
    # tmux treats a single argument as shell source. Always supply a program and arguments.
    tag = ["ENG_LAUNCH=" + token] if token else []
    argv = ["-c", repo, "-e", "ENG_DIR=" + folder(), "--", "/usr/bin/env", "ENG_MEMBER=" + marker, *tag, *args]
    if not os.path.isdir(repo) or "#" in repo or any(any(c in word for c in ";\0\n\r") for word in argv):
        raise No("invalid project directory or launch arguments")
    return argv


def _record(cfg, state, who, row):
    title = "loop" if who == LOOP else called(cfg, who)
    record = None
    for _ in range(10):  # A launcher may exec more than once before the assistant is running.
        current = identity(row)
        if current and current == record:
            break
        record = current
        time.sleep(.15)
    else:
        raise No(f"{title} did not start")
    state["panes"][who] = record
    if not same_session(cfg, state, row) or not verified(cfg, state, who, row[4], panes(cfg)):
        raise No(f"cannot verify startup of {title}")
    save(state)
    return row[4]


def save(state):
    path = Path(folder(), "launch.json")
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(state))
    temp.replace(path)
