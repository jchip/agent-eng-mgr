"""Token counters that the assistants themselves write. Counts are [new input, cached input, output]."""
import glob
import hashlib
import json
import os
import re
from datetime import datetime

CHUNK = 8 << 20                 # bytes read per file in one sample
SUPPORTED = ("claude", "codex")


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def locate(agent, session):
    """The counter files of this session. A Claude subagent writes its own file."""
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", session):
        return []
    if agent == "claude":
        root = os.path.expanduser("~/.claude/projects/*/")
        return sorted(glob.glob(root + f"{session}.jsonl") + glob.glob(root + f"{session}/subagents/*.jsonl"))
    if agent == "codex":
        return sorted(glob.glob(glob.escape(codex_home()) + f"/sessions/*/*/*/rollout-*-{session}.jsonl"))
    return []


def _counts(*values):
    if not all(type(v) is int and v >= 0 for v in values):
        raise ValueError("not a token count")
    return list(values)


def _claude(record):
    """(message id, counts) of an answer. Every block of one answer repeats its usage."""
    if record.get("type") != "assistant" or record["message"].get("model") == "<synthetic>":
        return None
    usage = record["message"]["usage"]
    return record["message"]["id"], _counts(usage["input_tokens"] + usage.get("cache_creation_input_tokens", 0),
                                            usage.get("cache_read_input_tokens", 0), usage["output_tokens"])


def _codex(usage):
    cached = usage.get("cached_input_tokens", 0)
    return _counts(usage["input_tokens"] - cached, cached, usage["output_tokens"])


def _take(agent, source, record, start, seen):
    if agent == "claude":
        found = _claude(record)
        if not found or _at(record) < start:
            return
        key, new = found
        old = seen.get(key, [0, 0, 0])
        seen[key] = [max(a, b) for a, b in zip(old, new)]
        source["total"] = [t + b - a for t, a, b in zip(source["total"], old, seen[key])]
        return
    payload = record.get("payload")
    if record.get("type") != "event_msg" or payload.get("type") != "token_count" or not payload.get("info"):
        return
    info = payload["info"]
    now, before = _codex(info["total_token_usage"]), source.get("running")
    if before is None:          # a resumed thread starts with the sum of its history
        delta = _codex(info["last_token_usage"])
    else:                       # a counter that went down was reset
        delta = [a - b for a, b in zip(now, before)] if all(a >= b for a, b in zip(now, before)) else now
    source["running"] = now
    if _at(record) >= start:
        source["total"] = [t + d for t, d in zip(source["total"], delta)]


def _at(record):
    return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()


def _anchor(file, offset):
    file.seek(max(0, offset - 256))
    return hashlib.sha256(file.read(min(offset, 256))).hexdigest()


def fresh(agent):
    return {"agent": agent, "offset": 0, "anchor": "", "total": [0, 0, 0]}


def scan(source, path, start, seen):
    """Read what was added. `behind`, `gap` and `lost` say that the total is only a lower bound."""
    marker = b'"usage"' if source["agent"] == "claude" else b'"token_count"'
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as file:
        info = os.fstat(file.fileno())
        identity, offset = [info.st_dev, info.st_ino], source["offset"]
        if offset and (source.get("identity") != identity or info.st_size < offset or _anchor(file, offset) != source["anchor"]):
            # Read it again from the start. Claude answers are known by id, so none counts twice.
            if source["agent"] == "codex":
                source.update(total=[0, 0, 0], running=None)
            source["lost"], offset = True, 0
        file.seek(offset)
        end = offset + CHUNK
        while offset < end:
            line = file.readline()
            if not line.endswith(b"\n"):
                break           # still being written
            offset += len(line)
            if marker not in line:
                continue
            try:
                _take(source["agent"], source, json.loads(line), start, seen)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                source["gap"] = True
        source.update(identity=identity, offset=offset, anchor=_anchor(file, offset), behind=offset >= end)
