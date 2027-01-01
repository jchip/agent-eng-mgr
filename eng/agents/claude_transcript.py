"""Read recent Claude transcript context, cache expiry and turn durations."""

import json
import os
import re
import time
from datetime import datetime
from hashlib import sha256
from typing import NamedTuple, Optional

from agents.claude_socket import unnamed
from domain.values import FixedLine

SCAN = 32 << 20                 # bytes of new transcript read for prompts in one look
SCANS = 64                      # transcripts remembered
_COMMAND = re.compile(r"<command-name>/([\w:-]+)</command-name>\s*<command-message>/?\1</command-message>"
                      r"(?:\s*<command-args>(.*?)</command-args>)?\s*", re.S)
_NOISE = re.compile(r"<(system-reminder|task-notification|local-command-(?:stdout|stderr|caveat)|bash-(?:stdout|stderr))>.*?</\1>", re.S)
_INTERRUPTED = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _is_compact_user(r, content):
    """True when a transcript user entry comes from /compact rather than a real prompt."""
    if r.get("isCompactSummary"):
        return True
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
        content = content[0].get("text")
    if isinstance(content, str):
        s = content.strip()
        return (s == "/compact" or "<command-name>/compact</command-name>" in s
                or s.startswith("<local-command-stdout>"))
    return False


def _remember_prompt(out, at, content, *, queued=False):
    """Scan backwards past AEM's own inbox lines and queued offers to the same member, keeping asked at the newest prompt."""
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        content = content[0].get("text")
    target = None
    if isinstance(content, str):
        line = FixedLine.unlabelled(_peer_line(content) or unnamed(content))
        if (" inbox --dir " in line or queued and " next --dir " in line) and FixedLine.is_fixed(line):
            _, folder, _, who = line.rsplit(" ", 3)
            target = [folder, who]
    if offer := out.get("queued_next"):
        if target == offer[1:]:
            return False
        out["before_next"] = at
        return True
    out["asked"] = at
    if target:
        out["queued_next"] = [at, *target]
        return False
    if prompt := FixedLine.lead_checkpoint_prompt(content):
        out["lead_checkpoint_prompt"] = prompt
    return True


def last_step(is_compact_user, spin, /, file):
    """The context and the end of the cache after the last answer of the model, and when somebody last asked it.
    Only the end of the file is read. If nobody asked in it, its first time counts: it was before that."""
    lines = transcript_tail(file)
    out, prompt_done, context_done, events = {}, False, False, []
    spin_window, spin_turn = spin()
    cutoff = time.time() - spin_window
    for text in lines:
        try:
            r = json.loads(text)
            if r.get("isSidechain") or r.get("isMeta"):
                continue
            if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
                compact_context(out, r)
                continue
            at = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
            if "model" not in out and r.get("type") == "assistant":
                out.update(answer_model(r, at))
            if context_done or ("used" in out and prompt_done and at < cutoff - spin_turn):
                if "model" in out:
                    break
                context_done = True
                continue
            if (r.get("type") == "attachment" and isinstance(r.get("attachment"), dict)
                    and r["attachment"].get("type") == "queued_command"):
                if str(r["attachment"].get("prompt") or "").strip() == "/compact":
                    continue
                events.append((at, "ask"))
                if not prompt_done:
                    prompt_done = _remember_prompt(out, at, r["attachment"].get("prompt"), queued=True)
                continue
            said = r["message"]
            if r["type"] == "user":
                if is_compact_user(r, said.get("content")):
                    continue
                if not any(p["type"] == "tool_result" for p in said["content"] if isinstance(p, dict)):
                    events.append((at, "ask"))
                    if not prompt_done:
                        prompt_done = _remember_prompt(out, at, said["content"])
                    continue
            if not prompt_done and "queued_next" not in out:
                out["asked"] = at
            if r["type"] != "assistant" or said.get("model") == "<synthetic>":
                continue
            events.append((at, "ans"))
            if "used" not in out:
                out.update(answer_context(said["usage"], at))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    if events:
        out.update(turn_stats(events, cutoff, spin_turn))
    return {**out, **prompt_evidence(file)}


def transcript_tail(file):
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - (4 << 20)))
        return reversed(f.read().split(b"\n"))


def compact_context(out, record):
    if "used" not in out:
        post = (record.get("compactMetadata") or {}).get("postTokens")
        out["used"] = int(post) if isinstance(post, (int, float)) and not isinstance(post, bool) else 0


def answer_model(record, at):
    message = record.get("message")
    model = message.get("model") if isinstance(message, dict) else None
    if not isinstance(model, str) or not model.strip() or model == "<synthetic>":
        return {}
    out = dict(model=model, _model_at=at)
    for key in ("perTurnEffort", "effort"):
        level = record.get(key)
        if level in _EFFORT_LEVELS:
            out["effort"] = level
            break
    return out


def answer_context(usage, at):
    short = (usage.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")
    kinds = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    return dict(used=sum(usage.get(key) or 0 for key in kinds), cache_ends=at + (300 if short else 3600))


def turn_stats(events, cutoff, spin_turn):
    turns, last_ask, last_ans = [], None, None
    for at, kind in reversed(events):
        if kind == "ask":
            if last_ask is not None and last_ans is not None and last_ans >= cutoff:
                turns.append(last_ans - last_ask)
            last_ask, last_ans = at, None
        elif kind == "ans" and last_ask is not None:
            last_ans = at
    if last_ask is not None and last_ans is not None and last_ans >= cutoff:
        turns.append(last_ans - last_ask)
    return {"short_turns": sum(1 for d in turns if 0 <= d < spin_turn),
            "all_short": bool(turns) and all(0 <= d < spin_turn for d in turns)}


class Scan(NamedTuple):
    """What is known about one transcript up to an offset. It never holds text."""
    identity: tuple
    offset: int = 0
    anchor: str = ""
    started: Optional[float] = None
    begun: bool = False
    prompt: bool = False
    gap: bool = False


_scans = {}


# Exact header, blank separator and footer observed on the local messaging socket.
# Pin the envelope without embedding another program's instructions in this repository.
_PEER_WRAPPER = "9dba49287ae581971bda1bda13448b59074ac199ece8d5ce6fa17d70c5541458"


def _peer_line(text):
    """AEM's line out of a delivered peer message, or None."""
    head, _, rest = text.partition("\n")
    body, _, foot = rest.rpartition("\n\n")
    line = unnamed(body)
    if not line.startswith("Run: ") or not FixedLine.is_fixed(line):
        return None
    return line if sha256((head + "\n\n" + foot).encode("utf-8", "surrogatepass")).hexdigest() == _PEER_WRAPPER else None


def _text_prompt(text, human):
    if match := _COMMAND.fullmatch(text):
        return not FixedLine.is_fixed(" ".join(filter(None, ("/" + match[1], match[2]))))
    if not human and (text in _INTERRUPTED or not _NOISE.sub("", text).strip()):
        return False
    return not FixedLine.is_fixed(text if human else unnamed(text))


def _content_prompt(content, origin):
    """True for a prompt of somebody else than AEM, False for none, None when the content is not understood."""
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind == "task-notification":
        return False
    if kind == "peer":
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
            content = content[0].get("text")
        if isinstance(content, str):
            return not (_peer_line(content) or FixedLine.is_fixed(unnamed(content)))
    if isinstance(content, str):
        return _text_prompt(content, kind == "human")
    if not isinstance(content, list):
        return None
    found = []
    for part in content:
        what = part.get("type") if isinstance(part, dict) else None
        if what == "text" and isinstance(part.get("text"), str):
            found.append(_text_prompt(part["text"], kind == "human"))
        elif what != "tool_result":
            found.append(True if what in ("image", "document") else None)
    return True if True in found else None if None in found else False


def record_prompt(r, begun):
    """Classify one record. A summary at the start of a file stands for a history that is not there."""
    kind = r.get("type") if isinstance(r, dict) else None
    if not isinstance(kind, str):
        return None
    origin = r.get("origin")
    peer = kind == "user" and isinstance(origin, dict) and origin.get("kind") == "peer"
    if r.get("isSidechain") or (r.get("isMeta") and not peer):
        return False
    if kind == "user":
        if r.get("isCompactSummary"):
            return False if begun else None
        message = r.get("message")
        return _content_prompt(message.get("content"), origin) if isinstance(message, dict) else None
    if kind == "attachment":
        item = r.get("attachment")
        if not isinstance(item, dict):
            return None
        if item.get("type") != "queued_command" or item.get("isMeta") or item.get("commandMode") == "task-notification":
            return False
        return _content_prompt(item.get("prompt"), item.get("origin"))
    if kind == "queue-operation" and r.get("operation") == "enqueue" and "content" in r:
        return _content_prompt(r["content"], r.get("origin"))
    return False


def _add_line(scan, line):
    if not line.strip():
        return scan
    try:
        r = json.loads(line)
    except (ValueError, RecursionError):
        return scan._replace(gap=True)
    prompt = record_prompt(r, scan.begun)
    started = scan.started
    if started is None and isinstance(r, dict):
        try:
            started = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError):
            pass
    begun = scan.begun or (isinstance(r, dict) and r.get("type") in ("user", "assistant"))
    return scan._replace(started=started, begun=begun, prompt=scan.prompt or prompt is True, gap=scan.gap or prompt is None)


def _anchor(f, offset):
    f.seek(max(0, offset - 256))
    return sha256(f.read(min(offset, 256))).hexdigest()


def prompt_evidence(file):
    """user_prompt says if anybody but AEM prompted in this transcript. It is absent when that is not certain.
    Only what was added since the last look is read."""
    try:
        with open(file, "rb") as f:
            st = os.fstat(f.fileno())
            scan = _scans.pop(file, None)
            if not scan or scan.identity != (st.st_dev, st.st_ino) or st.st_size < scan.offset or _anchor(f, scan.offset) != scan.anchor:
                scan = Scan((st.st_dev, st.st_ino))
            f.seek(scan.offset)
            end, rest = min(st.st_size, scan.offset + SCAN), b""
            offset = scan.offset
            while offset < end and not scan.prompt:
                line = f.readline()
                if not line.endswith(b"\n"):
                    rest = line             # still being written: judge it now, and read it again later
                    break
                offset += len(line)
                scan = _add_line(scan, line)
            scan = scan._replace(offset=offset, anchor=_anchor(f, offset))
    except OSError:
        return {}
    _scans[file] = scan
    while len(_scans) > SCANS:
        _scans.pop(next(iter(_scans)), None)
    seen = _add_line(scan, rest)
    out = {} if seen.started is None else {"session_started_at": seen.started}
    if seen.prompt:
        return {**out, "user_prompt": True}
    return out if seen.gap or offset + len(rest) < st.st_size else {**out, "user_prompt": False}
