"""Opt-in start of a connector's own assistants, each in a new shell window of the connector's tmux session.

launch.json names them. launched.json records each window, shell and process, so another start takes the verified ones
back and starts none twice. members.json then binds them as if their owner had started them. Nothing is ever stopped,
and no window is touched that this module did not open. Any doubt ends the start with a reason."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import time
import uuid

from agents import claude_probe, codex_layout, member_probe, remote_session, shell, terminal_windows
from agents.adapters import adapter
from agents.codex_input import _executable
from agents.remote_pane import scope
from agents.terminal import backend
from agents.terminal_launch import TmuxLaunch, own_program
from domain import remote
from domain.errors import No
from domain.values import PLAIN

WANTED, RECORDS, MEMBERS = "launch.json", "launched.json", "members.json"
AGENTS = ("claude", "codex")
PROMPT = 30         # seconds for the first prompt of a new shell
READY = 60          # seconds for an assistant to show its session. A first start can ask its owner something


def prepare(root):
    root = Path(root).resolve()
    remote_session.private(root)
    with _alone(root):
        wanted, records = _wanted(root), _read(root / RECORDS, {})
        if not records and os.path.lexists(root / MEMBERS):
            raise No(f"{MEMBERS} names sessions that --launch did not start. Use another connector folder")
        cfg, driver, caller = _terminal(wanted)
        server = backend(cfg).server()
        if not server:
            raise No("the terminal server is not available")
        for who in wanted:          # all commands are checked before the first window opens
            shell.command(cfg, who, str(root / who))
        starts = {who: _Start(root, who, wanted[who], cfg, driver, caller, server, records) for who in wanted}
        live = {who: start.attached() for who, start in starts.items()}
        titles = {title for _, title in driver.titles(caller[2])}
        if taken := [who for who in wanted if not live[who] and who in titles and not starts[who].row()]:
            raise No(f"this session already has a window named {taken[0]} that --launch did not open")
        for who, start in starts.items():
            if not live[who]:
                start.run()
        remote_session.write(root / MEMBERS, {who: start.bind() for who, start in starts.items()})


@contextmanager
def _alone(root):
    """The lock of the journal: no connector runs here, and no other start."""
    with open(root / "journal.lock", "a", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600)) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise No("another connector uses this folder") from None
        yield


def _read(path, default=None):
    try:
        found = json.loads(path.read_text())
    except FileNotFoundError:
        if default is None:
            raise No(f"{path.name} is missing in the connector folder") from None
        return default
    except ValueError:
        raise No(f"cannot read {path.name}") from None
    if not isinstance(found, dict):
        raise No(f"{path.name}: expected an object")
    return found


def _wanted(root):
    members = remote.fields(_read(root / WANTED), {"members": dict}, WANTED)["members"]
    if not members:
        raise No(f"{WANTED}: expected members")
    for who, item in members.items():
        remote.fields(item, {"agent": str, "model?": str}, f"{WANTED}: {who}")
        folder = root / who
        if not PLAIN.fullmatch(who) or item["agent"] not in AGENTS or not re.fullmatch(r"[\w./-]+", str(folder), re.A):
            raise No(f"{WANTED}: {who}: expected a plain name and folder, and one of {', '.join(AGENTS)}")
        if os.path.lexists(folder):
            remote_session.private(folder)
    return members


def _terminal(wanted):
    """Only the tmux session in which the connector itself runs."""
    repo = os.path.realpath(os.getcwd())
    if "#" in repo or ";" in repo or not repo.isprintable():
        raise No("invalid project directory")
    cfg = dict(meta=dict(project="connector", lead=["connector"], repo=repo, terminal=dict(adapter="tmux")),
               members={who: dict(item, name=who) for who, item in wanted.items()})
    driver = TmuxLaunch(cfg, terminal_windows.legacy_command)
    caller = driver.caller(None)
    if not caller:
        raise No("run this inside tmux. The assistants open in the same session")
    return cfg, driver, caller


def _identity(row, pid):
    birth = claude_probe.process_started(pid)
    try:
        image = _executable(pid)
    except OSError:
        return None
    return dict(pid=pid, birth=birth, image=image) if birth and not own_program(image) else None


class _Start:
    def __init__(self, root, who, item, cfg, driver, caller, server, records):
        self.root, self.who, self.item, self.cfg, self.driver = root, who, item, cfg, driver
        self.caller, self.server, self.records, self.folder = caller, server, records, root / who

    @property
    def record(self):
        return self.records.get(self.who)

    def save(self, **fields):
        self.records[self.who] = {**(self.record or {}), **fields}
        remote_session.write(self.root / RECORDS, self.records)

    def line(self):
        args = shell.command(self.cfg, self.who, str(self.folder))
        return shell.LaunchLine(self.cfg, self.who, str(self.folder), args, self.record["token"])

    def row(self):
        """The recorded window with the recorded shell, or None when there is none on this terminal server."""
        if not self.record or self.record["server"] != list(self.server):
            return None
        rows = [row for row in self.driver.panes() if row[4] == self.record["row"][4]]
        if not rows:
            return None
        shell_now = _identity(rows[0], int(rows[0][5])) if rows[0][6] == "0" else None
        if (len(rows) != 1 or rows[0][:7] != self.record["row"][:7] or not shell_now
                or self.record["shell"] not in (None, shell_now)):
            raise No(f"{self.who}: its recorded window changed. Look at it, nothing was typed")
        return rows[0]

    def job(self, row):
        root = int(row[5])
        pid = shell.foreground(root)
        return _identity(row, pid) if pid and pid != root else None

    def attached(self):
        """Whether the recorded assistant still runs in its own window."""
        if not self.record:
            return False
        row, job = self.row(), self.record.get("job")
        lives = job and claude_probe.process_started(job["pid"]) == job["birth"]
        now = self.job(row) if row else None
        if not row:
            if lives:
                raise No(f"{self.who}: its assistant runs, but not in its recorded window")
            if self.record.get("token") and not job:
                raise No(f"{self.who}: an earlier start was lost, and its window is not here. It may still run. "
                         f"If you are sure that it does not, remove {self.who} from {RECORDS}")
            return False
        if not now and not lives:   # it ended, or was never started. The line goes into the same shell
            if row[:3] != self.caller[:3]:
                raise No(f"{self.who}: its window is in another tmux session. Start from there, or close that window")
            return False
        if now and not job and self.record.get("token") and shell.launched(now["pid"], self.line()):
            self.save(job=now)      # an earlier start ended right after Enter
        elif not now or now != job:
            raise No(f"{self.who}: another program runs in its window")
        if self.record["item"] != self.item:
            raise No(f"{self.who}: it runs with other settings than {WANTED} has now. End it yourself first")
        return True

    def run(self):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        remote_session.private(self.folder)
        (self.folder / "status").mkdir(mode=0o700, exist_ok=True)
        row = self.row()
        if not row:
            spec = self.caller[:3], self.caller[7], self.who, self.cfg["meta"]["repo"]
            row = self.driver.open(self.caller, spec, {self.who})
            self.records.pop(self.who, None)
            self.save(row=row, server=list(self.server), shell=None)
        self.save(item=self.item, token=uuid.uuid4().hex, job=None, shell=self.record["shell"] or self._shell(row))
        line, parent = self.line(), self.record["shell"]
        self.driver.verify_shell(row[4], self.cfg["meta"]["repo"])
        prompt, fields = self._prompt(row, parent, "", PROMPT)
        if not self.driver.submit(row[4], line, fields, False):
            raise No(f"{self.who}: its shell changed before the start")
        _, fields = self._prompt(row, parent, prompt + line, 2)
        if not self.driver.submit(row[4], line, fields, True):
            raise No(f"{self.who}: its shell changed before Enter. The line may still be there")
        self.save(job=self._until(lambda: self._started(row, line), 5, "it did not start. Look at its window"))

    def _shell(self, row):
        def found():
            parent = _identity(row, int(row[5]))
            return parent if parent and os.path.basename(parent["image"]) in ("zsh", "bash") else None
        return self._until(found, 2, "its window has no zsh or bash")

    def _prompt(self, row, parent, typed, seconds):
        def found():
            if _identity(row, parent["pid"]) != parent:
                raise No(f"{self.who}: its shell ended")
            return self.driver.prompt(row, parent, typed)
        return self._until(found, seconds, "cannot verify its launch line. Enter was not sent" if typed else "its shell shows no empty prompt")

    def _started(self, row, line):
        """The same job twice, because a launcher can still exec its real program."""
        job = self.job(row)
        if job and shell.launched(job["pid"], line):
            time.sleep(.15)
            return job if self.job(row) == job else None

    def _until(self, look, seconds, why):
        end = time.monotonic() + seconds
        while not (found := look()):
            if time.monotonic() >= end:
                raise No(f"{self.who}: {why}")
            time.sleep(.1)
        return found

    def bind(self):
        find = self._claude if self.item["agent"] == "claude" else self._codex
        found = self._until(find, READY, "it runs, but shows no session yet. Answer what it asks in its window, then start again")
        if not self.attached():
            raise No(f"{self.who}: it ended during the start")
        return found

    def _claude(self):
        table, job = shell._processes(), self.record["job"]["pid"]
        def seat(pid):
            steps = 0
            while pid in table and pid != job and steps < 8:
                pid, steps = table[pid][0], steps + 1
            return (self.who if pid == job else None), steps
        top = claude_probe.tops(claude_probe.sessions, seat).get(self.who)
        if top:
            item = dict(pid=top["pid"], session=top["sessionId"])
            try:
                remote_session.Session(self.folder, self.who, **item)._registration()
            except No:
                return None
            return item

    def _codex(self):
        pane, tool = self.record["row"][4], adapter("codex")
        run = terminal_windows.legacy_command
        cfg = dict(self.cfg, members={self.who: dict(self.item, name=self.who, pane=pane)})
        try:
            with scope(self.folder):
                pid, birth, _ = tool.identity(run, cfg, pane, str(self.folder))
                env = list(map(os.fsdecode, codex_layout._invocation(pid)[1]))
                session = member_probe.codex_state(run, cfg, pane, folder=lambda: str(self.folder)).get("session")
        except (No, OSError, ValueError, LookupError, StopIteration):
            return None
        mine = [f"ENG_DIR={self.folder}", f"ENG_MEMBER={self.who}"]
        marks = sorted(entry for entry in env if entry.startswith(("ENG_DIR=", "ENG_MEMBER=")))
        if session and claude_probe.process_started(pid) == birth and marks == mine:
            return dict(agent="codex", pid=pid, session=session, pane=pane, terminal=self.cfg["meta"]["terminal"])
