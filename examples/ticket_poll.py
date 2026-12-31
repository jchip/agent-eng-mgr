"""Signal a command monitor when non-closed issues change."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

STATE = Path("tickets.state.json")
MARKER = "Ticket poll"


def timestamp(text):
    """Normalize list timestamps to UTC, preserving subsecond order."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?"
                         r"(Z|[+-]\d\d:[0-5]\d)?", text, re.ASCII)
    if not match:
        raise ValueError
    zone = match[3] if match[3] and match[3] != "Z" else "+00:00"
    at = datetime.fromisoformat(match[1] + zone).astimezone(timezone.utc)
    return at.replace(tzinfo=None).isoformat() + "." + (match[2] or "").ljust(9, "0") + "Z"


def restore(pattern):
    try:
        saved = json.loads(STATE.read_text(encoding="ascii"))
    except FileNotFoundError:
        return {}, False
    if not isinstance(saved, dict) or saved.keys() not in ({"updated"}, {"updated", "offset", "append"}):
        raise ValueError
    legacy = "offset" in saved
    if legacy and (type(saved["offset"]) is not int or saved["offset"] < 0 or not isinstance(saved["append"], str)):
        raise ValueError
    times = saved["updated"]
    if not isinstance(times, dict) or any(not pattern.fullmatch(key) or timestamp(at) != at for key, at in times.items()):
        raise ValueError
    return times, legacy


def record(current, pattern):
    # Lock a stable inode because the state file itself is replaced.
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        times, save = restore(pattern)
        changed = []
        for key in sorted(current, key=lambda k: (int(pattern.fullmatch(k)[1]), k)):
            at, status = current[key]
            if key in times and at <= times[key]:
                continue
            times[key] = at
            save = True
            if status != "closed":
                changed.append(key)
        if save:
            temp = STATE.with_suffix(".tmp")
            temp.write_text(json.dumps({"updated": times}), encoding="ascii")
            temp.replace(STATE)
        if changed:
            print(MARKER, *changed, flush=True)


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
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True)
    data = json.loads(result.stdout)
    issues = data["issues"]
    if not isinstance(issues, list) or len(issues) >= 1000:
        raise ValueError
    total = data.get("total", len(issues))
    if (data.get("error") or data.get("errors") or type(total) is not int or total != len(issues)
            or data.get("ok", True) is not True or data.get("truncated", False) is not False
            or data.get("has_more", False) is not False):
        raise ValueError
    current = {}
    for issue in issues:
        key, at = issue["id"], timestamp(issue["updated_at"])
        status = issue["status"]
        if not isinstance(status, str) or not status.strip():
            raise ValueError
        row = at, status.strip().lower()
        if not pattern.fullmatch(key) or issue["project_id"] != project or current.get(key, row) != row:
            raise ValueError
        current[key] = row
    record(current, pattern)


def refuse(reason):
    print(f"{MARKER} refused ({reason})")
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
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print(f"{MARKER} failed")
        sys.exit(1)
