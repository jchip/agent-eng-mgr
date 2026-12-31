"""Launch trusted programs from interactive tmux shells. A pane number alone grants no ownership."""
from functools import partial
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import time

from agents import shell
from agents.guard import InputLineGuard
from agents.shell import LOOP, PROGRAM, interpreter
from agents.adapters import ProbeIO, adapter
from agents.claude_probe import process_started
from agents.codex_input import _executable
from domain.errors import No
from domain.team import called
from domain.values import PLAIN
from store.db import folder
import loop
import window


FORM = "#{pid} #{start_time} #{session_id} #{window_id} #{pane_id} #{pane_pid} #{pane_dead} #{session_name}"


def command(cfg, who):
    return shell.command(cfg, who, folder())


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


def identity(row, pid=None):
    if row[6] != "0" or not row[5].isdigit():
        return None
    pid = int(row[5]) if pid is None else pid
    birth = process_started(pid)
    if birth:
        try:
            image = _executable(pid)
        except OSError:
            return None
        if os.path.basename(image) not in ("env", "tmux"):
            return dict(window=row[3], pane=row[4], pid=pid, birth=birth, image=image)


def job(row, parent):
    if not parent or identity(row) != parent:
        return None
    pid = shell.foreground(parent["pid"])
    if pid and pid != parent["pid"]:
        record = identity(row, pid)
        if record:
            return dict(record, shell=parent)


def verified(cfg, state, who, pane, rows):
    record = state.get("panes", {}).get(who)
    matches = [row for row in rows if row[4] == pane]
    if not record or len(matches) != 1 or not same_session(cfg, state, matches[0]):
        return False
    row = matches[0]
    if "shell" in record:
        return job(row, record["shell"]) == {k: v for k, v in record.items() if k != "prompt"}
    return identity(row) == record


def owned(cfg, who, pane):
    """Verify the live pane process even after the caller or tmux has restarted."""
    try:
        return verified(cfg, records(), who, pane, panes(cfg))
    except (No, OSError, ValueError, subprocess.SubprocessError):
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
    tool = adapter(member.get("agent"))
    seen = tool.observe(ProbeIO(window.tmux, loop.claude), cfg, pane, window.seats(cfg))
    if (not seen or seen.get("state") != "idle"
            or (not tool.profile.external and window.input_line(cfg, pane) != "")):
        raise No(f"cannot verify {who} is idle with empty input")
    original = None
    option = ["-t", pane, "remain-on-exit"]
    if "shell" not in record:  # A legacy direct launch exits with its pane.
        prior = window.tmux(cfg, "show-options", "-pv", "-t", pane, "remain-on-exit")
        original = window.tmux(cfg, "display-message", "-pt", pane, "#{pane_start_command}")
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
                if original is None:
                    prompt, fields = _prompt(cfg, state, row, record["shell"])
                    if prompt != record["prompt"]:
                        raise No(f"shell prompt changed in {pane}")
                    if not keep and not InputLineGuard.remove_shell(pane, fields, partial(window.tmux, cfg)):
                        raise No(f"cannot remove shell in {pane}")
                    return state, None
                rows = [r for r in panes(cfg) if r[4] == pane]
                if (not keep and not rows) or (keep and len(rows) == 1 and rows[0][6] == "1"):
                    return state, original
            time.sleep(.05)
        raise No(f"cannot confirm exit of {who} in {pane}")
    finally:
        if original and any(r[4] == pane and same_session(cfg, state, r) for r in panes(cfg)):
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
        repo, line = _program(new_cfg, who, command(new_cfg, who))
        login = (window.tmux(new_cfg, "display-message", "-pt", pane, "#{default-shell}") or "").strip()
        if "shell" not in records().get("panes", {}).get(who, {}) and login not in shell.SHELLS:
            raise No("cannot verify default shell")
        state, original = _stop(old_cfg, who, pane, True)
        row = _slot(old_cfg, state, who, pane)
        if original is None and row:
            return _run(new_cfg, state, who, row, line, state["panes"][who]["shell"])
        if (not row or row[6] != "1"
                or window.tmux(old_cfg, "display-message", "-pt", pane, "#{pane_start_command}") != original):
            raise No(f"cannot verify dead pane {pane} for {who}")
        # respawn-pane with no command repeats the legacy program. Request a login shell explicitly.
        result = window.tmux(new_cfg, "respawn-pane", "-t", pane, "-c", repo, "-e", "ENG_MEMBER=", login, "-il",
                             ";", "display-message", "-pt", pane, FORM)
        if not result:
            raise No(f"cannot restart {who} in {pane}")
        started = result.rstrip("\n").split(" ", 7)
        if started[:5] != row[:5]:
            raise No(f"cannot verify restart of {who} in {pane}")
        return _run(new_cfg, state, who, started, line)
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
        create = ["new-session", "-s", name]
    else:
        rows = panes(cfg)
        if not any(row[2] == session and same_session(cfg, state, row) for row in rows):
            raise No("cannot verify team session ownership")
        prior = state["panes"].get(who, {}).get("pane")
        if any(row[4] == prior and row[6] == "0" for row in rows):
            raise No(f"{who} already has a live pane")
        create = ["new-window", "-t", session + ":"]
    title = "loop" if who == LOOP else called(cfg, who)
    repo, line = _program(cfg, who, args, token)
    argv = [*create, "-d", "-P", "-F", FORM, "-n", title, "-c", repo, "-e", "ENG_MEMBER="]
    result = _new_window(cfg, caller, argv, {who, title}) if caller else window.tmux(cfg, *argv)
    if not result:
        raise No(f"cannot start {title} in {name}, check tmux and session ownership")
    row = result.rstrip("\n").split(" ", 7)
    if session is None:
        state = session_record(cfg, row)
    return _run(cfg, state, who, row, line, addition=bool(token))


def _new_window(cfg, caller, argv, names):
    """Check the pinned caller in the same tmux command that opens its new window."""
    fields = zip(("pid", "start_time", "session_id", "window_id", "pane_id", "pane_pid", "pane_dead"), caller[:7])
    gate = "#{&&:#{==:#{session_grouped},0},#{==:#{W:#{?#{==:#{window_linked_sessions},1},,1}},}}"
    for name, expected in fields:
        if not re.fullmatch(r"[$@%]?[0-9]+", expected):
            raise No("cannot verify the tmux caller")
        gate = f"#{{&&:{gate},#{{==:#{{{name}}},{expected}}}}}"
    for name in sorted(names - {LOOP}):
        if not PLAIN.fullmatch(name):
            raise No("invalid launch name")
        duplicates = f"#{{W:#{{?#{{==:#{{window_name}},{name}}},1,}}}}"
        gate = f"#{{&&:{gate},#{{==:{duplicates},}}}}"
    result = window.tmux(cfg, "if-shell", "-F", "-t", caller[4], gate, shlex.join(argv), "display-message -p refused")
    if not result or result.strip() == "refused":
        raise No("tmux caller or target session changed before launch")
    return result


def _program(cfg, who, args, token=None):
    repo = os.path.realpath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    if not os.path.isdir(repo) or "#" in repo or ";" in repo or not repo.isprintable():
        raise No("invalid project directory")
    return repo, shell.LaunchLine(cfg, who, folder(), args, token)


def _prompt(cfg, state, row, parent, typed=""):
    send = partial(window.tmux, cfg)
    for _ in range(20):
        if (not same_session(cfg, state, row) or identity(row) != parent or
                [r for r in panes(cfg) if r[3] == row[3]] != [row]):
            raise No("shell identity changed before launch")
        frame = shell.prompt(send, row, parent, typed)
        if frame:
            return frame
        time.sleep(.05)
    raise No("cannot verify shell prompt or launch line")


def _run(cfg, state, who, row, line, parent=None, *, addition=False):
    expected = state["panes"][who]["prompt"] if parent else None
    if parent is None:
        for _ in range(20):
            parent = identity(row)
            if parent and os.path.basename(parent["image"]) in ("zsh", "bash"):
                break
            time.sleep(.05)
        else:
            raise No("cannot verify interactive shell")
    send = partial(window.tmux, cfg)
    original = send("display-message", "-pt", row[4], "#{pane_start_command}")
    if not original or original.strip() not in ("", *(s + " -il" for s in shell.SHELLS)):
        raise No("expected a normal shell window")
    repo = os.path.realpath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    if send("display-message", "-pt", row[4], "#{pane_current_path}") != repo + "\n":
        raise No("cannot verify shell directory")
    prompt, fields = _prompt(cfg, state, row, parent)
    if expected and prompt != expected:
        raise No("shell prompt changed before launch")
    for enter in (False, True):
        text, checked = _prompt(cfg, state, row, parent, prompt + line if enter else "")
        if not enter and (text, checked) != (prompt, fields):
            raise No("shell changed before launch")
        if not InputLineGuard.launch(row[4], line, checked, send, enter=enter):
            raise No("shell changed during launch")
    previous = None
    for _ in range(12):
        record = job(row, parent)
        if record and record == previous and shell.launched(record["pid"], line):
            break
        previous = record
        time.sleep(.15)
    else:
        raise No(f"{who} did not start")
    record["prompt"] = prompt
    if addition:
        state["additions"][who]["pending"] = record
        save(state)
    return _record(cfg, state, who, row, record)


def _record(cfg, state, who, row, record=None):
    pending = state.get("additions", {}).get(who, {}).pop("pending", None)
    state["panes"][who] = record or pending or identity(row)
    if not same_session(cfg, state, row) or not verified(cfg, state, who, row[4], panes(cfg)):
        raise No(f"cannot verify startup of {who}")
    save(state)
    return row[4]


def save(state):
    path = Path(folder(), "launch.json")
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(state))
    temp.replace(path)
