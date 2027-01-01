"""The remote boundary: checked messages, bound members, one delivery at most. Private teams and stand-ins only."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import remote_fixture as fixture
from test_eng import Case, eng
from agents import remote_session
from agents.claude_probe import process_started
from agents.remote_connector import Connector
from domain import remote
from domain.values import ActionKind, FixedLine
from engine import remote_hub
import loop

BOUND = {"box-b": {"host": "second-machine", "members": {"ada": ["next", "clear", "inbox"], "ben": ["next"]}},
         "box-c": {"host": "third-machine", "members": {"cleo": ["next"]}}}


class Ends(Case):
    """Both ends in one process, with a clock and a connection that the test controls."""

    def setUp(self):
        super().setUp()
        self.t, self.calls = 1000.0, []
        self.far = Path(self.dir, "far")
        self.far.mkdir()
        self.drivers = {who: fixture.StandIn(self.far, who) for who in ("ada", "ben")}
        self.connector = None
        self.addCleanup(lambda: self.connector.close())
        self.start()

    def start(self):
        """Another connector process. The lock of the one before ended with it."""
        if self.connector:
            self.connector.close()
        self.connector = Connector(self.far / "journal.json", self.drivers)
        self.join()

    def token(self, who="ada"): return next(t for t, w in self.connector.workers.items() if w == who)

    def ask(self, db, who, args, no):
        self.calls.append((who, args))
        return f"answer {len(self.calls)}"

    def link(self, name="box-b", send=None, bindings=BOUND):
        return remote_hub.Link(name, bindings, eng.data, {op: self.ask for op in remote.REQUESTS}, send or (lambda m: None), now=lambda: self.t)

    def join(self):
        """A new connection. Messages wait in two lists until pump()."""
        self.down, self.up = [], []
        self.hub = self.link(send=self.down.append)
        self.connector.connect(self.up.append)
        self.pump()

    def pump(self):
        while self.up or self.down:
            while self.up:
                self.hub.receive(self.up.pop(0))
            while self.down:
                self.connector.receive(self.down.pop(0))

    def round(self):
        self.hub.poll()
        self.pump()

    def submit(self, who="ada", action="next", **args):
        with eng.data() as db:
            return remote_hub.submit(db, BOUND, who, action, args, self.t)

    def result(self, no, who="ada", **k):
        with eng.data() as db:
            return remote_hub.outcome(db, who, no, self.t, **k)

    def got(self, who="ada"): return self.drivers[who].text("got").split()

    def shown(self, who="ada"):
        with eng.data() as db:
            return remote_hub.status(db, BOUND, self.t)[who]

    def line(self, who="ada"):
        with eng.data() as db:
            return remote_hub.state_line(db, who, self.t)

    def set(self, name, text, who="ada"):
        self.drivers[who].file(name).write_text(text)
        self.connector.beat()
        self.pump()


class Pair(Ends):
    def test_delivered_once_and_status_names_the_host(self):
        no = self.submit()
        self.assertIsNone(self.result(no))
        self.round(); self.round()
        self.assertEqual((self.result(no), self.got(), self.got("ben")), (("delivered", ""), ["next"], []))
        seen = self.shown()
        self.assertEqual((seen["host"], seen["connector"], seen["presence"], seen["state"]), ("second-machine", "box-b", "online", "idle"))
        self.assertEqual(self.line(), "idle 1000 90.0 sample")
        self.assertNotIn("/home", json.dumps(seen))         # the session is only a mark
        self.assertRegex(seen["session"], "^[0-9a-f]{32}$")

    def test_what_is_refused_before_anything_is_typed(self):
        for name, prepare, action, why in (("draft", ("how", "draft"), "next", "unsent text"),):
            self.set(*prepare)
            no = self.submit(action=action)
            self.round()
            self.assertEqual(self.result(no)[0], "refused")
            self.assertIn(why, self.result(no)[1])
        self.assertEqual(self.got(), [])
        self.no("can't take save", self.submit, action="save")              # the owner did not allow it
        self.no("can't take clear", self.submit, "ben", "clear")
        self.no("not connected", self.submit, "cleo")
        self.no("not connected", self.submit, "dora")
        for action, args in (("restart", {}), ("rename", {}), ("sh", {}), ("next", {"cmd": "ls"}), ("next", {"task": "1"}), ("next", {"task": True})):
            with self.subTest(action=action, args=args), self.assertRaises(ValueError):
                self.submit(action=action, **args)

    def test_busy_waits_and_then_gives_up_unsent(self):
        self.set("state", "busy")
        no = self.submit()
        self.round()
        self.assertIsNone(self.result(no))
        self.no("no result yet", self.submit)
        self.t += remote_hub.WAIT + 1
        self.connector.shown = {}
        self.connector.beat(); self.round()
        self.assertEqual((self.result(no), self.got()), (("refused", "not sent in time"), []))
        no = self.submit()
        self.assertEqual(self.result(no, give_up=True)[0], "refused")       # the send command stopped waiting
        self.set("state", "idle"); self.round()
        self.assertEqual(self.got(), [])

    def test_a_new_session_never_gets_an_older_action(self):
        self.set("state", "busy")
        no = self.submit()
        self.set("session", "second")
        self.assertEqual(self.result(no), ("refused", "the session changed"))
        self.set("state", "idle")
        no = self.submit()
        self.hub.poll()                                     # on its way
        self.drivers["ada"].file("session").write_text("third")
        self.pump()
        self.assertEqual((self.result(no), self.got()), (("refused", "the session changed"), []))

    def test_an_assistant_that_got_busy_on_the_way_is_not_disturbed(self):
        no = self.submit()
        self.hub.poll()
        self.drivers["ada"].file("state").write_text("busy")
        self.pump()
        self.assertEqual((self.result(no), self.got()), (("refused", "it is busy"), []))

    def test_unclear_is_never_repeated(self):
        self.set("how", "unclear")
        no = self.submit()
        self.round()
        self.assertEqual(self.result(no), ("uncertain", "not confirmed"))
        self.join(); self.round()
        self.assertEqual((self.result(no)[0], self.got()), ("uncertain", ["next"]))

    def test_connection_lost_before_the_action_arrived(self):
        no = self.submit()
        self.hub.poll()
        self.down.clear()
        self.assertEqual(self.result(no, give_up=True), ("uncertain", "no answer yet"))
        self.hub.close(); self.join()
        self.assertEqual((self.result(no), self.got()), (("refused", "it never arrived"), []))

    def test_connection_lost_after_the_delivery(self):
        no = self.submit()
        self.hub.poll()
        self.connector.receive(self.down.pop(0))
        self.up.clear()
        self.hub.close()
        self.assertIsNone(self.result(no))
        self.join(); self.round()
        self.assertEqual((self.result(no), self.got()), (("delivered", ""), ["next"]))

    def test_the_same_action_twice_is_delivered_once(self):
        no = self.submit()
        self.hub.poll()
        action = self.down.pop(0)
        for _ in range(2):
            self.connector.receive(action)
        self.pump()
        self.assertEqual((self.result(no), self.got()), (("delivered", ""), ["next"]))
        self.hub.receive(dict(type="outcome", id=no, who="ada", result="refused", reason="late"))
        self.assertEqual(self.result(no)[0], "delivered")

    def test_connector_restart_reads_its_journal(self):
        no = self.submit()
        self.hub.poll()
        action = self.down.pop(0)
        with patch.object(self.drivers["ada"], "act", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.connector.receive(action)
        self.start(); self.round()
        self.assertEqual((self.result(no), self.got()), (("uncertain", "the connector stopped during the delivery"), []))

    def test_a_lost_journal_is_unclear(self):
        no = self.submit()
        self.hub.poll()
        self.connector.receive(self.down.pop(0))
        (self.far / "journal.json").unlink()
        self.start(); self.round()
        self.assertEqual((self.result(no), self.got()), (("uncertain", "another journal answers now, so nobody knows"), ["next"]))

    def test_offline_then_lost_and_never_free(self):
        self.t += remote_hub.FRESH + 1
        self.assertEqual((self.shown()["presence"], self.line()), ("offline", "unreadable ? ?"))
        self.no("not connected", self.submit)
        self.t += remote_hub.GRACE
        self.assertEqual((self.shown()["presence"], self.line()), ("lost", "gone ? ?"))
        self.join()
        self.assertEqual((self.shown()["presence"], self.line().split()[0]), ("online", "idle"))
        self.hub.close()
        self.assertEqual(self.shown()["presence"], "offline")

    def test_only_bound_members_and_the_newest_connection(self):
        self.no("unknown connector", self.link, "box-z")
        hello = dict(type="hello", version=remote.VERSION, journal="0" * 32, run="0" * 32, boot=1, dial=1,
                     members={"ada": dict(session="x", actions=["next"], last=0)})
        self.no("not bound to this connector: ada", self.link("box-c").receive, hello)
        other = self.link("box-c")
        other.receive({**hello, "members": {"cleo": dict(session="x", actions=["next", "clear"], last=0)}})
        self.no("not bound", other.receive, dict(type="status", who="ada", state="idle", session="x"))
        self.no("not bound", other.receive, dict(type="request", id="1" * 32, who="ada", n=1, op="next", args={}))
        self.assertEqual(self.calls, [])
        with eng.data() as db:
            self.assertEqual(remote_hub.load(db)["members"]["cleo"]["actions"], ["next"])      # allowed and able
        self.no("expected one hello", self.link().receive, dict(type="status", who="ada", state="idle", session="x"))
        old = self.hub
        self.join()
        self.no("took over", old.receive, dict(type="status", who="ada", state="busy", session="x"))
        self.no("took over", old.poll)
        old.close()
        self.assertEqual((self.shown()["presence"], self.shown()["state"]), ("online", "idle"))
        for change in (dict(version=1), dict(journal="x"), dict(run="x"), dict(boot="1"), dict(extra=1), dict(members=[])):
            with self.subTest(change=change), self.assertRaises((eng.No, ValueError)):
                self.link().receive({**hello, **change})

    def test_a_worker_speaks_only_for_itself(self):
        token = self.token()
        self.connector.ask(token, "report", dict(task=1, state="DONE", line="x"))
        self.pump()
        self.assertEqual(self.calls, [("ada", dict(task=1, state="DONE", line="x"))])
        self.no("unknown worker", self.connector.ask, "ada", "next", {})
        for op, args in (("add", {}), ("next", {"who": "ben"}), ("report", {"task": 1}), ("mode", {"new": "off"})):
            with self.subTest(op=op), self.assertRaises(ValueError):
                self.connector.ask(token, op, args)
        self.assertEqual(len(self.calls), 1)

    def test_a_request_with_a_lost_answer_runs_once(self):
        token = self.token()
        self.connector.ask(token, "report", dict(task=1, state="DONE", line="x"))
        self.hub.receive(self.up.pop(0))
        self.down.clear()
        self.join()
        self.assertEqual((len(self.calls), self.drivers["ada"].text("replies")), (1, '[true, "answer 1"]'))

    def test_only_fixed_lines_become_actions(self):
        fixed = lambda action: FixedLine(action, "ada", program="/x/eng.py", folder="/x")
        self.assertEqual(remote.action_of(fixed(ActionKind.NEXT).labelled("sample") + "\n", "ada"), ("next", {}))
        self.assertEqual(remote.action_of("/clear", "ada"), ("clear", {}))
        for text in ("ls", "/quit", fixed(ActionKind.NEXT) + " x", fixed(ActionKind.WAKE_LEAD), fixed(ActionKind.LEAD_SAVE), "/rename x", ""):
            with self.subTest(text=text), self.assertRaises(ValueError):
                remote.action_of(text, "ada")
        with self.assertRaises(ValueError):
            remote.action_of(fixed(ActionKind.NEXT), "ben")


class Observation(Case):
    """The real talk loop on a clock advanced by stream reads."""

    def setUp(self):
        super().setUp()
        self.now, self.sent, self.looks, self.state = 0, [], [], "idle"
        self.driver = SimpleNamespace(folder=Path(self.dir), actions=["next"], look=self.look, poll=Mock(), reply=Mock())
        self.welcome, self.deadline = Mock(), Mock()

    def look(self):
        self.looks.append(self.now)
        return dict(state=self.state, session="first")

    def talk(self, ticks, **others):
        def read(wait):
            self.assertEqual(wait, .1)
            return next(ticks, None)

        stream = SimpleNamespace(read=read, send=lambda message: self.sent.append((self.now, message)))
        connector = Connector(Path(self.dir, "journal.json"), {"member": self.driver, **others})
        self.addCleanup(connector.close)
        with patch.object(time, "monotonic", lambda: self.now):
            remote_session.talk(connector, stream, self.welcome, self.deadline)

    def test_quiet_probes_are_bounded_but_worker_polls_and_heartbeats_stay_prompt(self):
        def poll(connector):
            if self.now == .1:
                claim = json.loads((self.driver.folder / remote_session.CLAIM).read_text())
                connector.ask(claim["token"], "inbox", {})

        def ticks():
            self.now = .1
            yield [dict(type="welcome", members=["member"])]
            self.welcome.assert_called_once()
            self.assertEqual(self.sent[-1][1]["type"], "request")
            self.now = .2
            yield [dict(type="reply", id=self.sent[-1][1]["id"], ok=True, text="answer")]
            self.driver.reply.assert_called_once_with(True, "answer")
            for tick in range(3, 51):
                self.now = 3.99 if tick == 40 else tick / 10   # the next probe slips to 4.1
                yield []

        self.driver.poll.side_effect = poll
        self.talk(ticks())
        self.assertEqual((self.driver.poll.call_count, self.deadline.call_count), (50, 50))
        self.assertEqual([at for at, msg in self.sent if msg["type"] == "status"], [0, 5])
        self.assertEqual([at for at in self.looks if at], [1, 2, 3, 4.1, 5])

    def test_action_rechecks_then_refreshes_between_observations(self):
        def act(action, args):
            self.state = "waiting"
            return True

        def ticks():
            other.look.reset_mock()
            session = self.sent[0][1]["members"]["member"]["session"]
            action = dict(type="action", who="member", action="next", args={}, session=session)
            self.now, self.state = .1, "busy"
            yield [dict(action, seq=1, id="1" * 32)]
            self.now, self.state = .2, "idle"
            yield [dict(action, seq=2, id="2" * 32)]

        other = SimpleNamespace(actions=[], look=Mock(return_value=dict(state="idle", session="second")), poll=Mock())
        self.driver.act = Mock(side_effect=act)
        self.talk(ticks(), other=other)
        other.look.assert_not_called()
        self.assertEqual([(at, m["result"]) for at, m in self.sent if m["type"] == "outcome"], [(.1, "refused"), (.2, "delivered")])
        self.assertEqual([(at, m["state"]) for at, m in self.sent if m["type"] == "status" and at], [(.1, "busy"), (.2, "waiting")])
        self.driver.act.assert_called_once_with("next", {})


class Processes(Case):
    """The loop, the central end and the connector are separate processes. The loop is unchanged."""

    def setUp(self):
        super().setUp()
        self.far = Path(self.dir, "far")
        self.far.mkdir()
        self.central = Path(self.dir, "central")        # what an ssh forced command would run
        self.central.write_text(f"#!/bin/sh\necho $$ >> '{self.dir}/serving'\nexec '{sys.executable}' '{fixture.__file__}' serve box-b '{self.team}'\n")
        self.central.chmod(0o700)
        cfg = eng.team()
        cfg["members"] = {who: {k: v for k, v in m.items() if k not in ("pane", "agent")} for who, m in cfg["members"].items() if who in ("ada", "ben")}
        cfg["remotes"] = {"box-b": dict(host="second-machine", members={who: ["next"] for who in cfg["members"]})}
        eng.write(cfg)
        self.connect()

    def connect(self):
        env = dict(PATH="/usr/bin:/bin", HOME=str(self.far))
        self.process = subprocess.Popen([sys.executable, fixture.__file__, "connect", str(self.central), str(self.far), "ada", "ben"],
                                        env=env, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, self.process)
        self.until(lambda: self.presence() == "online")

    def stop(self, process):
        """The central end sees the end of its connection and leaves by itself."""
        process.kill()
        process.wait()
        for pid in map(int, Path(self.dir, "serving").read_text().split()):
            self.until(lambda: not process_started(pid))

    def until(self, read):
        end = time.monotonic() + 10
        while not (result := read()):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        return result

    def presence(self, who="ada"):
        with eng.data() as db:
            return remote_hub.status(db, eng.team()["remotes"], time.time())[who]["presence"]

    def got(self, who="ada"): return fixture.StandIn(self.far, who).text("got").split()

    def send(self, who="ada", wait=8):
        line = FixedLine(ActionKind.NEXT, who, program=os.path.abspath(eng.__file__), folder=self.team)
        return subprocess.Popen([sys.executable, fixture.__file__, "send", self.team, who], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, env={**os.environ, "REMOTE_WAIT": str(wait)}), line

    def test_the_unchanged_loop_hands_out_work_to_two_remote_members(self):
        tasks = {who: self.add(f"job for {who}", only=[who]) for who in ("ada", "ben")}
        with eng.data() as db:
            loop.value(db, "mode", "live")
        loop.one_round()
        for who, no in tasks.items():
            self.until(lambda: self.task(no)["state"] == "DONE")
            self.assertEqual((self.task(no)["member"], self.got(who)), (who, ["next"]))
            with eng.data() as db:
                file, line = db.execute("SELECT file, line FROM report WHERE task=?", (no,)).fetchone()
            self.assertEqual((Path(file).read_text(), line), ("a remote report\n", f"done by {who}"))
            told = fixture.StandIn(self.far, who).text("replies")
            ok, text = json.loads(told.splitlines()[0])
            self.assertTrue(ok)
            self.assertEqual(json.loads(text)["tasks"][0]["id"], no)
            for central in (self.team, os.path.realpath(self.team), "eng.py"):
                self.assertNotIn(central, told)
        self.assertEqual(sorted(p.name for p in self.far.glob("*.db")), [])

    def test_a_lost_connection_during_a_delivery(self):
        far = fixture.StandIn(self.far, "ada")
        far.file("how").write_text("slow")
        sending, line = self.send()
        sending.stdin.write(line); sending.stdin.close(); sending.stdin = None
        self.until(self.got)
        os.kill(int(Path(self.dir, "serving").read_text().split()[-1]), signal.SIGKILL)
        far.file("go").touch()
        self.assertEqual((sending.communicate(timeout=12)[0].strip(), sending.returncode), ("delivered", 0))
        self.assertEqual(self.got(), ["next"])
        self.assertGreater(len(Path(self.dir, "serving").read_text().split()), 1)

    def test_a_connector_that_dies_while_it_types(self):
        fixture.StandIn(self.far, "ada").file("how").write_text("crash")
        sending, line = self.send(wait=1)
        self.assertRegex(sending.communicate(line, timeout=12)[0], "^uncertain")
        self.assertEqual((sending.returncode, self.process.wait(timeout=5)), (3, 9))
        fixture.StandIn(self.far, "ada").file("how").write_text("")
        self.connect()
        with eng.data() as db:
            item, = remote_hub.load(db)["actions"]["ada"]
        self.until(lambda: self.settled()["state"] == "uncertain")
        self.assertEqual((self.settled()["id"], self.got()), (item["id"], ["next"]))

    def settled(self):
        with eng.data() as db:
            return remote_hub.load(db)["actions"]["ada"][-1]

    def test_a_task_stays_with_its_member_while_it_is_away(self):
        no = self.add("long job")
        self.assertIn(f"Task {no} ", eng.next_task("ada"))
        self.stop(self.process)
        self.until(lambda: self.presence() == "offline")
        with eng.data() as db:
            loop.value(db, "mode", "live")
        loop.one_round()
        self.assertNotIn("YOUR TASK", eng.next_task("ben"))
        self.assertEqual((self.task(no)["state"], self.task(no)["member"]), ("RUNNING", "ada"))
        self.connect()
        self.assertEqual((self.task(no)["state"], self.task(no)["member"]), ("RUNNING", "ada"))
        self.assertEqual(self.got(), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
