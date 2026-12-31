"""Record minimal lifecycle metadata from a command hook without steering it."""

from contextlib import suppress
import json
from pathlib import Path
import sys
import time

if __package__:
    from . import statusline
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from agents import statusline


PROMPT_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
HOOKS = {
    "claude": ("session_id", "hook_event_name", PROMPT_EVENTS),
    "codex": ("session_id", "hook_event_name", PROMPT_EVENTS),
    "agy": ("conversationId", "hookEventName", ("SessionStart", "PreInvocation", "Stop")),
}


def agy_project(payload):
    roots = payload.get("workspacePaths", [])
    if not isinstance(roots, list):
        raise ValueError("invalid workspace paths")
    paths = {statusline.project_path(root) for root in roots}
    cwd = payload.get("cwd", "")
    if cwd == "" and len(paths) == 1:
        return next(iter(paths))
    project = statusline.project_path(cwd)
    if paths and sum(project.is_relative_to(path) for path in paths) != 1:
        raise ValueError("ambiguous workspace")
    return project


def safe_id(value):
    if not isinstance(value, str) or not statusline.SAFE_ID.fullmatch(value):
        raise ValueError("invalid hook ID")
    return value


def capture(assistant, data):
    when = time.time_ns() if assistant == "codex" else None
    payload = statusline.decode_payload(data)
    session_key, event_key, events = HOOKS[assistant]
    session = safe_id(payload[session_key])
    event = payload[event_key]
    if event not in events:
        return
    if assistant == "agy":
        if payload.get("rootConversationId", session) != session:
            return
        project = agy_project(payload)
    else:
        if any(payload.get(key) is not None for key in ("agent_id", "agent_transcript_path")):
            return
        if assistant == "codex" and payload.get("agent_type") is not None:
            return
        project = statusline.project_path(payload["cwd"])
    record = {"session_id": session, "event": event, "at": int(time.time())}
    if assistant != "agy" and "turn_id" in payload:
        record["turn_id"] = safe_id(payload["turn_id"])
    if assistant == "agy" and "fullyIdle" in payload:
        if not isinstance(payload["fullyIdle"], bool):
            return
        record["fully_idle"] = payload["fullyIdle"]
    if assistant == "claude":
        for key, count_key in (("background_tasks", "background_task_count"), ("session_crons", "session_cron_count")):
            if key in payload:
                entries = payload[key]
                if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
                    return
                record[count_key] = len(entries)
    statusline.save_for_project(project, f"{assistant}-{session}.event.json", json.dumps(record).encode())
    if assistant == "codex":
        from agents import codex_hook
        codex_hook.capture(project, record, when)
    if assistant == "agy" and event == "SessionStart":
        statusline.save_owner(project, session, starting=True)


def main(args):
    if len(args) == 1 and args[0] in HOOKS:
        # A recording failure must never change the hook's result.
        with suppress(Exception):
            capture(args[0], sys.stdin.buffer.read())
    print("{}")


if __name__ == "__main__":
    main(sys.argv[1:])
