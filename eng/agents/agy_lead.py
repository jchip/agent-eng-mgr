"""Prove an agy lead's process, conversation and last prompt, and submit one fixed line to exactly that lead."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import time

from agents import agy_snapshot, integration_check, statusline, terminal_input
from agents.agy_approval import cells
from agents.agy_delivery import Capture, cleared, settle
from agents.codex_input import member_markers
from agents.codex_snapshot import _started_at
from domain.team import lead_pane
from domain.values import ActionKind, FixedLine

_PROGRAM = str(Path(__file__).resolve().parents[1] / "eng.py")
NO_CONVERSATION = "(none)"      # never a real ID: those have no brackets
_OPEN, _CLOSE = "<USER_REQUEST>\n", "\n</USER_REQUEST>"


def _last_prompt(path, session):
    """Latest prompt, coarse timestamp and stable turn evidence from agy's own transcript."""
    path = Path(path)
    if not path.is_absolute() or path.parts[-4:] != (session, ".system_generated", "logs", "transcript.jsonl"):
        raise ValueError("transcript of another conversation")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    last = None
    with open(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        statusline.check_owned(info, stat.S_ISREG)
        for index, row in enumerate(stream):
            if '"USER_INPUT"' in row and (record := json.loads(row)).get("type") == "USER_INPUT":
                last = record, index, sha256(row.encode()).hexdigest()
    if last is None:
        return "", None, None
    record, index, digest = last
    text, closed, _ = record["content"].rpartition(_CLOSE)
    asked = datetime.fromisoformat(record["created_at"].replace("Z", "+00:00")).timestamp()
    prompt = text[len(_OPEN):] if closed and text.startswith(_OPEN) else ""
    return prompt, asked, [info.st_dev, info.st_ino, index, digest] if prompt else None


def _conversation(team, status, pid, birth):
    """What agy itself reported for this process, and whether its conversation has had no turn."""
    now = time.time()
    owner, _ = integration_check._read(status, f"agy-{pid}.owner.json", 0, now)
    found = {"_model_identity": [pid, birth], "session": NO_CONVERSATION}
    if birth and owner["birth"] == birth and owner["conversation_id"] == "":
        return found, True
    session, start = agy_snapshot._owner(status, pid, birth)
    if agy_snapshot._shared(status, pid, session):
        raise ValueError("conversation of two processes")
    found["session"], since = session, max(_started_at(birth), start)
    try:
        payload, _ = integration_check._read(status, f"agy-{session}.json", since, now)
    except FileNotFoundError:
        return found, False
    if (payload["conversation_id"] != session
            or not integration_check._matches_workspace(payload, integration_check._identity(team))):
        raise ValueError("status of another conversation")
    prompt = _last_prompt(payload["transcript_path"], session)
    if prompt:
        found["last_prompt"], found["asked"], found["reset_turn"] = prompt
    found["context_input_tokens"] = agy_snapshot.metrics(payload).get("context_input_tokens")
    when, hook = agy_snapshot._hook(status, session, since, now)
    if hook == "busy" or hook == "idle" and when[0] >= (found.get("asked") or 0):
        found["hook_state"] = hook      # Stop is busy while background work goes on
    return found, prompt is None


def _process(tmux, cfg, pane):
    process = agy_snapshot._process(tmux, cfg, pane)
    if member_markers(process[0][0]):
        raise ValueError("agy pane carries a member identity")
    return process


def observe(tmux, /, cfg, pane, folder, pin):
    """The proven identity and evidence of the agy in this pane, or {}. `pin` is the terminal server's.
    `fresh_conversation` needs a conversation without a turn and an empty new chat on the screen."""
    try:
        process = _process(tmux, cfg, pane)
        with integration_check.open_status(folder) as (team, status):
            found, untouched = _conversation(team, status, *process[0])
            fresh = untouched and _new_chat(tmux, cfg, pane, pin)
            if _conversation(team, status, *process[0]) != (found, untouched):
                return {}
        if _process(tmux, cfg, pane) != process:
            return {}
        return {**found, "fresh_conversation": fresh}
    except agy_snapshot._BAD:
        return {}


def _new_chat(tmux, cfg, pane, pin):
    try:
        return Capture.read(tmux, cfg, pane, pin).new_chat()
    except (IndexError, ValueError):
        return False


def reset_observation(tmux, cfg, seen, folder):
    """Translate agy proof into the shared reset contract, without storing prompt text."""
    proof = observe(tmux, cfg, seen["pane"], folder, seen["pin"][0])
    if not proof:
        return {**seen, "reset_capable": False}
    prompt = proof.pop("last_prompt", None)
    return {**seen, **proof, "reset_capable": True, "reset_blank": proof["fresh_conversation"],
            "reset_idle": proof.get("hook_state") == "idle", "hook_state": proof.get("hook_state"),
            "context_input_tokens": proof.get("context_input_tokens"), "reset_turn": proof.get("reset_turn"),
            "lead_checkpoint_prompt": FixedLine.lead_checkpoint_prompt(prompt),
            "user_prompt": bool(prompt and not FixedLine.is_fixed(FixedLine.unlabelled(prompt)))}


def _action(cfg, pane, folder, line):
    who = next((who for who in cfg["meta"]["lead"] if lead_pane(cfg, who) == pane), None)
    if who:
        for action in (ActionKind.CLEAR, ActionKind.LEAD_SAVE, ActionKind.LEAD_RESTORE):
            if line == FixedLine(action, who, program=_PROGRAM, folder=folder):
                return action


def deliver(tmux, /, cfg, pane, folder, pin, seen, line, ready, authorized):
    """Submit one fixed reset line. Retry only when the line was definitely unsent."""
    if type(line) is not FixedLine:
        raise TypeError("expected a fixed line")
    action = _action(cfg, pane, folder, line)
    if not action:
        return "blocked"

    def read():
        return Capture.read(tmux, cfg, pane, pin)

    def verify(*, pasted=False):
        now = observe(tmux, cfg, pane, folder, pin)
        fields = ("_model_identity", "session", "reset_turn")
        if not now or any(now.get(key) != seen.get(key) for key in fields):
            raise ValueError("agy lead or its current turn changed")
        safe = ((pasted or now["fresh_conversation"]) and now.get("hook_state") != "busy" if action == ActionKind.LEAD_RESTORE
                else now.get("hook_state") == "idle" and now.get("reset_turn") is not None)
        if not safe:
            raise ValueError("agy is not ready for a checkpoint action")

    def verify_process():
        if list(_process(tmux, cfg, pane)[0]) != seen["_model_identity"]:
            raise ValueError("agy process changed after clear")

    typed = False
    try:
        term, original = terminal_input.driver(cfg, tmux), read()
        original.idle()
        verify()
        if 2 + cells(line) >= original.width or not ready() or read() != original:
            return "blocked"
        typed = True
        if not term.send(pane, line, original.gate()):
            return "blocked"
        settle(read)
        verify(pasted=True)
        current = read()
        current.check_target(original)
        if (not current.fixed_draft(line) or current.approval(original) or not authorized()
                or read() != current or not term.send(pane, None, current.gate())):
            return "uncertain"
        if action == ActionKind.CLEAR and not cleared(read, original, verify_process):
            return "uncertain"
    except agy_snapshot._BAD:
        return "uncertain" if typed else "blocked"
    return "sent"
