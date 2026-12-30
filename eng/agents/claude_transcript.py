"""Read recent Claude transcript context, cache expiry and turn durations."""

import json
import time
from datetime import datetime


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


def last_step(is_compact_user, spin, /, file):
    """The context and the end of the cache after the last answer of the model, and when somebody last asked it.
    Only the end of the file is read. If nobody asked in it, its first time counts: it was before that."""
    lines = transcript_tail(file)
    out, asked_found, events = {}, False, []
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
            if "used" in out and asked_found and at < cutoff - spin_turn:
                break
            if (r.get("type") == "attachment" and isinstance(r.get("attachment"), dict)
                    and r["attachment"].get("type") == "queued_command"):
                if str(r["attachment"].get("prompt") or "").strip() == "/compact":
                    continue
                events.append((at, "ask"))
                if not asked_found:
                    out["asked"], asked_found = at, True
                continue
            said = r["message"]
            if r["type"] == "user":
                if is_compact_user(r, said.get("content")):
                    continue
                if not any(p["type"] == "tool_result" for p in said["content"] if isinstance(p, dict)):
                    events.append((at, "ask"))
                    if not asked_found:
                        out["asked"], asked_found = at, True
                    continue
            if not asked_found:
                out["asked"] = at
            if r["type"] != "assistant" or said.get("model") == "<synthetic>":
                continue
            events.append((at, "ans"))
            if "used" in out:
                continue
            usage = said["usage"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        out.update(answer_context(usage, said.get("model"), at))
    if events:
        out.update(turn_stats(events, cutoff, spin_turn))
    return out


def transcript_tail(file):
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - (4 << 20)))
        return reversed(f.read().split(b"\n"))


def compact_context(out, record):
    if "used" not in out:
        post = (record.get("compactMetadata") or {}).get("postTokens")
        out["used"] = int(post) if isinstance(post, (int, float)) and not isinstance(post, bool) else 0


def answer_context(usage, model, at):
    short = (usage.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")
    kinds = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    return dict(used=sum(usage.get(key) or 0 for key in kinds), model=model, cache_ends=at + (300 if short else 3600))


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
