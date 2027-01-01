"""The connector starts one Claude Code and one Codex in its own tmux session. Stand-in programs on a private server."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from private_tmux import PrivateTmux
from agents import remote_launch, remote_session, shell
from agents.claude_probe import process_started
from agents.terminal_launch import TmuxLaunch
from cli import remote
from domain.errors import No
from test_remote_panes import FIXTURE, OTHER, THREAD, frames
from test_team_launch import PYTHON

# Registers itself as Claude Code does. A file "quiet" in HOME keeps it from that, as a question at its first start would.
CLAUDE = f"""#!{PYTHON}
import json, os, pathlib, signal, sys, time
home = pathlib.Path(os.environ["HOME"])
with open(home / "calls", "a") as f:
    print(json.dumps([os.environ["ENG_MEMBER"], os.environ["ENG_DIR"], os.getcwd(), sys.argv[1:]]), file=f)
while (home / "quiet").exists():
    time.sleep(.05)
file = home / f".claude/sessions/{{os.getpid()}}.json"
file.parent.mkdir(parents=True, exist_ok=True)
file.write_text(json.dumps(dict(pid=os.getpid(), procStart="now", status="idle", sessionId="first", peerProtocol=1,
                                messagingSocketPath=str(home / "sock"))))
time.sleep(120)
"""
WANTED = {"cleo": {"agent": "claude", "model": "large"}, "cora": {"agent": "codex", "model": "small"}}


class Launch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        if not (compiler := shutil.which("cc")) or not shutil.which("tmux"):
            raise unittest.SkipTest("needs cc and tmux")
        cls.programs = Path(temporary.name).resolve()
        subprocess.run([compiler, "-x", "c", "-", "-o", str(cls.programs / "codex")], input=FIXTURE, text=True, check=True, timeout=30)
        (cls.programs / "claude").write_text(CLAUDE)
        (cls.programs / "claude").chmod(0o700)

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.root, self.work, shown = self.home / "connector", self.home / "work", self.home / "frames"
        for folder in (self.root, self.work, shown):
            folder.mkdir(mode=0o700)
        for name, text in frames("codex", THREAD).items():
            (shown / name).write_text(text)
        (self.home / ".zshrc").write_text("unset HISTFILE\n")
        self.want(WANTED)
        scope = dict.fromkeys(("TMUX", "TMUX_PANE", "ENG_MEMBER", "ENG_DIR", "CODEX_HOME", "CODEX_SQLITE_HOME"))
        self.tmux = PrivateTmux(env={**scope, "HOME": str(self.home), "FRAMES": str(shown), "SHELL": "/bin/zsh"})
        self.addCleanup(self.tmux.close)
        run = self.tmux.run
        run("new-session", "-d", "-x", "240", "-y", "24", "-s", "other", "cat")
        self.pane = run("new-session", "-d", "-P", "-F", "#{pane_id}", "-x", "240", "-y", "24", "-s", "second", "-n", "connector", "cat").strip()
        pid, session = run("display-message", "-pt", self.pane, "#{pid} #{session_id}").split()
        env = {name: value for name, value in os.environ.items() if name not in scope}
        env.update(HOME=str(self.home), PATH=f"{self.programs}{os.pathsep}{os.environ['PATH']}", TMUX_PANE=self.pane,
                   TMUX=f"{self.tmux.socket},{pid},{session[1:]}")
        for mocked in (patch.dict(os.environ, env, clear=True), patch.object(remote_launch, "READY", 10), patch.object(remote_launch, "PROMPT", 10)):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        self.before = self.windows()

    def want(self, members): (self.root / "launch.json").write_text(json.dumps({"members": members}))
    def json(self, name): return json.loads((self.root / name).read_text())
    def prepare(self): remote_launch.prepare(self.root)

    def calls(self):
        file = self.home / "calls"
        return [json.loads(row) for row in file.read_text().splitlines()] if file.exists() else []

    def windows(self):
        rows = self.tmux.run("list-panes", "-a", "-F", "#{session_name} #{window_name} #{pane_id} #{pane_pid}").splitlines()
        return {name: (session, pane, int(pid)) for session, name, pane, pid in map(str.split, rows)}

    def no(self, why):
        with self.assertRaisesRegex(No, why):
            self.prepare()

    def until(self, look):
        end = time.monotonic() + 8
        while not (found := look()):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        return found

    def end(self, who):
        """As its owner would end it. The shell stays."""
        job = self.json("launched.json")[who]["job"]
        os.kill(job["pid"], signal.SIGTERM)
        self.until(lambda: process_started(job["pid"]) != job["birth"])

    def unchanged(self):
        """What was there before is there still, with the same processes."""
        self.assertEqual({name: row for name, row in self.windows().items() if name in self.before}, self.before)

    @contextmanager
    def opens_nothing(self):
        with patch.object(TmuxLaunch, "open", side_effect=AssertionError("opened")), patch.object(TmuxLaunch, "submit", side_effect=AssertionError("typed")):
            yield

    def test_starts_both_in_this_session_and_binds_them(self):
        self.prepare()
        windows, records, members = self.windows(), self.json("launched.json"), self.json("members.json")
        self.assertEqual({name: row[0] for name, row in windows.items() if name not in self.before}, dict.fromkeys(WANTED, "second"))
        self.unchanged()
        self.assertEqual(self.calls(), [["cleo", str(self.root / "cleo"), str(self.work), ["--name", "cleo", "--model", "large"]]])
        job = {who: record["job"]["pid"] for who, record in records.items()}
        self.assertEqual(members, {"cleo": dict(pid=job["cleo"], session="first"),
                                   "cora": dict(agent="codex", pid=job["cora"], session=THREAD, pane=windows["cora"][1],
                                                terminal=dict(adapter="tmux", socket=self.tmux.socket))})
        for who in WANTED:
            self.assertEqual(records[who]["shell"]["pid"], windows[who][2])         # an ordinary shell below it
            self.assertNotEqual(job[who], windows[who][2])
        for name in ("launched.json", "members.json"):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
        drivers = remote_session.bound(self.root, remote._pane_session)             # the connector takes them as they are
        self.assertEqual({who: driver.adapter.profile.name for who, driver in drivers.items()}, {"cleo": "claude", "cora": "codex"})
        self.assertEqual(drivers["cora"].look()["state"], "idle")

    def test_another_start_takes_the_same_ones_back(self):
        self.prepare()
        windows, members = self.windows(), self.json("members.json")
        (self.root / "members.json").unlink()
        file = self.home / f".claude/sessions/{members['cleo']['pid']}.json"
        file.write_text(file.read_text().replace('"first"', '"second"'))            # cleared in between
        with self.opens_nothing():
            self.prepare()
        self.assertEqual((self.windows(), len(self.calls())), (windows, 1))
        members["cleo"]["session"] = "second"
        self.assertEqual(self.json("members.json"), members)

    def test_rename_follows_only_the_current_registration_and_bound_status(self):
        from agents import codex_snapshot, terminal_read
        from agents.claude_probe import process_started_at
        from agents.remote_connector import Connector
        from test_codex_snapshot import snapshot

        def observe():
            with patch.object(terminal_read, "capture", wraps=terminal_read.capture) as read, \
                    patch.object(codex_snapshot, "_process", wraps=codex_snapshot._process) as process, \
                    patch.object(codex_snapshot, "_read", wraps=codex_snapshot._read) as saved:
                result = {who: driver.look() for who, driver in drivers.items()}
                self.assertEqual([call.args[0] for call in saved.call_args_list].count(str(status)), 1)
                return result, (read.call_args_list, process.call_count)

        self.prepare()
        drivers = remote_session.bound(self.root, remote._pane_session)
        settings = [self.root / name for name in ("members.json", "launched.json", "cora/team.json")]
        before = [file.read_bytes() for file in settings]
        status = self.root / "cora/status/cora.json"
        registration = self.home / f".claude/sessions/{drivers['cleo'].pid}.json"
        original = json.loads(registration.read_text())
        data = snapshot(THREAD)
        self.until(lambda: time.time() > process_started_at(drivers["cora"].birth))
        remote_session.write(status, data)
        baseline, reads = observe()
        self.assertFalse(any("session_name" in row for row in baseline.values()))
        self.assertEqual(baseline["cora"]["used"], 420)
        connector = Connector(self.root / "journal.json", drivers)
        self.addCleanup(connector.close)
        messages = {who: connector._look(who) for who in drivers}
        valid = ("build-1", "Review_2.0", "x" * 40)
        for name in (*valid, "bad name", "x" * 41, "invalid\x1b", 7, [], None):
            with self.subTest(name=name):
                data["thread"]["name"] = name
                remote_session.write(status, data)
                remote_session.write(registration, dict(original, name=name))
                expected = {"session_name": name} if name in valid else {}
                self.assertEqual(observe(), ({who: {**row, **expected} for who, row in baseline.items()}, reads))
        data["thread"]["name"] = "renamed"
        remote_session.write(status, data)
        remote_session.write(registration, dict(original, name="renamed"))
        self.assertEqual({who: connector._look(who) for who in drivers}, messages)
        self.assertEqual([file.read_bytes() for file in settings], before)
        remote_session.write(registration, dict(original, sessionId="other", name="wrong"))
        with self.assertRaisesRegex(No, "bound session unavailable"):
            drivers["cleo"].look()
        data["thread"]["id"] = OTHER
        remote_session.write(status, data)
        self.assertNotIn("session_name", drivers["cora"].look())

    def test_an_ended_one_starts_again_in_its_own_shell(self):
        self.prepare()
        windows, before = self.windows(), self.json("members.json")
        self.end("cleo")
        self.want({**WANTED, "cleo": {"agent": "claude", "model": "other"}})
        self.prepare()
        after = self.json("members.json")
        self.assertEqual(self.windows(), windows)
        self.assertEqual((len(self.calls()), self.calls()[1][3][-1]), (2, "other"))
        self.assertNotEqual(after["cleo"]["pid"], before["cleo"]["pid"])
        self.assertEqual(after["cora"], before["cora"])

    def test_a_closed_window_gets_a_new_one(self):
        self.prepare()
        pane = self.windows()["cleo"][1]
        self.tmux.run("kill-pane", "-t", pane)
        job = self.json("launched.json")["cleo"]["job"]
        self.until(lambda: process_started(job["pid"]) != job["birth"])
        self.prepare()
        self.assertNotEqual(self.windows()["cleo"][1], pane)
        self.assertEqual(len(self.calls()), 2)
        self.unchanged()

    def test_one_that_asks_its_owner_first_is_taken_back_later(self):
        (self.home / "quiet").touch()
        with patch.object(remote_launch, "READY", .5):
            self.no("cleo: it runs, but shows no session yet")
        self.assertFalse((self.root / "members.json").exists())
        (self.home / "quiet").unlink()
        with self.opens_nothing():
            self.prepare()
        self.assertEqual((len(self.calls()), set(self.json("members.json"))), (1, set(WANTED)))

    def test_a_start_that_was_lost_at_each_step(self):
        """The process is lost right after the step. The next start never makes a second assistant or window."""
        for name, count in (("open", 1), ("submit", 2)):
            with self.subTest(step=name):
                real, calls = getattr(TmuxLaunch, name), []
                def step(*args):
                    result = real(*args)
                    calls.append(1)
                    if len(calls) == count + (name == "open"):
                        raise KeyboardInterrupt
                    return result
                with patch.object(TmuxLaunch, name, step), self.assertRaises(KeyboardInterrupt):
                    self.prepare()
                if name == "open":          # its window was not recorded, so nobody knows whose it is
                    self.no("already has a window named cora")
                    self.tmux.run("kill-window", "-t", "second:cora")
                self.prepare()
                self.assertEqual((len(self.calls()), set(self.windows())), (1, set(self.before) | set(WANTED)))
                for who in WANTED:
                    self.tmux.run("kill-window", "-t", f"second:{who}")
                for file in ("launched.json", "members.json"):
                    (self.root / file).unlink()
                (self.home / "calls").unlink()

    def test_another_program_or_other_settings_are_refused(self):
        self.prepare()
        self.want({**WANTED, "cleo": {"agent": "claude", "model": "other"}})
        with self.opens_nothing():
            self.no("cleo: it runs with other settings")
        self.want(WANTED)
        self.end("cleo")
        pane = self.windows()["cleo"][1]
        self.tmux.run("send-keys", "-t", pane, "cat", "Enter")
        self.until(lambda: self.tmux.run("display-message", "-pt", pane, "#{pane_current_command}").strip() == "cat")
        with self.opens_nothing():
            self.no("cleo: another program runs in its window")

    def test_a_draft_in_the_shell_is_kept(self):
        self.prepare()
        self.end("cleo")
        pane = self.windows()["cleo"][1]
        self.tmux.run("send-keys", "-t", pane, "a draft")
        self.until(lambda: "a draft" in self.tmux.run("capture-pane", "-pt", pane))
        with patch.object(remote_launch, "PROMPT", .5), patch.object(TmuxLaunch, "submit", side_effect=AssertionError("typed")):
            self.no("cleo: its shell shows no empty prompt")
        self.assertIn("a draft", self.tmux.run("capture-pane", "-pt", pane))

    def test_one_that_runs_outside_its_window_is_not_started_twice(self):
        self.prepare()
        records = self.json("launched.json")
        records["cleo"]["server"] = ["1", "1"]              # as after a start from another terminal server
        remote_session.write(self.root / "launched.json", records)
        with self.opens_nothing():
            self.no("cleo: its assistant runs, but not in its recorded window")

    def call_from(self, server, session):
        """As if the connector's own pane were in this other session."""
        pane = server.run("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"{session}:", "-n", "caller", "cat").strip()
        pid, number = server.run("display-message", "-pt", pane, "#{pid} #{session_id}").split()
        os.environ.update(TMUX_PANE=pane, TMUX=f"{server.socket},{pid},{number[1:]}")

    def other_server(self):
        server = PrivateTmux(env={**dict.fromkeys(("TMUX", "TMUX_PANE", "ENG_MEMBER", "ENG_DIR")), "HOME": str(self.home),
                                  "FRAMES": str(self.home / "frames"), "SHELL": "/bin/zsh"})
        self.addCleanup(server.close)
        server.run("new-session", "-d", "-x", "240", "-y", "24", "-s", "elsewhere", "cat")
        return server

    def lost_after_enter(self):
        """The start of cleo is lost before its process is recorded, with the assistant already running."""
        real, calls = TmuxLaunch.submit, []
        def submit(*args):
            result = real(*args)
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return result
        with patch.object(TmuxLaunch, "submit", submit), self.assertRaises(KeyboardInterrupt):
            self.prepare()
        self.until(lambda: self.calls())
        self.assertIsNone(self.json("launched.json")["cleo"]["job"])

    def test_another_session_of_the_server_only_takes_running_ones_back(self):
        self.prepare()
        self.call_from(self.tmux, "other")
        windows, members = self.windows(), self.json("members.json")
        with self.opens_nothing():
            self.prepare()
            self.assertEqual(self.json("members.json"), members)
            self.end("cleo")
            self.no("cleo: its window is in another tmux session")
        self.assertEqual((self.windows(), len(self.calls())), (windows, 1))
        os.environ.update(TMUX_PANE=self.pane, TMUX=os.environ["TMUX"].rsplit(",", 1)[0] + "," + self.tmux.run(
            "display-message", "-pt", self.pane, "#{session_id}").strip()[1:])
        self.prepare()                                      # from its own session it starts again
        self.assertEqual((set(self.windows()), len(self.calls())), (set(windows), 2))

    def test_a_lost_start_is_never_repeated_from_another_server(self):
        self.lost_after_enter()
        self.call_from(self.other_server(), "elsewhere")    # the old server and the assistant still live
        with self.opens_nothing():
            self.no("cleo: an earlier start was lost")
        self.assertEqual(len(self.calls()), 1)

    def test_a_lost_start_without_its_window_is_not_repeated(self):
        self.lost_after_enter()
        self.tmux.run("kill-window", "-t", "second:cleo")
        with self.opens_nothing():
            self.no("cleo: an earlier start was lost")
        records = self.json("launched.json")
        del records["cleo"]                                 # the owner looked, as the reason says
        remote_session.write(self.root / "launched.json", records)
        self.prepare()
        self.assertEqual((len(self.calls()), set(self.json("members.json"))), (2, set(WANTED)))

    def test_a_lost_start_is_taken_back_also_from_another_session(self):
        self.lost_after_enter()
        pid = self.until(lambda: list((self.home / ".claude/sessions").glob("*.json")))[0].stem
        self.want({"cleo": WANTED["cleo"]})
        self.call_from(self.tmux, "other")
        with self.opens_nothing():
            self.prepare()
        self.assertEqual((self.json("members.json")["cleo"]["pid"], len(self.calls())), (int(pid), 1))

    def test_ended_ones_start_anew_on_another_server(self):
        self.prepare()
        for who in WANTED:
            self.end(who)
        server = self.other_server()
        self.call_from(server, "elsewhere")
        before = self.windows()
        self.prepare()
        self.assertEqual(self.windows(), before)            # nothing was typed or opened on the old one
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual({item.get("terminal", {}).get("socket") for item in self.json("members.json").values()}, {None, server.socket})

    def test_a_moved_window_is_refused(self):
        self.prepare()
        self.tmux.run("move-window", "-d", "-s", "second:cleo", "-t", "other:")
        with self.opens_nothing():
            self.no("cleo: its recorded window changed")

    def test_refused_before_any_window(self):
        def file(name, text): return lambda: (self.root / name).write_text(text)
        cases = [(file("launch.json", "["), "cannot read launch.json"), (file("launch.json", "{}"), "missing or wrong members"),
                 (lambda: self.want({}), "expected members"), (lambda: (self.root / "launch.json").unlink(), "launch.json is missing"),
                 (lambda: self.want({"a b": WANTED["cleo"]}), "plain name"), (lambda: self.want({"gil": {"agent": "agy"}}), "one of claude, codex"),
                 (lambda: self.want({"cleo": {"agent": "claude", "args": "x"}}), "missing or wrong args"),
                 (lambda: self.want({**WANTED, "cora": {"agent": "codex", "model": "x; y"}}), "invalid or reserved model"),
                 (file("members.json", "{}"), "that --launch did not start"),
                 (lambda: self.root.chmod(0o755), "private connector directory"),
                 (lambda: (self.root / "cora").mkdir(mode=0o755), "private connector directory"),
                 (lambda: os.environ.pop("TMUX") and os.environ.pop("TMUX_PANE"), "inside tmux"),
                 (lambda: os.environ.update(TMUX_PANE="%999"), "cannot verify tmux caller"),
                 (lambda: os.environ.update(PATH="/nowhere"), "cannot find claude|cannot verify tmux"),
                 (lambda: self.tmux.run("new-window", "-d", "-t", "second:", "-n", "cora", "cat"), "already has a window named cora")]
        for change, why in cases:
            with self.subTest(why=why), patch.dict(os.environ), self.opens_nothing():
                change()
                self.no(why)
                self.assertFalse((self.root / "launched.json").exists())
            self.root.chmod(0o700)
            self.want(WANTED)
            for path in (self.root / "members.json", self.root / "cora"):
                if path.is_dir():
                    path.rmdir()
                path.unlink(missing_ok=True)

    def test_not_beside_a_running_connector(self):
        with open(self.root / "journal.lock", "w") as lock, self.opens_nothing():
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.no("another connector uses this folder")
        self.prepare()
        with open(self.root / "journal.lock") as lock:          # free again for the connector
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
