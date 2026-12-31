"""What a running job shows: its last output and its processes. The shim writes it, everybody else calls read()."""
from collections import deque
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import NamedTuple

from views.cells import ago

LINES, LINE_BYTES, NAMES = 5, 300, 10
SAVE_EVERY, LOOK_EVERY = 1, 5   # seconds
STALE = 60                      # without a newer snapshot nobody watches the processes any more
ROUNDING = 1 if sys.platform.startswith("linux") else 0       # there ps calculates the start time anew each time
UNKNOWN = "unknown, the process list could not be read"
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")


class Process(NamedTuple):
    pid: int
    parent: int
    group: int
    started: float
    name: str

    def same(self, other):
        """A process ID can be used again, so the start time counts too."""
        return other is not None and self.pid == other.pid and abs(self.started - other.started) <= ROUNDING


def processes():
    """{pid: process} without zombies, or None when the list can't be read."""
    try:
        found = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart=,comm="], capture_output=True, timeout=2,
                               text=True, errors="replace", env={**os.environ, "LC_ALL": "C"})
        if found.returncode:
            return None  # A partial list cannot prove that the group is empty.
        table = {}
        for row in found.stdout.splitlines():
            pid, parent, group, state, *born, name = row.split(None, 9)
            if state[0] != "Z":
                started = time.mktime(time.strptime(" ".join(born), "%a %b %d %H:%M:%S %Y"))
                table[int(pid)] = Process(int(pid), int(parent), int(group), started, os.path.basename(name.strip()))
        return table or None
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return None


def family(table, root):
    """The process group of root and all living descendants of its members, by pid."""
    found = {pid: p for pid, p in table.items() if p.group == root}
    added = True
    while added:
        added = {pid: p for pid, p in table.items() if pid not in found and p.parent in found}
        found.update(added)
    return found


def clean(raw):
    text = _ESCAPE.sub("", raw.decode(errors="replace")).rstrip("\r").rpartition("\r")[2]
    return "".join(c if c.isprintable() else " " for c in text).strip()


def label(name, pid, started, now):
    return f"{clean(name.encode(errors='replace'))[:40]} (pid {pid}, {ago(now - started)})"


class Progress:
    """The state of one run. It is replaced as a whole, so a reader never sees half of it."""
    def __init__(self, log):
        self.path = Path(log).with_suffix(".progress")
        self.last_output, self.lines, self.partial = None, deque(maxlen=LINES), b""
        self.known, self.survivors, self.ssh = {}, [], False
        self.dirty, self.saved, self.looked = True, float("-inf"), float("-inf")

    def output(self, chunk):
        """Keep the last lines that have text. The log may have reached its limit long ago."""
        self.last_output, self.dirty = time.time(), True
        first, *more = chunk.split(b"\n")
        self.partial = self.redrawn(self.partial + first)
        for part in more[-LINES * 4:]:
            self.end_line()
            self.partial = self.redrawn(part)

    @staticmethod
    def redrawn(line):
        """Only what follows the last carriage return is still to be seen."""
        text = line.rstrip(b"\r")
        return text.rpartition(b"\r")[2][:LINE_BYTES] + line[len(text):][:1]

    def end_line(self):
        if text := clean(self.partial):
            self.lines.append(text)
        self.partial = b""

    def look(self, root):
        """The living processes of the job, or None. One that left the family stays known by its ID and start time."""
        table = processes()
        self.looked = time.monotonic()
        if table is None:
            return None
        found = family(table, root)
        same = {pid: table[pid]._replace(started=p.started) for pid, p in self.known.items() if p.same(table.get(pid))}
        self.known = {**found, **same}          # with the start time of the first look
        self.dirty = True
        return found

    def tick(self, root):
        now = time.monotonic()
        if now - self.looked >= LOOK_EVERY:
            self.look(root)
        if self.dirty and now - self.saved >= SAVE_EVERY:
            self.save()

    def finish(self, ssh, unknown):
        """The run is over. What is still alive is no longer watched. Without a last look nothing is claimed."""
        now = time.time()
        self.survivors = [UNKNOWN] if unknown else names(
            [label(p.name, p.pid, p.started, now) for p in oldest(self.known.values())])
        self.ssh = ssh or any(p.name == "ssh" for p in self.known.values())
        self.known = {}
        self.save()

    def save(self):
        last = clean(self.partial)
        data = dict(at=time.time(), last_output=self.last_output, lines=[*self.lines, *([last] if last else [])][-LINES:],
                    children=[[p.name, p.pid, p.started] for p in oldest(self.known.values())], survivors=self.survivors,
                    ssh=self.ssh or any(p.name == "ssh" for p in self.known.values()))
        self.dirty, self.saved = False, time.monotonic()
        temp = self.path.with_suffix(".progress-new")
        try:
            temp.write_text(json.dumps(data))
            temp.replace(self.path)
        except OSError:
            self.dirty = True           # a full disk must not stop the job


def oldest(found):
    return sorted(found, key=lambda p: (p.started, p.pid))


def names(labels):
    return labels if len(labels) <= NAMES else [*labels[:NAMES], f"and {len(labels) - NAMES} more"]


def read(log_path):
    """{} without a snapshot. Otherwise last_output, lines, children, survivors and ssh."""
    try:
        data, now = json.loads(Path(log_path).with_suffix(".progress").read_text()), time.time()
        children = data["children"] if now - data["at"] <= STALE else []
        return dict(last_output=data["last_output"], lines=data["lines"], survivors=data["survivors"], ssh=data["ssh"],
                    children=names([label(*child, now) for child in children]))
    except (OSError, ValueError, KeyError, TypeError):
        return {}
