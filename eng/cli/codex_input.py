"""Deliver one fixed eng line to a verified, idle Codex composer."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import codex, codex_input, codex_layout, codex_queue, terminal_codex
from agents.terminal import Target
from agents.claude_probe import pin as claude_pin, process_started
from agents.codex_input import ForegroundConflict, ForegroundHelper, ForegroundMissing, Refused
from domain.config import ConfigValidator
from domain.errors import No
from domain.values import ActionKind, DeliveryStage, FixedLine, NO_ENTER, PANE, PLAIN
from engine.member_placement import pane_claims
from store.db import DatabaseError, read_server_pin
from views.cells import cells, clean


_LIMIT = 9
_PROCESS_REOBSERVE_DELAY = 0.04
_PROCESS_REOBSERVE_LIMIT, _HELPER_WAIT = 0.25, 1.0
_PASTE_SETTLE = 0.6
_SUBMISSION_WAIT = 1.5
_LOCK_DIR = Path("/tmp") / f"eng-codex-input-{os.geteuid()}"
_PROGRAM = str(Path(__file__).resolve().parents[1] / "eng.py")
_MAX_LINE = 4096


@contextmanager
def _pane_lock(server_pid, started, pane):
    """Hold a stable lock for one pane of one live terminal server."""
    if not server_pid.isdecimal() or not started.isdecimal() or not PANE.fullmatch(pane):
        raise Refused("invalid terminal identity for delivery lock")
    _LOCK_DIR.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(_LOCK_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refused("delivery lock directory permissions are unsafe")
        name = f"{server_pid}-{started}-{pane}"
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise Refused("delivery lock file is unsafe")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("another delivery is already using this pane", 2) from None
        yield
    finally:
        # Retain the inode so a concurrent opener always contends on the same file.
        os.close(fd)


class Delivery:
    def __init__(self, folder, who, lead, pid, deadline):
        self.folder, self.who, self.lead, self.pid, self.deadline = folder, who, lead, pid, deadline
        self.attempted, self.project, self.stage = False, "", DeliveryStage.BEFORE_PASTE
        self.env = terminal_codex.sender_environment()

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("delivery timed out")
        return remaining

    def run(self, *words, limit=_LIMIT):
        return subprocess.run(words, capture_output=True, text=True, encoding="utf-8", check=True,
                              timeout=min(limit, self.remaining()), env=self.env).stdout

    def probes(self, panes, *, limit=_LIMIT):
        table = codex_input.process_table(lambda *words: self.run(*words, limit=limit))
        probes, reasons = {}, {}
        for pane, fields in panes.items():
            self.remaining()
            try:
                if not fields[3] or not fields[4]:
                    raise ForegroundMissing("pane process or tty is unverified")
                found = codex_input.foreground(int(fields[3]), fields[4].removeprefix("/dev/"), table)
                probes[pane] = *found, codex_input.member_markers(found[0])
                if not probes[pane][2]:
                    reasons[pane] = ForegroundMissing("its environment shows no name")
            except (ForegroundMissing, ForegroundConflict, OSError) as error:
                reasons[pane] = error
        return probes, reasons

    def member_placement(self, panes, members, *, limit=_LIMIT):
        probes, reasons = self.probes(panes, limit=limit)
        matches = pane_claims(members, {}, {pane: seen[2] for pane, seen in probes.items()}, members.keys(), {}, claude_pin).get(self.who, set())
        return probes, matches, reasons

    def placement(self, panes, cfg, expected):
        leads, members = cfg["meta"].get("lead_panes", {}), cfg["members"]
        if self.lead:
            if cfg["meta"].get("lead_agents", {}).get(self.who) not in (None, "codex"):
                raise Refused("configured lead assistant is not Codex")
            pane = leads.get(self.who)
            if pane not in panes or self.who not in cfg["meta"]["lead"] or list(leads.values()).count(pane) != 1:
                raise Refused("lead has no unique configured pane pin")
            probes, reasons = self.probes({pane: panes[pane]})
            if pane not in probes:
                raise Refused("pane has no unique foreground Codex process", cause=reasons[pane])
            return pane, probes[pane], (pane,)

        if self.who not in members:
            raise Refused("unknown member")
        if members[self.who].get("agent") not in (None, "codex"):
            raise Refused("configured member assistant is not Codex")
        probes, matches, reasons = self.member_placement(panes, members)
        missing = {pane for pane, error in reasons.items() if isinstance(error, ForegroundMissing)}
        if not expected and not matches and missing and len(missing) == len(reasons) and self.remaining() > _PROCESS_REOBSERVE_DELAY:
            time.sleep(_PROCESS_REOBSERVE_DELAY)
            until = time.monotonic() + _PROCESS_REOBSERVE_LIMIT
            probes, fresh, reasons = self.member_placement(panes, members, limit=_PROCESS_REOBSERVE_LIMIT)
            if time.monotonic() < until and fresh <= missing and all(isinstance(e, ForegroundMissing) for e in reasons.values()):
                matches = fresh
        if len(matches) != 1:
            cause = (not matches and expected and reasons.get(expected.pane[2])) or ForegroundConflict(f"{len(matches)} panes show its name")
            raise Refused("member has no unique foreground Codex environment placement", cause=cause)
        pane = next(iter(matches))
        if pane in leads.values():
            raise Refused("member placement conflicts with a configured lead pane")
        return pane, probes[pane], (members[self.who],)

    def resolve(self, expected=None, *, require_managed=False):
        with open(Path(self.folder, "team.json"), encoding="utf-8") as source:
            cfg = json.load(source)
        if ConfigValidator.validate(cfg):
            raise Refused("team settings are invalid")
        if require_managed:
            member = cfg["members"].get(self.who, {})
            if member.get("agent") != "codex" or member.get("manage_context") is not True:
                raise Refused("/compact requires a managed Codex member", 6)
        self.project = cfg["meta"]["project"]
        pin = read_server_pin(self.folder, timeout=min(0.3, self.remaining()))
        if not pin or len(pin) != 2 or not all(isinstance(p, str) and p.isdecimal() for p in pin):
            raise Refused("team has no saved terminal server pin")
        terminal = terminal_codex.connect(cfg, self.run, self.remaining)
        if expected and terminal != expected.terminal:
            raise Refused("configured terminal changed")
        if expected and tuple(pin) != expected.pane[:2]:
            raise Refused("terminal server does not match its pin")
        panes = terminal.panes(pin)
        pane, (native, chain, markers), settings = self.placement(panes, cfg, expected)
        fields = panes[pane]
        terminal.eligible(fields)
        if self.pid is not None and native != self.pid:
            raise Refused("foreground Codex PID does not match")
        try:
            for parent in chain[1:]:
                self.remaining()
                markers.update(codex_input.member_markers(parent))
            identities = tuple((pid, process_started(pid)) for pid in (chain[-1], native))
            if not all(start for _, start in identities):
                raise OSError("no start time")
        except OSError as error:
            raise Refused("pane process identity unavailable", cause=error) from error
        if markers - {self.who}:
            raise Refused("pane has conflicting environment identities")
        return Target(terminal, settings, fields, identities)

    def screen(self, target, *, selection_y=None, stable=False):
        return target.terminal.screen(target.pane, selection_y, stable)

    def capture(self, target, *, selection_y=None):
        geometry, screen = self.screen(target, selection_y=selection_y, stable=True)
        return codex_layout.captured_frame(screen, geometry, self.lead, lambda: codex_layout.declared(target.processes[-1][0], self.env),
                                           None if selection_y is not None else lambda y: self.capture(target, selection_y=y))

    def recheck(self, target, stage):
        """See the target again exactly as verified. An uncertain look is repeated once, or until a helper ends."""
        until, looks = time.monotonic() + _HELPER_WAIT, 0
        while True:
            try:
                if self.resolve(target) == target:
                    return
                raise Refused("team placement or process changed")
            except Refused as error:
                helper = isinstance(error.__cause__, ForegroundHelper)
                looks += not helper
                again = time.monotonic() < until if helper else error.uncertain() and looks < 2
                if not again or self.remaining() <= _PROCESS_REOBSERVE_DELAY:
                    raise Refused(f"{error} ({stage})", error.code) from None
            time.sleep(_PROCESS_REOBSERVE_DELAY)

    def send(self, target, frame=None, line=None):
        # Enter uses the verified pane identity without the pre-paste geometry.
        geometry = tuple(map(str, (frame.y, frame.x, frame.width, frame.height))) if frame else ()
        self.attempted = True
        target.terminal.send(target.pane, geometry, line)

    def bound_frame(self, target, bound):
        frame = self.capture(target)
        if bound is not None:
            footer = frame.footer()
            if not footer or not footer.thread_id or [*target.processes[-1], footer.thread_id] != bound:
                raise Refused("bound Codex process or thread changed", 2)
        return frame

    def check_enter(self, target, bound):
        self.recheck(target, "before Enter")
        rows = self.screen(target)[1].splitlines() if bound is None else self.bound_frame(target, bound).rows
        if codex.approval(rows):
            raise Refused("an approval dialog is open before Enter")

    def deliver(self, line, target, *, reset=None, bound=None):
        idle = self.bound_frame(target, bound)
        footer = idle.idle()
        if not footer:
            raise Refused("Codex composer is not recognizably idle and empty", 2)
        labelled = line.labelled(self.project)
        if 2 + cells(labelled) < idle.width - 1:        # history cannot identify a wrapped line, so a narrow pane gets no label
            line = labelled
        self.stage = DeliveryStage.QUEUE
        if reset is None and codex_queue.deliver(self, target, idle, footer, line):
            return True
        self.stage = DeliveryStage.BEFORE_PASTE
        if 2 + cells(line) >= idle.width - 1:
            raise Refused("fixed line may wrap in this pane")
        if line == "/clear" and footer.unverified:
            raise Refused("the thread ID in the footer cannot be verified, so a new chat cannot be either", 2)
        if line == "/clear" and idle.fresh():
            raise Refused("a new chat cannot be verified from an already blank chat")
        self.recheck(target, "before typing")
        if self.capture(target) != idle:
            raise Refused("Codex composer changed before typing", 2)
        if reset is not None:
            thread, ready, _ = reset
            if footer.thread_id != thread or not ready() or self.capture(target) != idle:
                raise Refused("lead checkpoint changed before paste")
        self.send(target, idle, line)
        self.stage = DeliveryStage.BEFORE_ENTER
        if self.remaining() <= _PASTE_SETTLE:
            raise Refused("not enough time to settle Codex paste input before Enter")
        time.sleep(_PASTE_SETTLE)
        self.check_enter(target, bound)
        draft = None
        if reset is not None:
            thread, _, authorized = reset
            draft = self.capture(target)
            footer = draft.footer()
            if (not footer or footer.thread_id != thread or not footer.ready or draft.active_job(draft=True)
                    or draft.checkpoint_prompts() != idle.checkpoint_prompts()
                    or not 0 <= draft.y < len(draft.rows) or draft.rows[draft.y] != "› " + line
                    or draft.x != cells(line) + 2 or self.capture(target) != draft or not authorized()):
                raise Refused("lead checkpoint or composer changed before Enter")
        self.stage = DeliveryStage.SUBMISSION
        if draft is None:
            self.send(target)
        else:
            self.send(target, draft)
        self.verify_submission(target, clearing=line == "/clear" and idle)
        return False

    def verify_submission(self, target, *, clearing):
        """For a clear, clearing is the frame before it."""
        check = (lambda frame: frame.cleared(clearing)) if clearing else codex_input.Frame.submitted
        until = self.deadline if clearing else min(self.deadline, time.monotonic() + _SUBMISSION_WAIT)
        while until - time.monotonic() > 0.12:
            try:
                if check(shown := self.capture(target)):
                    if not clearing:
                        return
                    self.recheck(target, "after /clear")
                    if check(again := self.capture(target)) and again.footer().thread_id == shown.footer().thread_id:
                        return
                    break
            except codex_layout.PlaceholderRedraw:
                pass  # Observe again from the start of the check. Enter was already sent.
            time.sleep(0.08)
        if clearing:
            raise Refused("a new blank Codex chat could not be verified")
        raise Refused("Codex did not show an empty composer after Enter")


def _stdin(deadline):
    raw = b""
    while len(raw) <= _MAX_LINE:
        if not select.select([sys.stdin], [], [], max(0, deadline - time.monotonic()))[0]:
            raise Refused("timed out reading fixed stdin line", 6)
        chunk = os.read(sys.stdin.fileno(), _MAX_LINE + 1 - len(raw))
        if not chunk:
            return raw.removesuffix(b"\n").decode("utf-8")
        raw += chunk
    raise Refused("fixed stdin line is too long", 6)


def fixed_line(raw, folder, who, lead):
    actions = (ActionKind.COMPACT, ActionKind.WAKE_LEAD, ActionKind.INBOX) if lead else (
        ActionKind.CLEAR, ActionKind.COMPACT, ActionKind.NEXT, ActionKind.SAVE, ActionKind.STOP, ActionKind.INBOX)
    for action in actions:
        fixed = FixedLine(action, who, program=_PROGRAM, folder=folder)
        if fixed == raw and clean(fixed) == fixed:
            return fixed
    raise Refused("stdin is not an allowed fixed line", 6)


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--dir", required=True)
    p.add_argument("--from", dest="who", required=True)
    p.add_argument("--lead", action="store_true", help="allow /compact and the fixed notices line on the configured lead pane")
    p.add_argument("--pid", type=int, help="require this foreground Codex PID")
    p.add_argument("--bound", type=json.loads, help="require the connector's process, birth token and thread")
    args = p.parse_args()
    delivery = Delivery(os.path.realpath(args.dir), args.who, args.lead,
                        args.pid, time.monotonic() + _LIMIT)
    try:
        if not PLAIN.fullmatch(args.who) or (args.pid is not None and args.pid <= 0):
            raise Refused("invalid identity or PID", 6)
        line = fixed_line(_stdin(delivery.deadline), delivery.folder, args.who, args.lead)
        target = delivery.resolve(require_managed=True) if line == "/compact" and not args.lead else delivery.resolve()
        with _pane_lock(*target.pane[:3]):
            queued = delivery.deliver(line, target, bound=args.bound)
    except (Refused, No, OSError, ValueError, TypeError, DatabaseError, subprocess.SubprocessError) as error:
        if args.lead:
            timed_out = isinstance(error, subprocess.TimeoutExpired) or time.monotonic() >= delivery.deadline
            print((DeliveryStage.TIMEOUT if timed_out else delivery.stage).value, file=sys.stderr)
        message, code = (str(error), error.code) if isinstance(error, Refused) else (
            "could not verify the fixed line, team, process, or terminal pane", 4)
        if delivery.attempted:
            print(f"Delivery could not be confirmed. Do not retry automatically. {message}")
            return 5
        print(message)
        if code in (2, 3, 4):
            print(NO_ENTER)
        return code
    print("queued" if queued else "typed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
