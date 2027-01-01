"""Prestarted Codex and agy sessions in a terminal of the connector's machine. AEM's own guarded senders type to them.

Each session has a private local team folder with only itself. It was started with ENG_MEMBER and ENG_DIR of that folder."""
from contextlib import contextmanager
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from agents import codex_layout, codex_snapshot, member_probe, remote_transport, terminal, terminal_windows
from agents.adapters import adapter, ProbeIO
from agents.pane_timer import Shown
from agents.remote_session import Session, summary
from domain.errors import No
from domain.values import NO_ENTER

REFUSED = {2: "it is not idle and empty, or its terminal changed", 3: "it has no quota left", 4: "its terminal target is not verified"}
LIMIT = 12          # seconds for one delivery. The senders stop by themselves before that
PROOF = 3           # seconds for the session to show that it took the line, within that limit
PRIVATE = ("ENG_MEMBER", "ENG_DIR", "TMUX", "TMUX_PANE")
_BAD = (No, OSError, ValueError, LookupError, TypeError, AttributeError, StopIteration, RecursionError, subprocess.SubprocessError)


@contextmanager
def scope(folder):
    """The readers find the session's own records through this variable. The connector has one thread."""
    before = os.environ.get("ENG_DIR")
    os.environ["ENG_DIR"] = str(folder)
    try:
        yield
    finally:
        if before is None:
            del os.environ["ENG_DIR"]
        else:
            os.environ["ENG_DIR"] = before


class PaneSession(Session):
    def __init__(self, folder, who, agent, pid, session, pane, cfg):
        super().__init__(folder, who, pid, session)
        self.pane, self.cfg, self.adapter = pane, cfg, adapter(agent)
        self.server = terminal.backend(cfg).server()
        self.actions = Session.actions if self.adapter.member_sender and self.adapter.identity else ()
        probe = dict(codex=member_probe.codex_state, agy=member_probe.agy_state)[agent]
        if agent == "codex":
            probe = partial(probe, metrics=partial(codex_snapshot.observed_metrics, bound=(pid, self.birth, session)))
        self.tmux = terminal_windows.legacy_command
        self.timer = Shown(agent)
        self.io = ProbeIO(self.tmux, None, {agent: partial(probe, self.tmux, on_screen=self.timer.screen, folder=lambda: str(folder))})

    def _registration(self):
        """The process and conversation that the owner named, in the same pane of the same terminal server."""
        try:
            if not self.server or terminal.backend(self.cfg).server() != self.server:
                raise No("bound terminal changed")
            pid, birth, session = self.adapter.identity(self.tmux, self.cfg, self.pane, str(self.folder))
            marks = [os.fsdecode(entry).partition("=") for entry in codex_layout._invocation(pid)[1]]
            named = {name: [value for key, _, value in marks if key == name] for name in ("ENG_MEMBER", "ENG_DIR")}
        except _BAD:
            raise No("bound session unavailable") from None
        if (not self.birth or (pid, birth) != (self.pid, self.birth) or session not in (None, self.session)
                or named != {"ENG_MEMBER": [self.who], "ENG_DIR": [str(self.folder)]}):
            raise No("bound session changed")
        return pid, birth, session

    def look(self):
        with scope(self.folder):
            before = self._registration()
            seen = self.adapter.observe(self.io, self.cfg, self.pane, None)
            # Codex names its thread on the screen or in its own status. Without a name nobody knows which one it is.
            if (before[2] or seen.get("session")) != self.session or self._registration() != before:
                raise No("bound session changed")
        name = seen.get("session_name") if self.adapter.profile.name == "codex" else None
        return summary({**seen, **self.timer.fields()}, [self.pid, self.birth, self.session, self.pane, *self.server], session_name=name)

    def _submitted(self, since, end):
        """Look only, never type again. The proof must come from the session that was bound, also after it."""
        while time.monotonic() < end:
            try:
                with scope(self.folder):
                    if self.adapter.submitted(self.tmux, self.cfg, self.pane, str(self.folder), self.server, self.session, since):
                        return bool(self._registration())
            except _BAD:
                pass
            time.sleep(.1)
        return False

    def act(self, action, args):
        if action not in self.actions or args:
            return "unsupported action"
        try:
            if self.look()["state"] != "idle":
                return "session changed before delivery"
        except No:
            return "session changed before delivery"
        script, *options = self.adapter.member_sender
        options.extend(["--bound", json.dumps([self.pid, self.birth, self.session])])
        pinned = [self.adapter.sender_pid, str(self.pid)] if self.adapter.sender_pid else []
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / script), "--dir", str(self.folder), "--from", self.who, *options, *pinned]
        since, end = time.time(), time.monotonic() + LIMIT
        try:
            ran = subprocess.run(command, input=self.lines[action] + "\n", capture_output=True, text=True, timeout=LIMIT,
                                 env={name: value for name, value in os.environ.items() if name not in PRIVATE})
        except (OSError, subprocess.SubprocessError):
            return None
        if ran.returncode == 0:
            return True if not self.adapter.submitted or self._submitted(since, min(end, time.monotonic() + PROOF)) else None
        # Only the sender's own statement proves that no Enter was sent. An exit alone does not.
        refusal = REFUSED.get(ran.returncode) if ran.stdout.splitlines()[-1:] == [NO_ENTER] else None
        if control := remote_transport.current.get():
            control.note = f"{self.who}: {refusal or 'delivery unconfirmed'}"
        else:
            print(f"{self.who}: {re.sub('[^ -~]+', ' ', ran.stdout)[:300]}", file=sys.stderr, flush=True)       # stays on this machine
        return refusal
