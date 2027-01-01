"""Multiple disposable connectors through private process transports and a private local pane."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from test_eng import Case, eng
from test_window import Windows
from remote_fixture import StandIn
from agents.remote_connector import Connector, Stream
from cli.remote import _link, _send_action
from domain.values import FixedLine
from engine import chat, chat_wake, remote_hub, remote_members
from store import loop_notices
from store.state import value
import dash
import loop


FIRST = {"host": "second", "members": {"ben": ["next"]}}
SECOND = {"host": "third", "members": {"cleo": ["next"]}}


class BindingChanges(Case):
    def configure(self, **bindings):
        cfg = eng.team()
        for who in ("ben", "cleo"):
            cfg["members"][who].pop("pane", None)
        cfg["remotes"] = bindings
        eng.config("lead", json.dumps(cfg))

    def link(self, name, output):
        return _link(eng._handoff, eng._work_reports, name, output.append, labelled=True)

    def hello(self, name, who, link, *, folder=None):
        root = Path(self.dir, folder or name)
        root.mkdir(exist_ok=True)
        driver = StandIn(root, who)
        worker = Connector(root / "journal.json", {who: driver}, to=f"one/{name}")
        self.addCleanup(worker.close)
        worker.connect(link.receive)
        return worker

    def test_overlap_cannot_change_the_roster_or_an_online_connection(self):
        self.configure(first=FIRST)
        sent = []
        first = self.link("first", sent)
        self.hello("first", "ben", first)
        self.configure(first=FIRST, second=SECOND)
        before = eng.team()
        with eng.data() as db:
            saved = remote_hub.load(db)

        self.no("already bound to first", self.configure, first=FIRST, second=FIRST)
        self.assertEqual(eng.team(), before)
        with eng.data() as db:
            self.assertEqual(remote_hub.load(db), saved)
        first.receive(dict(type="request", who="ben", n=1, id="1" * 32, op="inbox", args={}))
        self.assertEqual((sent[-1]["type"], sent[-1]["ok"]), ("reply", True))
        self.no("not bound", first.receive, dict(type="status", who="cleo", state="idle", session="old"))

    def test_rebinding_retires_old_status_and_actions_before_another_hello(self):
        self.configure(first=FIRST, second=SECOND)
        first, second = self.link("first", []), self.link("second", [])
        self.hello("first", "ben", first)
        self.hello("second", "cleo", second)
        with eng.data() as db:
            value(db, "mode", "live")
            bindings = eng.team()["remotes"]
            queued = remote_hub.submit(db, bindings, "ben", "next", {}, time.time())
            sent = remote_hub.submit(db, bindings, "cleo", "next", {}, time.time())
        second.poll()

        self.configure(first={"host": "second", "members": {"cleo": ["next"]}},
                       second={"host": "third", "members": {"ben": ["next"]}})
        with eng.data() as db:
            current = eng.team()
            rows = remote_members.readings(db, current)
            self.assertEqual({w: (s["connector"], s["state"]) for w, s in rows.items()},
                             {"ben": ("second", "gone"), "cleo": ("first", "gone")})
            self.assertEqual(remote_hub.outcome(db, "ben", queued, time.time())[0], "refused")
            self.assertEqual(remote_hub.outcome(db, "cleo", sent, time.time())[0], "uncertain")
        self.no("binding changed", first.receive, dict(type="status", who="ben", state="idle", session="old"))
        self.no("binding changed", second.receive, dict(type="outcome", who="cleo", id=sent, result="delivered"))
        self.no("binding changed", second.receive, dict(type="request", who="cleo", n=1, id="2" * 32, op="next", args={}))

    def test_restore_identical_settings_still_fences_old_connections_and_plans(self):
        self.configure(first=FIRST)
        used = self.link("first", [])
        unopened = self.link("first", [])
        worker = self.hello("first", "ben", used)
        cfg = eng.team()
        bindings = cfg["remotes"]
        task = self.add(only=["ben"])
        key = f"next ben {task}"
        with eng.data() as db:
            value(db, "mode", "live")
            seen = remote_members.readings(db, cfg)["ben"]
            cfg["members"]["ben"]["remote"] = seen
            loop.keep(db, [loop.notice("ACT", key, "ben", task, "work fits", "", "next")], time.time())
            job, notices = loop.prepare_send(db, cfg, seen, key)
        self.assertEqual(notices, [])
        self.assertEqual(job["epoch"], seen["epoch"])
        self.configure()
        self.configure(first=FIRST)
        self.no("binding changed", worker.connect, unopened.receive)

        current = self.link("first", [])
        worker.connect(current.receive)
        with eng.data() as db:
            reading = remote_members.readings(db, eng.team())["ben"]
            self.assertEqual(reading["session"], seen["session"])
            self.assertGreater(reading["epoch"], seen["epoch"])
        self.assertEqual(remote_members.deliver(eng.data, eng.team, bindings, "ben", "next",
                                                seen["session"], epoch=seen["epoch"]),
                         (False, "remote target changed or unavailable"))
        self.no("binding changed", used.poll)

        loop.run_send(job, time.time())
        with eng.data() as db:
            self.assertIsNone(loop_notices.typed_at(db, key))
            self.assertIsNone(loop_notices.by_key(db, f"not typed {key}"))
            self.assertEqual(remote_hub.load(db)["actions"], {})

    def test_inbox_claim_cannot_cross_a_rebind_to_the_same_session(self):
        bound = dict(FIRST, members={"ben": ["next", "inbox"]})
        self.configure(first=bound)
        worker = self.hello("first", "ben", self.link("first", []))
        cfg = eng.team()
        with eng.data() as db:
            value(db, "mode", "live")
            old = remote_members.readings(db, cfg)["ben"]
            chat.run(db, cfg, "lead", "dm", target="ben", body="sample")
        self.configure()
        self.configure(first=bound)
        worker.connect(self.link("first", []).receive)
        with eng.data() as db:
            current = remote_members.readings(db, eng.team())["ben"]
            self.assertEqual(current["session"], old["session"])
            self.assertGreater(current["epoch"], old["epoch"])
            value(db, "states", {"ben": old})
        io = chat_wake.ChatWakeIO(
            data=eng.data, team=eng.team, folder=eng.folder, program=None, server=None, seats=None, chat_run=chat.run,
            observe_member=None, observe_lead=None, deliver_member=None, deliver_lead=None)
        with patch.object(remote_members, "submit", side_effect=AssertionError) as submit:
            self.assertEqual(chat_wake.step(io, cfg, None, time.time()), [])
            submit.assert_not_called()
        with eng.data() as db:
            self.assertEqual(value(db, chat_wake.STATE)["ben"]["status"], "backoff")

    def test_change_after_claim_prevents_the_old_transport_write(self):
        self.configure(first=FIRST)
        frames = []
        link = self.link("first", frames)
        self.hello("first", "ben", link)
        with eng.data() as db:
            value(db, "mode", "live")
            no = remote_hub.submit(db, eng.team()["remotes"], "ben", "next", {}, time.time())

        checked = link.data
        visits = 0

        @contextmanager
        def changed_after_claim():
            nonlocal visits
            visits += 1
            if visits == 2:
                self.configure(first={**FIRST, "host": "fourth"})
            with checked() as db:
                yield db

        link.data = changed_after_claim
        link.send_action = frames.append
        self.no("binding changed", link.poll)
        self.assertEqual([item["type"] for item in frames], ["welcome"])
        with eng.data() as db:
            self.assertEqual(remote_hub.outcome(db, "ben", no, time.time())[0], "uncertain")

    def test_transport_backpressure_does_not_hold_the_team_writer(self):
        with socket.socket() as sock:
            stream = Stream(sock.fileno(), sock.fileno())

            def blocked(message):
                self.assertFalse(os.get_blocking(stream.sink))
                raise BlockingIOError

            with patch.object(stream, "send", blocked), self.assertRaises(BlockingIOError):
                _send_action(stream, {})
            self.assertTrue(os.get_blocking(stream.sink))

    def test_credential_route_names_one_connector(self):
        self.configure(first=FIRST, second=SECOND)
        target = self.link("first", [])
        messages = []
        remote = self.hello("second", "cleo", self.link("second", []))
        remote.connect(messages.append)
        self.no("another team or connector", target.receive, messages[0])


class MixedAdapters(Windows):
    def configure(self, **bindings):
        self.settings(lambda cfg: cfg.update(remotes=bindings))

    def pipe(self, name, who):
        root = Path(self.dir, name)
        root.mkdir(exist_ok=True)
        driver = StandIn(root, who, ["next"])
        previous = self.connection(name)
        env = os.environ.copy()
        env.pop("SSH_ORIGINAL_COMMAND", None)
        # SSH runs each central endpoint in its own process, separate from the loop.
        host = subprocess.Popen(
            [sys.executable, eng.__file__, "remote-serve", name, "--dir", self.team],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        stream = Stream(host.stdout.fileno(), host.stdin.fileno())
        stopping = threading.Event()

        def dial():
            with host.stdin:
                worker = Connector(root / "journal.json", {who: driver}, to=f"one/{name}")
                try:
                    worker.connect(stream.send)
                    while not stopping.is_set() and (messages := stream.read(.05)) is not None:
                        for message in messages:
                            worker.receive(message)
                        worker.beat()
                        while driver.todo:
                            worker.ask(next(iter(worker.workers)), *driver.todo.pop(0))
                except BrokenPipeError:
                    pass  # Binding withdrawal can close the host while a heartbeat is on its way.
                finally:
                    worker.close()

        pool = ThreadPoolExecutor(max_workers=1)
        client = pool.submit(dial)

        def stop():
            stopping.set()
            try:
                host.wait(timeout=35)
            except subprocess.TimeoutExpired:
                host.kill()
                raise
            finally:
                host.wait()
                pool.shutdown()
                host.stdout.close()
            client.result()
            self.assertEqual(host.returncode, 0)
            log = Path(self.team, "loop.log")
            if log.exists():
                text = log.read_text()
                self.assertNotIn(f"REMOTE {name} ended:", text)
                self.assertNotIn(f"REMOTE {name} refused:", text)

        self.addCleanup(stop)

        def connected():
            if client.done():
                client.result()
                self.fail(f"{name} disconnected before it became idle")
            conn = self.connection(name)
            return conn if conn and conn != previous and self.remote(who).get("state") == "idle" else None

        self.until(connected)
        return driver, self.connection(name), host, stop

    def connection(self, name):
        with eng.data() as db:
            return remote_hub.load(db)["links"].get(name, {}).get("conn")

    def remote(self, who):
        with eng.data() as db:
            return remote_hub.status(db, eng.team()["remotes"], time.time()).get(who, {})

    def test_two_live_connectors_share_the_round_with_a_local_member(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(
            pane=self.window("ada", "-e", "CLAUDE_TOKENS=0")))
        self.configure(first=FIRST)
        first, first_conn, _, _ = self.pipe("first", "ben")
        local, remote_a, remote_b = (self.add(only=[who]) for who in ("ada", "ben", "cleo"))
        self.live()

        # Change another connector after the scheduler's observation but before delivery.
        judge = loop.judge

        def add_second(db, *args):
            result = judge(db, *args)
            cfg = eng.team()
            cfg["remotes"]["second"] = SECOND
            remote_hub.rebind(db, eng.team(), cfg)
            eng.write(cfg)
            return result

        with patch("loop.judge", add_second):
            self.round()
        self.assertEqual(self.got(), [self.line("next")])
        self.until(lambda: self.task(remote_a)["state"] == "DONE")
        self.assertEqual(self.connection("first"), first_conn)
        self.gets("ada", local)
        self.done("ada", local)

        second, old_conn, second_host, stop = self.pipe("second", "cleo")
        local = self.add(only=["ada"])
        remote_a = self.add(only=["ben"])
        self.round()
        self.until(lambda: self.task(remote_a)["state"] == self.task(remote_b)["state"] == "DONE")
        self.assertEqual(self.got(), [self.line("next")] * 2)
        self.assertEqual(first.text("got").splitlines(), ["next"] * 2)
        self.assertEqual(second.text("got").splitlines(), ["next"])
        shown = eng.screen(eng.status())
        self.assertIn("second online via first", shown)
        self.assertIn("third online via second", shown)
        _, _, _, _, rows = dash.members_part(dash.snapshot(), time.time(), 120)
        members = {row.key: "".join(text for text, _ in row) for row in rows}
        self.assertIn("ada", members)
        self.assertIn("second online via first", members["ben"])
        self.assertIn("third online via second", members["cleo"])
        self.assertEqual(self.connection("first"), first_conn)
        self.gets("ada", local)
        self.done("ada", local)

        self.configure(first=FIRST)
        self.until(lambda: second_host.poll() is not None)
        stop()
        self.assertEqual(self.remote("cleo"), {})
        self.assertIsNone(self.connection("second"))

        self.configure(first=FIRST, second={**SECOND, "host": "fourth"})
        _, new_conn, _, _ = self.pipe("second", "cleo")
        self.assertNotEqual(new_conn, old_conn)
        self.assertEqual(self.connection("first"), first_conn)
        self.assertEqual(self.remote("cleo")["host"], "fourth")
        local, remote_a, remote_b = (self.add(only=[who]) for who in ("ada", "ben", "cleo"))
        self.round()
        self.until(lambda: self.task(remote_a)["state"] == self.task(remote_b)["state"] == "DONE")
        self.assertEqual(self.got(), [self.line("next")] * 3)
        self.gets("ada", local)
        self.done("ada", local)

        with eng.data() as db:
            chat.run(db, eng.team(), "lead", "dm", target="ada", body="sample")
        remote_a, remote_b = (self.add(only=[who]) for who in ("ben", "cleo"))
        self.round()
        self.until(lambda: self.task(remote_a)["state"] == self.task(remote_b)["state"] == "DONE")
        inbox = FixedLine("inbox", "ada", program=str(Path(eng.__file__).resolve()), folder=eng.folder())
        self.assertEqual(self.got(), [self.line("next")] * 3 + [inbox])
