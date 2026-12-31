"""When the session's unanswered foreground shell call began, from the files the assistant writes.
No answer (None) means there is no proof that anything blocks it."""
from datetime import datetime
import json

from .usage_files import locate


TAIL = 4 << 20


def _records(file):
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - TAIL))
        for line in f.read().splitlines():
            try:
                record = json.loads(line)
                at = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                continue
            yield at, record


def _claude(file):
    calls, answer = {}, None
    for at, record in _records(file):
        said = record.get("message")
        content = said.get("content") if isinstance(said, dict) else None
        if record.get("type") == "assistant" and said.get("id") != answer:
            calls, answer = {}, said.get("id")          # it went on, so nothing older can still be open
        for part in content if isinstance(content, list) else ():
            if part.get("type") == "tool_use" and part.get("name") == "Bash" and not part["input"].get("run_in_background"):
                calls[part["id"]] = at
            elif part.get("type") == "tool_result":
                calls.pop(part.get("tool_use_id"), None)
    return calls.values()


def _codex(file):
    calls = {}
    for at, record in _records(file):
        item = record.get("payload")
        if record.get("type") != "response_item" or not isinstance(item, dict):
            continue
        kind = str(item.get("type"))
        if kind.endswith("_output"):
            calls.pop(item.get("call_id"), None)
        elif kind == "local_shell_call" or item.get("name") in ("exec_command", "shell", "shell_command", "exec"):
            calls[item.get("call_id")] = at
    return calls.values()


def _pending(agent, read, session):
    found = []
    for file in locate(agent, session):
        try:
            found.extend(read(file))
        except (OSError, KeyError, TypeError, AttributeError):
            continue
    return min(found, default=None)


def claude(session):
    return _pending("claude", _claude, session)


def codex(session):
    return _pending("codex", _codex, session)
