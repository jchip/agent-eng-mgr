"""Launch trusted programs from interactive shells. A pane number alone grants no ownership."""
import json
import math
import os
from pathlib import Path
import re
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
from domain.terminal import endpoint
from agents.terminal_launch import FORM, lifecycle, own_program
from store.db import folder
import loop
import window


def command(cfg, who, *, notice=True):
    return shell.command(cfg, who, folder(), notice=notice)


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
    return lifecycle(cfg, window).panes()


def session_record(cfg, row):
    return dict(folder=folder(), server=endpoint(cfg), session=row[:3],
                project=cfg["meta"]["project"], name=row[7], panes={})


def same_session(cfg, state, row):
    return (row[:3] == state.get("session") and row[7] == state.get("name")
            and state.get("server") == endpoint(cfg) and state.get("project") == cfg["meta"]["project"])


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
        if not own_program(image):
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
    """Verify the live pane process even after the caller or server has restarted."""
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
    if "shell" in record and not record.get("prompt"):
        raise No("missing recorded shell prompt")
    tool = adapter(member.get("agent"))
    seen = tool.observe(ProbeIO(window.run, loop.claude), cfg, pane, window.seats(cfg))
    if (not seen or seen.get("state") != "idle" or seen.get("draft")
            or (not tool.profile.external and window.input_line(cfg, pane) != "")):
        raise No(f"cannot verify {who} is idle with empty input")
    original = None
    driver = lifecycle(cfg, window)
    try:
        row = _slot(cfg, state, who, pane)
        if row and "shell" in record:
            driver.check_shell(row)
        if not row or not verified(cfg, state, who, pane, [row]):
            raise No(f"cannot verify ownership of {who} in {pane}")
        if "shell" not in record:
            original, restore = driver.legacy_exit(pane, keep, row)
        if process_started(record["pid"]) != record["birth"]:
            raise No(f"cannot verify ownership of {who} in {pane}")
        os.kill(record["pid"], signal.SIGTERM)
        for _ in range(40):
            if process_started(record["pid"]) != record["birth"]:
                if original is None:
                    if keep:
                        # The launcher checks the returning prompt against the recorded one.
                        return state, None
                    prompt, fields = _prompt(cfg, state, row, record["shell"], driver)
                    if prompt != record["prompt"]:
                        raise No(f"shell prompt changed in {pane}")
                    if not driver.remove(pane, fields):
                        raise No(f"cannot remove shell in {pane}")
                    return state, None
                rows = [r for r in panes(cfg) if r[4] == pane]
                if (not keep and not rows) or (keep and len(rows) == 1 and rows[0][6] == "1"):
                    return state, original
            time.sleep(.05)
        raise No(f"cannot confirm exit of {who} in {pane}")
    finally:
        current = _slot(cfg, state, who, pane) if original else None
        if current and current[:5] == row[:5] and (current[5] == row[5] or not current[5] and current[6] == "1"):
            driver.restore(pane, restore, current)


def stop_owned(cfg, who, pane):
    """Remove only a verified idle assistant, even when the server retains dead panes."""
    try:
        _stop(cfg, who, pane, False)
        return True
    except (No, OSError, ValueError, subprocess.SubprocessError):
        return False

def restart_owned(old_cfg, who, pane, new_cfg, *, integration=False):
    """The caller holds the team write lock and fences tasks before switching models."""
    try:
        if old_cfg["meta"]["project"] != new_cfg["meta"]["project"] or endpoint(old_cfg) != endpoint(new_cfg):
            raise No("cannot restart across projects or terminal servers")
        member = new_cfg["members"].get(who)
        if not member or member.get("pane", pane) != pane:
            raise No(f"invalid replacement pane for {who}")
        repo, line = _program(new_cfg, who, command(new_cfg, who))
        driver = lifecycle(new_cfg, window)
        login = driver.login(pane)
        if "shell" not in records().get("panes", {}).get(who, {}) and login not in shell.SHELLS:
            raise No("cannot verify default shell")
        state, original = _stop(old_cfg, who, pane, True)
        if integration and original is None:
            # Only a confirmed stop can leave a shell for a later integration retry.
            state.setdefault("relaunch", {})[who] = dict(record=state["panes"][who], member=member)
            save(state)
        row = _slot(old_cfg, state, who, pane)
        if original is None and row:
            return _run(new_cfg, state, who, row, line, state["panes"][who]["shell"])
        if not row or row[6] != "1":
            raise No(f"cannot verify dead pane {pane} for {who}")
        started = driver.respawn(pane, original, repo, login, row)
        if started[:5] != row[:5]:
            raise No(f"cannot verify restart of {who} in {pane}")
        return _run(new_cfg, state, who, started, line)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise No(f"cannot restart {who} in {pane}: {exc}") from exc


def resume_integration(cfg, state, who, pane):
    """Use only the original interactive shell. Never stop or replace a process here."""
    row = _slot(cfg, state, who, pane)
    record = state["panes"][who]
    if (not row or identity(row) != record["shell"] or not record["prompt"]
            or state["relaunch"][who] != dict(record=record, member=cfg["members"][who])):
        raise No("cannot verify the returning member shell")
    _, line = _program(cfg, who, command(cfg, who))
    return _run(cfg, state, who, row, line, record["shell"])


def launch(cfg, who, session):
    """Add a member or lead to an existing start session. The caller holds the team write lock."""
    if not isinstance(session, str) or not re.fullmatch(r"\$[0-9]+", session):
        raise No("expected a terminal session id")
    return _spawn(cfg, who, session, command(cfg, who))


def _spawn(cfg, who, session, args, initial=None, *, caller=None, notice=True):
    state = records() or initial or {}
    name = state.get("name", session_name(cfg)) if session else session_name(cfg)
    if session is not None:
        rows = panes(cfg)
        if not any(row[2] == session and same_session(cfg, state, row) for row in rows):
            raise No("cannot verify team session ownership")
        prior = state["panes"].get(who, {}).get("pane")
        if any(row[4] == prior and row[6] == "0" for row in rows):
            raise No(f"{who} already has a live pane")
    title = "loop" if who == LOOP else called(cfg, who)
    repo, line = _program(cfg, who, args, notice=notice)
    pin = state["session"] if session else None
    row = _new_window(cfg, caller, (pin, name, title, repo), {who, title})
    if session is None:
        state = session_record(cfg, row)
    return _run(cfg, state, who, row, line)


def _new_window(cfg, caller, argv, names):
    return lifecycle(cfg, window).open(caller, argv, names)


def prompt_timeout():
    try:
        seconds = float(os.environ.get("ENG_PROMPT_TIMEOUT", "30"))
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    except ValueError:
        pass
    raise No("ENG_PROMPT_TIMEOUT must be a positive finite number of seconds")


class PromptTimeout(No):
    """The initial shell prompt has not appeared. Nothing has been typed."""


def _program(cfg, who, args, token=None, *, notice=True, resume=None):
    prompt_timeout()
    repo = os.path.realpath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    if not os.path.isdir(repo) or "#" in repo or ";" in repo or not repo.isprintable():
        raise No("invalid project directory")
    return repo, shell.LaunchLine(cfg, who, folder(), args, token, notice=notice, resume=resume)


def _prompt(cfg, state, row, parent, driver, typed="", *, initial=False):
    deadline = time.monotonic() + (prompt_timeout() if initial else 1)
    while True:
        if not same_session(cfg, state, row) or identity(row) != parent:
            raise No("shell identity changed before launch")
        frame = driver.prompt(row, parent, typed)
        if frame:
            return frame
        left = deadline - time.monotonic()
        if left <= 0:
            if initial:
                raise PromptTimeout("timed out waiting for a verified empty shell prompt")
            if typed:
                raise No("cannot verify shell launch line. AEM did not send Enter. Preserve any draft and retry from an empty prompt")
            raise No("cannot verify shell prompt or launch line")
        time.sleep(min(.2 if initial else .05, left))


def _interactive(row):
    for _ in range(20):
        parent = identity(row)
        if parent and os.path.basename(parent["image"]) in ("zsh", "bash"):
            return parent
        time.sleep(.05)
    raise No("cannot verify interactive shell")


def _run(cfg, state, who, row, line, parent=None, *, preview=False):
    expected = state["panes"][who]["prompt"] if parent else None
    parent = parent or _interactive(row)
    driver = lifecycle(cfg, window)
    repo = os.path.realpath(os.path.expanduser(cfg["meta"].get("repo", os.getcwd())))
    driver.verify_shell(row[4], repo)
    frame = _prompt(cfg, state, row, parent, driver, initial=not expected or who in state.get("relaunch", {}))
    # A termination notice can leave the original prompt indented. Check the entire echo with its padding.
    if expected and not re.fullmatch(" *" + re.escape(expected), frame[0]):
        raise No("shell prompt changed before launch")
    if preview:
        return
    _type(cfg, state, row, parent, driver, line, frame)
    return _finish(cfg, state, who, row, parent, driver, line, frame[0], expected=expected)


def _type(cfg, state, row, parent, driver, line, frame):
    if _prompt(cfg, state, row, parent, driver) != frame:
        raise No("shell changed before launch")
    if not driver.submit(row[4], line, frame[1], False):
        raise No("shell changed during launch")


def _finish(cfg, state, who, row, parent, driver, line, prompt, *, addition=False, expected=None):
    _, checked = _prompt(cfg, state, row, parent, driver, prompt + line)
    if not driver.submit(row[4], line, checked, True):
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
    record["prompt"] = expected or prompt
    if addition:
        state["additions"][who].pop("waiting")
        state["additions"][who]["pending"] = record
        save(state)
    return _record(cfg, state, who, row, record)


def _record(cfg, state, who, row, record=None):
    pending = state.get("additions", {}).get(who, {}).pop("pending", None)
    state.get("relaunch", {}).pop(who, None)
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
