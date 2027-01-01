"""Observe log waits outside the writer lock and apply only current observations."""
from functools import partial
import os
import time

from store import loop_notices, loop_tasks
from store.state import value
from .logs import LogFailure, failure_pattern, log_info, scan_log, scan_tracked


def _cursor(wait):
    return tuple(wait.get(key) for key in ("id", "pos", "anchor", "log_info"))


def observe(waits, now):
    out = {}
    for key, wait in waits.items():
        tag = wait.get("fail_marker")
        scanner = partial(scan_log, failure=failure_pattern(tag)) if tag else None
        pos, hit, line, anchor = scan_tracked(wait["file"], wait["pos"], wait["matches"], wait.get("anchor"), scanner)
        info = log_info(wait["file"], tail=hit is None and now >= wait["by"])
        out[key] = _cursor(wait), pos, hit, line, anchor, info
    return out


def apply(db, scanned, now):
    untils = dict(value(db, "untils") or {})
    changed = False
    for key, wait in list(untils.items()):
        task = loop_tasks.dispatch_target(db, wait["task"])
        if not task or task["state"] != "RUNNING" or task["member"] != wait["member"]:
            del untils[key]
            changed = True
            continue
        if wait.get("ended"):
            continue
        before = wait.copy()
        found = scanned.get(key)
        if found and found[0] == _cursor(wait):
            _, wait["pos"], hit, line, wait["anchor"], info = found
            previous = wait.get("log_info")
            if info != previous:
                if {k: v for k, v in info.items() if k != "last"} != previous:
                    wait["changed_at"] = now
                wait["log_info"] = info
            if isinstance(hit, LogFailure):
                wait.update(ended="failed", ended_at=now, exit_code=hit.code, line=line)
            elif hit is not None:
                wait.update(ended="matched", ended_at=now, matched=hit, line=line)
            if not wait.get("ended") and now >= wait["by"]:
                wait.update(ended="timeout", ended_at=now)
        changed |= before != wait
    if changed:
        value(db, "untils", untils)


def _short(text, size):
    return repr(text[:size] + "…" if len(text) > size else text)


def diagnostics(wait, *, tail=False):
    """Show only bounded criteria and metadata. Raw log contents are reserved for timeout."""
    matches = ", ".join(_short(text, 40) for text in wait["matches"][:4])
    if len(wait["matches"]) > 4:
        matches += f" (+{len(wait['matches']) - 4} more)"
    text = f"matches {matches}"
    if tag := wait.get("fail_marker"):
        text += f", failure marker {tag}"
    info = wait.get("log_info") or {}
    mtime = info.get("mtime")
    if mtime is not None:
        observed = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
        text += f". Last log change {observed}"
    else:
        text += f". Log {info.get('status', 'unavailable')}"
    if tail and "last" in info:
        text += f". Last line {_short(info['last'], 160)}"
    return text


def reason(wait, hm):
    log = _short(os.path.basename(wait["file"]), 80)
    if wait["ended"] == "timeout":
        return f"wait on {log} timed out at {hm(wait['by'])}"
    if wait["ended"] == "failed":
        return f"wait on {log} ended with exit code {wait['exit_code']}"
    return f"wait on {log} matched {_short(wait['matched'], 80)}"


def notices(db, now, tell, hm):
    for wait in (value(db, "untils") or {}).values():
        ended = wait.get("ended")
        if ended in ("timeout", "failed"):
            kind, text = ended, reason(wait, hm)
        elif (not ended and now < wait["by"] and (minutes := wait.get("stall_after"))
              and now - wait.get("changed_at", wait["at"]) >= minutes * 60):
            kind = "stall"
            text = f"wait on {_short(os.path.basename(wait['file']), 80)} has seen no log change for at least {minutes} min"
        else:
            continue
        who, task = wait["member"], wait["task"]
        key = f"until-{kind} {who} {task} {wait['id']}"
        if not loop_notices.exists(db, key):
            tell("NOW", key, who, task, f"{text}. {diagnostics(wait, tail=kind == 'timeout')}")


def handoff(wait, hm):
    no, path = wait["task"], wait["file"]
    if wait["ended"] == "matched":
        text = f"matched {_short(wait['matched'], 160)} in {path}"
    elif wait["ended"] == "failed":
        text = f"log ended with exit code {wait['exit_code']} ({path})"
    else:
        text = f"timed out at {hm(wait['by'])} ({path})"
    lines = [f"WAIT ENDED: task {no} {text}"]
    if wait["ended"] in ("failed", "matched"):
        lines.append(f"Line: {wait['line']!r}")
    lines.append(diagnostics(wait, tail=wait["ended"] == "timeout"))
    return lines
