"""One connector with a Claude socket, a Codex terminal and an agy terminal. Programs with those names stand in, on a private tmux server."""
from contextlib import closing, redirect_stderr
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_agy_quota_view import NOW, quota
from test_eng import Case, eng
import loop
from agents import agy_delivery, remote_display, remote_pane, remote_session
from agents.claude_probe import process_started
from agents.remote_connector import Connector
from cli import remote
from domain.values import FixedLine, NO_ENTER
from engine import chat, member_placement, ready_assignment, remote_hub, task_activity
from engine.delivery_workers import DeliveryWorkers
from engine.event_queue import EventQueue
from engine.round_delivery import SendRoute
from private_tmux import PrivateTmux
from store.state import value
import test_remote_members

THREAD = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
LAYOUT = 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
RULE = "─" * 230
AGY_FOOTER = "? for shortcuts    Example Model · medium"
SCOPE = ("TMUX", "TMUX_PANE", "ENG_MEMBER", "ENG_DIR", "CODEX_HOME", "CODEX_SQLITE_HOME")
LIFECYCLE = Path(eng.__file__).with_name("agents") / "lifecycle.py"
# Draws the frames in the folder FRAMES around what was typed. The composer is on row 3. A file "stuck" keeps a sent line there.
# A program "hook" runs after each Enter.
FIXTURE = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <unistd.h>
static void show(const char *name) {
    char data[8192];
    FILE *f = fopen(name, "r");
    fwrite(data, 1, fread(data, 1, sizeof data, f), stdout);
    fclose(f);
}
int main(void) {
    struct termios tty;
    char buf[1024] = "";
    if (chdir(getenv("FRAMES"))) return 1;
    tcgetattr(0, &tty);
    tty.c_lflag &= ~(ECHO | ICANON);
    tcsetattr(0, TCSANOW, &tty);
    setvbuf(stdout, NULL, _IOFBF, 16384);
    show("empty");
    fflush(stdout);
    for (int c; (c = getchar()) != EOF; fflush(stdout)) {
        if (c == '\r' || c == '\n') {
            FILE *f = fopen("sent", "a");
            fprintf(f, "%s\n", buf);
            fclose(f);
            if (access("stuck", F_OK)) { memset(buf, 0, sizeof buf); show("empty"); }
            fflush(stdout);
            if (!access("hook", X_OK) && system("./hook")) return 1;
        } else if (c == 21) {
            memset(buf, 0, sizeof buf);
            show("empty");
        } else if (strlen(buf) + 1 < sizeof buf) {
            buf[strlen(buf)] = c;
            show("before");
            fputs(buf, stdout);
            show("after");
            printf("\033[3;%zuH", strlen(buf) + 3);
        }
    }
}
'''


def frames(agent, session):
    if agent == "agy":
        top, end = f"\033[2J\033[Hold conversation\r\n{RULE}\r\n> ", f"\r\n{RULE}\r\n{AGY_FOOTER}"
        return dict(empty=f"{top}{end}\033[3;3H", before=top, after=end)
    top, end = "\033[2J\033[H• Previous answer\r\n\r\n› ", f"\r\n\r\n  gpt-0.1-sample high · Context 37% left · {session} · Ready"
    return dict(empty=f"{top}\033[2mAsk Codex to do anything\033[22m{end}\r\n  ? for shortcuts\033[3;3H", before=top, after=end)


class Terminals(Case):
    """self.root is the home of the connector's user. Each session has its own private folder there."""
    sessions = dict(cora=("codex", THREAD), gil=("agy", "talk-1"))

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        if not (compiler := shutil.which("cc")) or not shutil.which("tmux"):
            raise unittest.SkipTest("needs cc and tmux")
        cls.programs = Path(temporary.name).resolve()
        subprocess.run([compiler, "-x", "c", "-", "-o", str(cls.programs / "codex")], input=FIXTURE, text=True, check=True, timeout=30)
        shutil.copy(cls.programs / "codex", cls.programs / "agy")

    def terminal(self):
        self.tmux = PrivateTmux(env={**dict.fromkeys(SCOPE), "HOME": str(self.root)})
        self.addCleanup(self.tmux.close)
        self.tmux.run("new-session", "-d", "-x", "240", "-y", "24", "cat")
        self.items, self.shown = {}, {}
        for who in self.sessions:
            self.open(who)

    def open(self, who, **env):
        """Start a session as its owner would, and give what members.json needs to name it."""
        agent, session = self.sessions[who]
        folder = self.root / who
        if agent == "agy":          # its hooks write only below the workspace
            folder = self.root / "work/.temp/eng-mgr"
            (self.root / "work/.git").mkdir(parents=True, exist_ok=True)
        for part in ([folder.parent] if agent == "agy" else []) + [folder]:
            part.mkdir(mode=0o700, exist_ok=True)
        self.shown[who] = shown = self.root / f"{who}.frames"
        shown.mkdir(exist_ok=True)
        for name, text in frames(agent, session).items():
            (shown / name).write_text(text)
        words = ["-c", LAYOUT] if agent == "codex" else []
        env = {"ENG_MEMBER": who, "ENG_DIR": folder, "FRAMES": shown, **env}
        options = [word for name, text in env.items() for word in ("-e", f"{name}={text}")]
        pane, pid = self.tmux.run("new-window", "-d", "-P", "-F", "#{pane_id} #{pane_pid}", *options,
                                  str(self.programs / agent), *words).split()
        self.until(lambda: "›" in self.screen(pane) or RULE in self.screen(pane))
        self.items[who] = dict(agent=agent, pid=int(pid), session=session, pane=pane, folder=str(folder),
                               terminal=dict(adapter="tmux", socket=self.tmux.socket))
        if agent == "agy":
            self.owner(who, session)
            self.hook(who, session)

    def hook(self, who, session, event="PreInvocation", before="", **payload):
        """agy's hook after an Enter, through AEM's own recorder."""
        payload = dict(conversationId=session, hookEventName=event, workspacePaths=[str(self.root / "work")], **payload)
        file = self.shown[who] / "hook"
        file.write_text(f"#!/bin/sh\n{before}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(LIFECYCLE))} agy >/dev/null <<'END'\n"
                        f"{json.dumps(payload)}\nEND\n")
        file.chmod(0o700)

    def owner(self, who, session, pid=None):
        """What the status line of agy leaves. test_agy_owner proves that part."""
        pid = pid or self.items[who]["pid"]
        status = Path(self.items[who]["folder"], "status")
        status.mkdir(mode=0o700, exist_ok=True)
        file = status / f"agy-{pid}.owner.json"
        file.write_text(json.dumps(dict(conversation_id=session, birth=process_started(pid))))
        file.chmod(0o600)

    def turn_ends(self, who):
        """agy reports the end of its turn. Until then it is busy."""
        if who == "gil":
            self.hook(who, self.items[who]["session"], "Stop", fullyIdle=True)
            subprocess.run([str(self.shown[who] / "hook")], check=True, timeout=10)
            self.hook(who, self.items[who]["session"])

    def screen(self, pane):
        return self.tmux.run("capture-pane", "-p", "-t", pane)

    def until(self, read, seconds=12):
        end = time.monotonic() + seconds
        while not (result := read()):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        return result

    def sent(self, who):
        file = self.shown[who] / "sent"
        return file.read_text().splitlines() if file.exists() else []


class Panes(Terminals):
    """The driver alone, in this process."""

    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        env = {k: v for k, v in os.environ.items() if k not in SCOPE}
        patcher = patch.dict(os.environ, {**env, "HOME": str(self.root)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.terminal()

    def bind(self, who, **changed):
        (self.root / "members.json").write_text(json.dumps({who: {**self.items[who], **changed}}))
        return remote_session.bound(self.root, remote._pane_session)[who]

    def act(self, driver, action="next"):
        with redirect_stderr(io.StringIO()) as local:
            result = driver.act(action, {})
        return result, local.getvalue()

    def test_each_offered_command_is_typed_once_and_nothing_else(self):
        for who in self.sessions:
            with self.subTest(who=who):
                driver = self.bind(who)
                self.assertEqual(driver.actions, ("next", "inbox"))
                seen = driver.look()
                self.assertEqual(seen["state"], "idle")
                self.assertIn("model", seen)
                self.assertNotIn("used", seen)          # neither screen shows a count of tokens
                for action in driver.actions:
                    self.assertEqual(self.act(driver, action), (True, ""))
                    self.turn_ends(who)
                self.assertEqual([FixedLine.unlabelled(line) for line in self.sent(who)],
                                 [driver.lines[action] for action in driver.actions])
                for action, args in (("clear", {}), ("save", {}), ("stop", {}), ("next", {"text": "sample"})):
                    self.assertEqual(driver.act(action, args), "unsupported action")
                self.assertEqual(len(self.sent(who)), 2)

    def test_a_draft_is_refused_and_a_lost_confirmation_is_uncertain(self):
        for who in self.sessions:
            with self.subTest(who=who):
                driver = self.bind(who)
                self.tmux.run("send-keys", "-t", self.items[who]["pane"], "-l", "my draft")
                self.until(lambda: "my draft" in self.screen(self.items[who]["pane"]))
                self.assertEqual(self.act(driver)[0], "session changed before delivery")
                # The sender itself refuses it too, and says that no Enter was sent.
                with patch.object(driver, "look", return_value=dict(state="idle")):
                    result, local = self.act(driver)
                self.assertEqual(result, remote_pane.REFUSED[2])
                self.assertTrue(local)
                self.assertEqual(self.sent(who), [])
                self.tmux.run("send-keys", "-t", self.items[who]["pane"], "Enter")
                self.until(lambda: self.sent(who))
                self.turn_ends(who)
                if who == "cora":           # the line stays in the composer. The Codex sender looks for that
                    (self.shown[who] / "stuck").touch()
                    self.assertIsNone(self.act(driver)[0])
                else:                       # the agy sender knows only whether the terminal took the key
                    with patch.dict(os.environ, PATH=f"{self.losing_enter()}:{os.environ['PATH']}"):
                        self.assertIsNone(self.act(driver)[0])
                self.assertEqual(len(self.sent(who)), 2)        # the Enter arrived, once

    def test_agy_needs_its_own_report_and_an_empty_composer(self):
        """The sender says that the terminal took Enter. That alone is never a delivery."""
        mine, other = self.items["gil"]["session"], "talk-2"
        driver = self.bind("gil")
        folder = Path(self.items["gil"]["folder"])
        birth = json.dumps(process_started(self.items["gil"]["pid"]))
        owner = folder / f"status/agy-{self.items['gil']['pid']}.owner.json"
        moved = f"printf '%s' '{{\"conversation_id\": \"{other}\", \"birth\": {birth}}}' > {owner}"
        cases = dict(nothing=None, draft=dict(), end=dict(event="Stop", fullyIdle=False), start=dict(event="SessionStart"),
                     other=dict(session=other), moved=dict(before=moved), proof=dict())
        for count, (name, hook) in enumerate(cases.items(), 1):
            with self.subTest(name):
                (self.shown["gil"] / "hook").unlink()
                stuck = self.shown["gil"] / "stuck"
                if hook is not None:
                    self.hook("gil", **{"session": mine, **hook})
                if name == "draft":
                    stuck.touch()
                result = self.act(driver)[0]
                self.assertIs(result, True if name == "proof" else None)
                self.assertEqual(len(self.sent("gil")), count)          # typed once, whatever came of it
                if name == "draft":
                    self.assertIn("eng.py next", self.screen(self.items["gil"]["pane"]))
                    self.assertEqual(self.act(driver)[0], "session changed before delivery")
                    stuck.unlink()
                    (self.shown["gil"] / "hook").unlink()
                    self.tmux.run("send-keys", "-t", self.items["gil"]["pane"], "C-u")      # a person clears it
                    self.until(lambda: "eng.py next" not in self.screen(self.items["gil"]["pane"]))
                self.owner("gil", mine)
                self.hook("gil", mine)
                self.turn_ends("gil")

    def test_an_older_report_of_agy_proves_nothing(self):
        driver = self.bind("gil")
        subprocess.run([str(self.shown["gil"] / "hook")], check=True, timeout=10)
        args = driver.tmux, driver.cfg, driver.pane, str(driver.folder), driver.server, driver.session
        self.assertTrue(driver.adapter.submitted(*args, time.time() - 5))
        with self.assertRaises(ValueError):
            driver.adapter.submitted(*args, time.time())

    def losing_enter(self):
        """A tmux that sends Enter and then fails."""
        folder = self.root / "bin"
        folder.mkdir()
        (folder / "tmux").write_text(f'''#!/bin/sh
{shutil.which("tmux")} "$@" || exit
case "$*" in *Enter*) exit 1;; esac
''')
        (folder / "tmux").chmod(0o700)
        return folder

    def test_only_the_explicit_statement_of_the_sender_is_a_refusal(self):
        driver = self.bind("cora")
        for code, out, expected in ((0, "sent", True), (2, "busy\n" + NO_ENTER, remote_pane.REFUSED[2]),
                                    (3, "no quota\n" + NO_ENTER, remote_pane.REFUSED[3]), (4, "x\n" + NO_ENTER, remote_pane.REFUSED[4]),
                                    (2, "busy", None), (2, NO_ENTER + "\nmore", None), (5, "x\n" + NO_ENTER, None), (1, "", None)):
            with self.subTest(code=code, out=out), patch.object(remote_pane.subprocess, "run") as run, \
                    patch.dict(os.environ, dict.fromkeys(remote_pane.PRIVATE, "central")), \
                    patch.object(driver, "look", return_value=dict(state="idle")):
                run.return_value = subprocess.CompletedProcess([], code, out, "")
                self.assertEqual(self.act(driver)[0], expected)
                self.assertEqual(run.call_args[0][0][-2:], ["--pid", str(self.items["cora"]["pid"])])
                self.assertFalse(set(run.call_args[1]["env"]) & set(remote_pane.PRIVATE))
        for error in (subprocess.TimeoutExpired("x", 1), OSError()):
            with patch.object(remote_pane.subprocess, "run", side_effect=error), patch.object(driver, "look", return_value=dict(state="idle")):
                self.assertIsNone(self.act(driver)[0])

    def test_evidence_that_does_not_match_is_refused_before_any_key(self):
        for who, peer in (("cora", "gil"), ("gil", "cora")):
            other = OTHER if who == "cora" else "talk-2"
            for changed in (dict(pid=os.getpid()), dict(pane=self.items[peer]["pane"]), dict(session=other),
                            dict(agent=self.items[peer]["agent"])):
                with self.subTest(who=who, changed=changed):
                    def used():
                        driver = self.bind(who, **changed)
                        driver.look()
                    self.no("bound session", used)
            self.assertEqual(self.sent(who), [])

    def test_the_conversation_that_agy_names_is_checked_at_the_binding(self):
        self.no("bound session changed", self.bind, "gil", session="talk-2")

    def test_a_session_started_for_another_member_or_folder_is_refused(self):
        for who in self.sessions:
            for name in ("ENG_MEMBER", "ENG_DIR"):
                with self.subTest(who=who, mark=name):
                    self.tmux.run("kill-pane", "-t", self.items[who]["pane"])
                    self.open(who, **{name: "other" if name == "ENG_MEMBER" else self.root / "other"})
                    self.no("bound session changed", self.bind, who)
            self.assertEqual(self.sent(who), [])

    def sender_refuses(self, driver, before):
        """The change happened after the connector's last good look, before its child saw the pane."""
        sent, screen = self.sent(driver.who), self.screen(driver.pane)
        with patch.object(driver, "look", return_value=before):
            result, _ = self.act(driver)
        self.assertEqual(self.sent(driver.who), sent)
        self.assertEqual(self.screen(driver.pane), screen)
        self.assertIn(result, remote_pane.REFUSED.values())

    def test_a_session_that_changes_after_the_binding_is_refused(self):
        for who in self.sessions:
            with self.subTest(who=who):
                driver = self.bind(who)
                seen = driver.look()
                if who == "cora":
                    for name, text in frames("codex", OTHER).items():
                        (self.shown[who] / name).write_text(text)
                    self.tmux.run("send-keys", "-t", self.items[who]["pane"], "Enter")
                    self.until(lambda: OTHER in self.screen(self.items[who]["pane"]))
                else:
                    self.owner(who, "talk-2")
                before = self.sent(who)
                self.no("bound session changed", driver.look)
                self.assertEqual(self.act(driver)[0], "session changed before delivery")
                self.assertEqual(self.sent(who), before)
                self.sender_refuses(driver, seen)

    def test_a_session_that_changes_during_the_reading_is_refused(self):
        driver = self.bind("gil")
        real = driver.adapter

        def observe(*args):
            seen = real.observe(*args)
            self.owner("gil", "talk-2")
            return seen
        driver.adapter = SimpleNamespace(observe=observe, identity=real.identity)
        self.no("bound session changed", driver.look)

    def test_a_new_process_in_the_same_pane_is_not_the_bound_one(self):
        for who in self.sessions:
            with self.subTest(who=who):
                driver = self.bind(who)
                seen = driver.look()
                pane = self.items[who]["pane"]
                # The same marks, session and pane. Only the process is another one.
                marks = [f"ENG_MEMBER={who}", f"ENG_DIR={self.items[who]['folder']}", f"FRAMES={self.shown[who]}"]
                words = ["-c", LAYOUT] if who == "cora" else []
                self.tmux.run("respawn-pane", "-k", "-t", pane, *(w for m in marks for w in ("-e", m)),
                              str(self.programs / self.items[who]["agent"]), *words)
                pid = int(self.until(lambda: self.tmux.run("display-message", "-p", "-t", pane, "#{pane_pid}").strip()))
                self.assertNotEqual(pid, self.items[who]["pid"])
                if who == "gil":
                    self.owner(who, self.items[who]["session"], pid)
                self.until(lambda: self.screen(pane).strip())
                self.no("bound session changed", driver.look)
                self.assertEqual(self.act(driver)[0], "session changed before delivery")
                self.assertEqual(self.sent(who), [])
                self.items[who]["pid"] = pid
                self.assertEqual(self.bind(who).look()["state"], "idle")        # nothing else was wrong
                self.sender_refuses(driver, seen)

    def test_a_restarted_terminal_server_is_refused(self):
        driver = self.bind("cora")
        with patch.object(remote_pane.terminal, "backend") as backend:
            backend.return_value.server.return_value = ["1", "2"]
            self.no("bound session unavailable", driver.look)
        self.assertEqual(driver.look()["state"], "idle")

    def test_reported_model_and_tokens_reach_the_status_but_no_other_field(self):
        driver = self.bind("gil")
        file = Path(self.items["gil"]["folder"], "status/agy-talk-1.json")
        file.write_text(json.dumps(dict(conversation_id="talk-1", workspace=dict(project_dir=str(self.root / "work")), agent_state="working",
                                        email="sample@example.com", name="other", session_name="other", model=dict(display_name="Sample One"),
                                        context_window=dict(total_input_tokens=4321))))
        file.chmod(0o600)
        seen = driver.look()
        seen.pop("session")
        self.assertNotIn("session_name", seen)
        self.assertEqual({key: seen.get(key) for key in ("state", "model", "used", "email", "conversation_id")},
                         dict(state="busy", model="Sample One", used=4321, email=None, conversation_id=None))
        self.assertEqual(self.act(driver)[0], "session changed before delivery")
        codex = remote_session.summary(dict(state="idle", context_used_tokens=99, tail="private", name="other", session_name="other"), [])
        self.assertEqual(codex, dict(state="idle", used=99, session="[]"))

    def test_the_local_dashboard_knows_the_pane_and_the_wire_does_not(self):
        for who, percent in (("cora", 37), ("gil", None)):
            shown, sent = [], []
            display = remote_display.Snapshot(dict(host="sample.example", team="Sample"), shown.append)
            connector = Connector(self.root / f"{who}.json", {who: self.bind(who)}, dashboard=display)
            self.addCleanup(connector.close)
            connector.connect(sent.append)
            connector.beat()
            row = shown[-1]["members"][who]
            self.assertEqual([row[key] for key in ("assistant", "pid", "pane", "terminal", "percent")],
                             [self.items[who]["agent"], self.items[who]["pid"], self.items[who]["pane"], "tmux", percent])
            status, = [message for message in sent if message["type"] == "status"]
            self.assertFalse({"effort", "percent", "pane", "pid"} & status.keys())

    def test_only_a_new_assistant_is_named_in_the_hello(self):
        sent = []
        connector = Connector(self.root / "journal.json", dict(gil=self.bind("gil")))
        self.addCleanup(connector.close)
        connector.connect(sent.append)
        self.assertEqual(sent[0]["members"]["gil"]["agent"], "agy")
        self.assertEqual(connector._agent(SimpleNamespace(adapter=remote_pane.adapter("claude"))), {})

    def test_agy_without_its_own_evidence_is_refused_until_it_reports(self):
        for file in Path(self.items["gil"]["folder"], "status").iterdir():
            file.unlink()
        self.no("bound session unavailable", self.bind, "gil")
        self.owner("gil", "talk-1")
        self.assertEqual(self.bind("gil").look()["state"], "idle")

    def test_two_agy_sessions_of_one_conversation_are_ambiguous(self):
        driver = self.bind("gil")
        self.owner("gil", "talk-1", os.getpid())
        self.no("bound session unavailable", driver.look)

    def test_a_folder_of_another_team_or_connector_is_left_alone(self):
        folder = Path(self.items["cora"]["folder"])
        for name in ("team.json", "eng.db"):
            (folder / name).write_text("{}")
            self.no("another team", self.bind, "cora")
            self.assertEqual((folder / name).read_text(), "{}")
            (folder / name).unlink()
        (folder / remote.LOCAL).write_text(json.dumps(dict(connector="/other", member="cora")))
        self.no("another connector", self.bind, "cora")
        self.assertFalse((folder / "team.json").exists())

    def test_a_local_team_folder_keeps_its_own_commands(self):
        folder = self.root / "folder"
        folder.mkdir()
        self.assertFalse(remote.local(folder))
        (folder / remote_session.CLAIM).touch()
        self.assertTrue(remote.local(folder))
        (folder / "team.json").touch()
        self.assertFalse(remote.local(folder))
        (folder / remote.LOCAL).touch()
        self.assertTrue(remote.local(folder))

    def test_an_agent_without_a_sender_or_evidence_offers_nothing(self):
        for missing in ("member_sender", "identity"):
            real = remote_pane.adapter("codex")
            with patch.object(remote_pane, "adapter", return_value=replace(real, **{missing: None})):
                driver = remote_pane.PaneSession(self.root / "cora", "cora", "codex", self.items["cora"]["pid"], THREAD,
                                                 self.items["cora"]["pane"], dict(meta=dict(terminal=self.items["cora"]["terminal"])))
            self.assertEqual(driver.actions, ())


class Mixed(Terminals):
    """The central team, one connector process and all three assistants."""
    start, stop, status_of, receive = (getattr(test_remote_members.Members, name) for name in ("start", "stop", "status", "receive"))

    def setUp(self):
        super().setUp()
        cfg = eng.team()
        ada = {k: v for k, v in cfg["members"]["ada"].items() if k != "pane"}
        cfg["members"] = dict(ada=ada, ben=cfg["members"]["ben"], cora=dict(ada, name="cora", agent="codex"), gil=dict(ada, name="gil", agent="agy"))
        cfg["remotes"] = {"box": {"host": "second", "members": {who: ["next", "inbox"] for who in ("ada", "cora", "gil")}}}
        eng.config("lead", json.dumps(cfg))
        self.cfg = cfg
        with eng.data() as db:
            value(db, "mode", "live")

    def status(self):
        return self.status_of()

    def launch(self):
        self.terminal()
        file = self.root / "members.json"
        file.write_text(json.dumps({**json.loads(file.read_text()), **self.items}))
        return test_remote_members.Members.launch(self)

    def states(self):
        with eng.data() as db:
            return remote_hub.status(db, self.cfg["remotes"], time.time())

    def ready(self, *, agy_only=False):
        if agy_only:
            self.sessions = {"gil": self.sessions["gil"]}
            self.cfg["members"].pop("cora")
            self.cfg["remotes"]["box"]["members"].pop("cora")
            eng.config("lead", json.dumps(self.cfg))
        self.start(timeout=30)
        self.until(lambda: {s["state"] for s in self.states().values()} == {"idle"})

    def cli(self, who, *args, refused=False):
        folder, self.worker = self.worker, Path(self.items[who]["folder"])
        try:
            return test_remote_members.Members.cli(self, *args, refused=refused)
        finally:
            self.worker = folder

    def test_one_connector_serves_all_three(self):
        self.ready()
        tasks = {who: self.add(f"for {who}", only=[who]) for who in ("ada", "cora", "gil")}
        with patch.object(loop, "signs", return_value=({"%2": dict(name="ben", pid=2)}, {})), \
                patch.object(loop, "claude", return_value=dict(state="busy", since=time.time(), used=12, session="local")):
            self.receive("next")
        for who in self.sessions:
            line, = self.sent(who)
            self.assertIn(f" next --dir {self.items[who]['folder']} --from {who}", line)
            self.cli(who, "next", "--task", str(tasks["ada"]), refused=True)
            self.cli(who, "next", "--from", "ada", refused=True)
            reply = self.cli(who, "next", "--from", who)
            self.assertEqual([t["id"] for t in reply["tasks"]], [tasks[who]])
            with eng.data() as db:
                activity = value(db, task_activity.KEY)[str(tasks[who])]
                self.assertEqual((activity["member"], activity["focus"]), (who, True))
            self.cli(who, "report", str(tasks[who]), "DONE", "done", "--file", self.file)
            self.assertEqual(self.task(tasks[who])["state"], "DONE")
            with eng.data() as db:
                dm = chat.run(db, self.cfg, "lead", "dm", target=who, body="hello")
            self.assertEqual(self.cli(who, "inbox")["conversations"][0]["id"], dm["id"])
        self.assertEqual(self.task(tasks["ada"])["state"], "READY")
        self.assert_no_local_detail()

    def results(self, who="gil"):
        with eng.data() as db:
            return [(a["state"], a.get("reason", "")) for a in remote_hub.load(db)["actions"].get(who, [])]

    def wake(self):
        with patch.object(loop, "signs", return_value=({"%2": dict(name="ben", pid=2)}, {})), \
                patch.object(loop, "claude", return_value=dict(state="busy", since=time.time(), used=12, session="local")):
            loop.one_round()

    def restart(self):
        self.central = test_remote_members.Members.launch(self)
        self.addCleanup(self.stop)
        self.until(lambda: self.states()["gil"]["presence"] == "online")

    def test_an_unproven_wake_of_agy_stays_uncertain_and_is_never_repeated(self):
        self.ready(agy_only=True)
        (self.shown["gil"] / "stuck").touch()
        (self.shown["gil"] / "hook").unlink()
        task = self.add("for gil", only=["gil"])
        self.wake()
        self.assertEqual(self.results(), [("uncertain", "not confirmed")])
        self.assertEqual(len(self.sent("gil")), 1)
        self.assertIn("eng.py next", self.screen(self.items["gil"]["pane"]))
        self.assertEqual(self.task(task)["state"], "READY")
        with eng.data() as db:
            told = [r[0] for r in db.execute("SELECT text FROM notice WHERE text LIKE '%not confirmed%'")]
        self.assertEqual(len(told), 1, told)
        self.stop()
        (self.shown["gil"] / "stuck").unlink()
        self.tmux.run("send-keys", "-t", self.items["gil"]["pane"], "C-u")
        self.restart()
        self.until(lambda: self.states()["gil"]["state"] == "idle")
        self.wake()
        self.assertEqual(self.results(), [("uncertain", "not confirmed")])
        self.assertEqual(len(self.sent("gil")), 1)
        reply = self.cli("gil", "next", "--from", "gil")            # the member can still come for its task
        self.assertEqual([t["id"] for t in reply["tasks"]], [task])

    def test_a_connector_that_dies_before_the_proof_leaves_it_uncertain(self):
        self.ready()
        (self.shown["gil"] / "hook").unlink()
        self.add("for gil", only=["gil"])
        child = int(subprocess.run(["pgrep", "-P", str(self.central.pid)], capture_output=True, text=True, check=True).stdout)
        thread = threading.Thread(target=self.wake, daemon=True)
        thread.start()
        self.until(lambda: self.sent("gil"))
        os.kill(child, signal.SIGKILL)
        self.central.communicate(timeout=10)
        self.assertEqual(self.results(), [("sent", "")])
        self.restart()
        self.until(lambda: self.results() != [("sent", "")])
        thread.join(timeout=30)
        self.assertEqual(self.results(), [("uncertain", "the connector stopped during the delivery")])
        self.wake()
        self.assertEqual(len(self.sent("gil")), 1)

    def assert_no_local_detail(self):
        with sqlite3.connect(Path(self.team, "eng.db")) as db:
            central = "\n".join(db.iterdump()) + json.dumps(eng.status()["remote"])
        for item in self.items.values():
            for detail in (item["session"], item["folder"], item["terminal"]["socket"], f'"{item["pane"]}"'):
                self.assertNotIn(detail, central)
        self.assertNotIn(str(self.root), central)

    def test_a_connector_with_another_assistant_than_configured_is_refused(self):
        self.sessions = dict(cora=("agy", "talk-1"), gil=("codex", THREAD))
        with self.assertRaises(AssertionError) as ended:
            self.start(timeout=30)
        self.assertIn("another assistant than its team expects", str(ended.exception))
        self.assertEqual({s["presence"] for s in self.states().values()} & {"online"}, set())


class Central(Case):
    """Rules of the team for a remote member of another assistant than Claude Code."""

    def test_delivery_workers_route_an_agy_wake_without_a_local_pin(self):
        cfg = eng.team()
        agy = {k: v for k, v in cfg["members"]["ada"].items() if k != "pane"}
        cfg["members"] = {"ada": dict(agy, agent="agy")}
        cfg["remotes"] = {"box": dict(host="second", members={"ada": ["next"]})}
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            value(db, "mode", "live")
        self.add(only=["ada"])
        actions = []

        def delivered(action, args):
            actions.append((action, args))
            return True

        driver = SimpleNamespace(actions=("next",), look=lambda: dict(state="idle", session="sample"), act=delivered)
        with closing(Connector(Path(self.dir, "journal.json"), {"ada": driver})) as connector, \
                patch.object(loop, "signs", return_value=({}, {})), \
                patch.object(loop.window, "server", return_value=None), patch.object(loop.window, "seats", return_value=None), \
                loop._service() as channel, closing(DeliveryWorkers()) as workers:
            link = remote_hub.Link("box", cfg["remotes"], eng.data, {}, connector.receive)
            self.addCleanup(link.close)
            connector.connect(link.receive)
            queue = EventQueue()
            queue.set("timeout", time.monotonic() + 10)
            observation, apply = loop._start_observation(channel, None, workers)
            self.assertEqual(workers.wait(queue, observation, ()), "observed")
            apply(observation.result())
            while workers.active():
                self.assertEqual(workers.wait(queue, None, ()), "delivery")
                workers.step()
                link.poll()
        self.assertEqual(actions, [("next", {})])
        with eng.data() as db:
            action, = remote_hub.load(db)["actions"]["ada"]
            self.assertEqual(action["state"], "delivered")

    def test_a_fresh_agy_event_cannot_prove_a_retained_draft(self):
        folder = Path(self.team).resolve()
        status = folder / "status"
        status.mkdir(mode=0o700)
        event = status / "agy-talk-1.event.json"
        since = time.time() - 1
        remote_session.write(event, dict(session_id="talk-1", event="PreInvocation", at=int(time.time())))
        for draft in ("a fixed line", ""):
            with self.subTest(draft=draft):
                screen = f"old conversation\n{RULE}\n> {draft}\n{RULE}\n{AGY_FOOTER}"
                capture = agy_delivery.Capture((), 2, 2, 240, screen)
                with patch.object(agy_delivery.Capture, "read", return_value=capture):
                    self.assertIs(agy_delivery.submitted(None, {}, "%1", folder, (), "talk-1", since), not draft)

    def test_a_newer_reading_is_no_other_member(self):
        cfg = dict(meta=dict(project="example"), members=dict(cora=dict(name="cora", agent="codex", remote=dict(at=1, session="a"))))
        route = SendRoute(None, SimpleNamespace(cfg=cfg))
        for changed, expected in ((dict(remote=dict(at=2, session="a")), False), (dict(name="other"), True), (dict(agent="agy"), True)):
            now = dict(cfg, members=dict(cora={**cfg["members"]["cora"], **changed}))
            self.assertEqual(route._changed("cora", cfg["members"]["cora"], now), expected)
        self.assertTrue(route._changed("cora", cfg["members"]["cora"], dict(cfg, members={})))

    def test_a_remote_member_takes_work_from_one_with_little_quota(self):
        cfg = eng.team()
        cfg["members"] = {who: cfg["members"][who] for who in ("ada", "ben")}
        cfg["members"]["ada"].update(agent="agy", seniority="principal", send=["example"], answer_send=["example"])
        cfg["members"]["ben"].update(agent="codex", seniority="senior", levels=cfg["levels"])
        cfg["members"]["ben"].pop("pane")
        cfg["remotes"] = {"box": {"host": "second", "members": {"ben": ["next"]}}}
        eng.write(cfg)
        self.assertEqual(eng.faults(cfg), [])
        task = self.add(level="high")
        states = {who: dict(state="idle", since=NOW - 900) for who in cfg["members"]}
        states["ada"]["agy_quota"] = quota()
        placed = lambda db: member_placement.place_members(cfg, db, ({}, {}), None, lambda m: False, loop.COMMANDS)
        with patch("time.time", return_value=NOW), eng.data() as db:
            value(db, "mode", "live")
            value(db, "states", states)
            for conn, chosen in ((None, "ada"), ("0" * 32, "ben")):         # offline, then online
                value(db, "remote", {"members": {"ben": dict(at=NOW, conn=conn, state="idle")}})
                value(db, ready_assignment.KEY, {})
                team = placed(db)
                states["ben"]["state"] = team["members"]["ben"]["remote"]["state"]
                self.assertEqual({who: t["id"] for who, t in loop.assign_ready(db, team, states, NOW).items()}, {chosen: task})
                left = eng.preferred_free(db, team, eng.get(db, task), states, {}, "ada")
                self.assertEqual("left for ben" in (left or ""), chosen == "ben")


if __name__ == "__main__":
    unittest.main()
