"""Append new and updated issue IDs to a preseeded monitor log."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

STATE = Path("tickets.state.json")
NEW, UPDATED = "New tickets ", "Updated tickets "


def timestamp(text):
    """Normalize list timestamps to UTC, preserving subsecond order."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?"
                         r"(Z|[+-]\d\d:[0-5]\d)?", text, re.ASCII)
    if not match:
        raise ValueError
    zone = match[3] if match[3] and match[3] != "Z" else "+00:00"
    at = datetime.fromisoformat(match[1] + zone).astimezone(timezone.utc)
    return at.replace(tzinfo=None).isoformat() + "." + (match[2] or "").ljust(9, "0") + "Z"


def known_ids(text, pattern):
    if not text.endswith("\n"):
        raise ValueError
    seen = set()
    for index, line in enumerate(text.splitlines()):
        if not index and line == "Baseline":
            continue
        headers = (NEW, UPDATED) if index else ("Baseline ",)
        header = next((h for h in headers if line.startswith(h)), None)
        if not header:
            raise ValueError
        ids = line[len(header):].split()
        if not ids or not all(map(pattern.fullmatch, ids)) or (header == UPDATED and not seen.issuperset(ids)):
            raise ValueError
        seen.update(ids)
    return seen


def restore(text):
    """Recover only the missing suffix if the last append was interrupted."""
    try:
        saved = json.loads(STATE.read_text(encoding="ascii"))
    except FileNotFoundError:
        return {}, ""
    times, start, batch = saved["updated"], saved["offset"], saved["append"]
    if (not isinstance(times, dict) or type(start) is not int or not 0 <= start <= len(text)
            or not isinstance(batch, str) or not batch.startswith(text[start:])):
        raise ValueError
    return times, batch[len(text) - start:]


def record(current, pattern):
    # The log inode stays fixed. Hold its lock across both files and flush before unlocking.
    with open(os.open("tickets.log", os.O_RDWR | os.O_APPEND), "r+b") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        text = log.read().decode("ascii")
        times, pending = restore(text)
        seen = known_ids(text + pending, pattern)
        if not seen.issuperset(times) or any(timestamp(t) != t for t in times.values()):
            raise ValueError
        new, edits = [], []
        changed = False
        for key in sorted(current, key=lambda k: int(pattern.fullmatch(k)[1])):
            if key in times and current[key] <= times[key]:
                continue
            if key not in seen:
                new.append(key)
            elif key in times:
                edits.append(key)
            times[key] = current[key]
            changed = True
        if changed:
            for header, ids in ((NEW, new), (UPDATED, edits)):
                if ids:
                    pending += header + " ".join(ids) + "\n"
            temp = STATE.with_suffix(".tmp")
            temp.write_text(json.dumps(dict(updated=times, offset=len(text), append=pending)), encoding="ascii")
            temp.replace(STATE)
        if pending:
            log.write(pending.encode("ascii"))
            log.flush()


def poll():
    config = json.loads(Path("ticket_config.json").read_text())
    cli, project, prefix = (config[key] for key in ("cli", "project", "prefix"))
    if not os.path.isabs(cli) or not isinstance(project, str) or not project.strip():
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", prefix):
        raise ValueError
    pattern = re.compile(re.escape(prefix.removesuffix("-")) + r"-([0-9]+)")
    result = subprocess.run([cli, "call", "tasks", "tm", "--cmd=list", "--type=issue",
                             "--proj=" + project, "--limit=1000"],
                            capture_output=True, timeout=10, check=True)
    data = json.loads(result.stdout)
    issues = data["issues"]
    if (not isinstance(issues, list) or len(issues) >= 1000 or data.get("error") or data.get("errors")
            or data.get("ok", True) is not True or data.get("truncated", False) is not False
            or data.get("has_more", False) is not False or data.get("total", len(issues)) != len(issues)):
        raise ValueError
    current = {}
    for issue in issues:
        key, at = issue["id"], timestamp(issue["updated_at"])
        if not pattern.fullmatch(key) or issue["project_id"] != project or current.get(key, at) != at:
            raise ValueError
        current[key] = at
    record(current, pattern)


def refuse(reason):
    print(f"Ticket poll refused: {reason}", file=sys.stderr)
    sys.exit(126)


if __name__ == "__main__":
    if not sys.flags.isolated:
        refuse("run with Python -I")
    if sys.argv[1:] != ["poll-tickets"]:
        refuse("expected exactly poll-tickets")
    if Path.cwd() != Path(__file__).resolve().parent:
        refuse("run from the wrapper directory")
    try:
        poll()
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError):
        sys.exit("Ticket poll failed")
