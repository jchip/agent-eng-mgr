"""Read Codex frames and verify the native foreground process in a tmux pane."""

import ctypes
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple, Optional

if __name__ == "__main__":
    # Preserve the adapter command used by team settings.
    script = Path(__file__).resolve().parents[1] / "cli" / "codex_input.py"
    os.execv(sys.executable, [sys.executable, str(script), *sys.argv[1:]])

from agents import codex, codex_startup
from agents.codex_startup import AGENTS_HINT, LOCATION


_PROMPT = "› "
_PLACEHOLDER = _PROMPT + "Ask Codex to do anything"
_ACTIVE_STATUS = re.compile(
    r"(?:[•←] )?(?:[1-9][0-9]* background terminals? running(?: · /ps to view · /stop to close)?|"
    r"(?:\[[0-9:]+\] )?(?:[0-9]+[hms] )*timer running|side[- ]chat(?: · .+)?|"
    r"press enter to confirm(?: or esc to cancel)?)", re.I
)
_BRANCH = re.compile(r"[\w./@-]+")
_NATIVE = re.compile(r"codex(?:-(?:aarch64|x86_64)-(?:apple-darwin|unknown-linux-(?:gnu|musl)))?")
_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_SGR_PARAMETER = re.compile(r"(?:38|48|58);(?:2;[0-9]+;[0-9]+;[0-9]+|5;[0-9]+)|[0-9]+")
THREAD_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_UUID = re.compile(THREAD_ID)


class Refused(Exception):
    def __init__(self, message, code=4, cause=None):
        super().__init__(f"{message}: {str(cause) or cause.__doc__}" if cause else message)
        self.code, self.__cause__ = code, cause

    def uncertain(self):
        """The process may only have been observed badly. A denied or conflicting observation is certain."""
        return isinstance(self.__cause__, (ForegroundMissing, OSError)) and not isinstance(self.__cause__, PermissionError)


class Footer(NamedTuple):
    model: str
    context_left: Optional[int]
    location: tuple
    shortcuts: bool
    thread_id: Optional[str] = None     # only from a layout that the process declares
    ready: Optional[bool] = None        # None if no layout declares it: only then can shortcuts prove idle
    unverified: Optional[str] = None    # a UUID of unknown meaning


class Frame(NamedTuple):
    rows: tuple
    y: int
    x: int
    width: int
    height: int
    lead: bool = False
    layout: Optional[tuple] = None
    native_placeholder: bool = False
    process: Optional[list] = None

    def footer(self):
        """Read known status fields immediately below the composer."""
        tail = codex.separated(self.rows, self.y, self.width)[self.y + 1:]
        if self.layout and (declared := self.layout.read(tail)):
            return declared
        if not 0 <= self.y < len(self.rows):
            return None
        tail = codex.below_composer(tail)
        tail = tail[1:] if tail and not tail[0] else tail
        if not 1 <= len(tail) <= 3 or any(not row for row in tail):
            return None
        fields = [field for row in tail for field in codex._FIELDS.split(row.strip())]
        hints = [field.lower() for field in fields]
        shortcuts = hints.count(codex._SHORTCUTS)
        if shortcuts > 1:
            return None
        if AGENTS_HINT in hints:
            if hints[-2:] != [AGENTS_HINT, codex._SHORTCUTS]:
                return None
            fields = fields[:-2]
        else:
            fields = [field for field in fields if field.lower() != codex._SHORTCUTS]
        threads = [field for field in fields if _UUID.fullmatch(field)]
        if len(threads) > 1:
            return None
        thread = None
        # In the legacy location/branch layout, the branch itself can look like a UUID.
        if threads and not (len(fields) == 4 and LOCATION.fullmatch(fields[1]) and threads[0] == fields[2]):
            thread = threads[0]
            fields.remove(thread)
        location = ()
        if len(fields) == 4 and LOCATION.fullmatch(fields[1]) and _BRANCH.fullmatch(fields[2]):
            location = tuple(fields[1:3])
            fields = [fields[0], fields[3]]
        models = [field.lower() for field in fields if codex._MODEL.fullmatch(codex._EFFORT.sub("", field.lower()))]
        contexts = [int(m[1] or m[2]) for field in fields if (m := codex._CONTEXT.fullmatch(field.lower()))]
        if len(fields) == 2 and len(models) == len(contexts) == 1 and contexts[0] <= 100:
            return Footer(models[0], contexts[0], location, bool(shortcuts), unverified=thread)
        if self.lead is True and len(fields) == len(models) == 1 and not contexts and AGENTS_HINT not in hints:
            return Footer(models[0], None, (), bool(shortcuts), unverified=thread)
        return None

    def _empty_composer(self):
        return 0 <= self.y < len(self.rows) and self.x == 2 and self.rows[self.y] in ("›", _PLACEHOLDER)

    def idle(self):
        footer = self.footer()
        if not footer or not (footer.ready or footer.shortcuts and footer.ready is None) or not self._empty_composer():
            return None
        if footer.ready and self.rows[self.y] == _PLACEHOLDER and not self.native_placeholder:
            return None
        rows = codex.separated(self.rows, self.y, self.width)
        if self.active_job():
            return None
        rows = (*rows[:self.y], "›", *rows[self.y + 1:]) if footer.ready else rows
        return footer if codex.observe("\n".join(rows), self.y, self.x, False)["state"] == "idle" else None

    def checkpoint_prompts(self):
        """Visible user prompts above the composer, skipping the selected clear suggestion."""
        history = self.rows[:self.y]
        return tuple(prompt for i in range(len(history))
                     if (prompt := codex._history_message(history, i)) is not None
                     and not prompt.startswith("/clear  "))

    def active_job(self, *, draft=False):
        # Only the UI directly above the composer can describe an active job.
        rows = codex.separated(self.rows, self.y, self.width)
        above = [row.strip() for row in rows[max(0, self.y - (8 if draft else 3)):self.y] if row.strip()]
        if draft:
            return any(_ACTIVE_STATUS.fullmatch(row) for row in above)
        if above and above[-1].startswith("└ Tip: "):
            above.pop()
        return bool(above and _ACTIVE_STATUS.fullmatch(above[-1]))

    def submitted(self):
        if not self._empty_composer():
            return False
        return bool(self.idle()) or codex.observe("\n".join(self.rows), self.y, self.x, False, width=self.width)["state"] == "busy"

    def fresh(self, *, allow_no_local=True):
        footer = self.idle()
        if not footer or self.rows[self.y] != _PLACEHOLDER:
            return False
        separated = codex.separated(self.rows, self.y, self.width)
        return codex_startup.fresh(self, separated, footer, allow_no_local=allow_no_local)

    def cleared(self, previous):
        """A blank startup view. A thread seen before must have given way to another one."""
        before = previous.footer().thread_id
        return (self.fresh(allow_no_local=before is not None)
                and (before is None or self.footer().thread_id not in (None, before)))


def _ancestors(pid, parents):
    seen = set()
    while pid in parents and pid not in seen:
        yield pid
        seen.add(pid)
        pid = parents[pid][0]


def _mac_args(pid):
    # KERN_PROCARGS2 returns argc, the executable path, padding, argv and env.
    sysctl = ctypes.CDLL(None, use_errno=True).sysctl
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t()
    if sysctl(mib, 3, None, ctypes.byref(size), None, 0) or not 4 <= size.value <= 2 ** 20:
        raise OSError(ctypes.get_errno(), "process arguments unavailable")
    data = ctypes.create_string_buffer(size.value)
    if sysctl(mib, 3, data, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "process arguments changed")
    raw = data.raw[:size.value]
    argc = int.from_bytes(raw[:4], sys.byteorder, signed=True)
    args = raw[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")
    if not 1 <= argc < len(args):
        raise OSError("unreadable process arguments")
    return args[:argc], args[argc:]


def member_markers(pid):
    if sys.platform == "darwin":
        _, env = _mac_args(pid)
    elif sys.platform.startswith("linux"):
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    else:
        raise OSError("process environment unavailable on this platform")
    return {value.decode("utf-8", "replace") for entry in env for key, _, value in [entry.partition(b"=")]
            if key == b"ENG_MEMBER" and value}  # AEM explicitly clears the marker for a lead.


def _executable(pid):
    if sys.platform == "darwin":
        path = ctypes.create_string_buffer(4096)
        if not ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidpath(pid, path, len(path)):
            raise OSError(ctypes.get_errno(), "foreground executable unavailable")
        return os.fsdecode(path.value)
    return os.readlink(f"/proc/{pid}/exe")


def darwin_ttys():
    """Match the kernel terminal device number to a real pseudoterminal node."""
    devices = {}
    with os.scandir("/dev") as entries:
        for entry in entries:
            if not re.fullmatch("ttys[0-9]+", entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISCHR(info.st_mode):
                devices[info.st_rdev] = entry.name
    return devices


def process_table(run):
    """{pid: (parent, group, foreground group, terminal name)}. On macOS ps would look up the name for each process,
    which takes most of its time when many terminals are open. The device number costs nothing."""
    names = darwin_ttys() if sys.platform == "darwin" else None
    table = {}
    for row in run("ps", "-axww", "-o", f"pid=,ppid=,pgid=,tpgid=,{'tty' if names is None else 'tdev'}=").splitlines():
        pid, parent, group, foreground, tty = row.split()
        if names is not None:
            tty = names.get(os.makedev(*map(int, tty.split("/"))), "??") if "/" in tty else "??"
        table[int(pid)] = int(parent), int(group), int(foreground), tty
    return table


class ForegroundMissing(ValueError):
    """No complete Codex job is visible in the process list."""


class ForegroundConflict(ValueError):
    """The foreground job is inconsistent or ambiguous."""


class ForegroundHelper(ForegroundConflict):
    """A child of Codex shares its foreground job."""


def foreground(root, tty, table):
    """Return the native PID and its pane ancestry without reading any environment."""
    if root not in table:
        raise ForegroundMissing
    _, _, group, root_tty = table[root]
    if root_tty != tty:
        raise ForegroundConflict
    if group <= 0:
        raise ForegroundMissing
    job = {pid for pid, (_, pgid, fg, at) in table.items() if pgid == fg == group and at == tty}
    if not job:
        raise ForegroundMissing
    candidates = []
    for pid in job:
        chain = tuple(_ancestors(pid, table))
        if root not in chain:
            raise ForegroundConflict if table[chain[-1]][0] in (0, *chain) else ForegroundMissing
        if _NATIVE.fullmatch(os.path.basename(_executable(pid))):
            candidates.append((pid, chain[:chain.index(root) + 1]))
    if not candidates:
        raise ForegroundMissing
    if len(candidates) != 1:
        raise ForegroundConflict
    extra = job.difference(candidates[0][1])
    if extra:
        helpers = all(candidates[0][0] in _ancestors(pid, table) for pid in extra)
        raise ForegroundHelper if helpers else ForegroundConflict
    return candidates[0]
