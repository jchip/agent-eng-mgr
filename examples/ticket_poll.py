"""A hosted command wrapper that records new issue IDs in a preseeded log."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys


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
    if not isinstance(issues, list) or len(issues) >= 1000 or data.get("error") or data.get("truncated"):
        raise ValueError
    current = {}
    for issue in issues:
        match = pattern.fullmatch(issue["id"])
        if not match or issue["project_id"] != project:
            raise ValueError
        current[issue["id"]] = int(match[1])

    # Open without O_CREAT. Read and append under the same lock.
    with open(os.open("tickets.log", os.O_RDWR | os.O_APPEND), "r+", encoding="ascii") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        lines = log.readlines()
        if not lines:
            raise ValueError
        seen = set()
        for index, line in enumerate(lines):
            if not index and line == "Baseline\n":
                continue
            header = "New tickets " if index else "Baseline "
            if not line.startswith(header) or not line.endswith("\n"):
                raise ValueError
            ids = line[len(header):].split()
            if not ids or not all(map(pattern.fullmatch, ids)):
                raise ValueError
            seen.update(ids)
        fresh = sorted(current.keys() - seen, key=current.get)
        if fresh:
            log.write("New tickets " + " ".join(fresh) + "\n")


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
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        sys.exit("Ticket poll failed")
