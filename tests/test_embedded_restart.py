"""A disposable engine process, private team and stand-ins that survive the engine."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from test_eng import Case, eng
import test_chat_delivery
import test_window
import loop
from agents.remote_connector import Connector
from domain.values import FixedLine
from engine import chat, chat_wake, embedded_runtime, remote_hub
from remote_fixture import StandIn
from store.state import value


def child(phase):
    if Path(os.environ["TEST_ADAPTER_TEAM"]).resolve() != Path(eng.folder()).resolve():
        raise RuntimeError("expected a temporary test team")
    fixture = test_chat_delivery.Inbox()
    fixture.cfg = eng.team()
    fixture.probes()
    folder = Path(eng.folder())
    threads = []

    def type_line(cfg, pane, line, *, before_enter):
        if phase == "queued":
            os._exit(21)
        before_enter()
        with (folder / "entered").open("a") as file:
            file.write(str(line) + "\n")
        if phase == "entered":
            os._exit(22)

    def probe(pane, seat):
        threads.append(threading.current_thread())
        return dict(fixture.idle(pane), pin=[pane, 8 if phase == "changed" else 7], model="sample", used=42)

    fixture.typed.side_effect = type_line
    loop.claude.side_effect = probe
    if phase == "conflict":
        loop.signs.return_value = ({"%1": dict(name="worker2", pid=7)}, {})
    with patch("loop.run_timed"), patch("subprocess.Popen") as launch:
        loop.run(2, 0)
        launch.assert_not_called()
    assert len(set(threads)) == 1 and not threads[0].is_alive(), threads
    assert not any(t.name == "embedded-adapter" for t in threading.enumerate())


class Restart(Case):
    def setUp(self):
        super().setUp()
        self.root = Path(self.team)
        cfg = eng.team()
        first = next(iter(cfg["members"].values()))
        cfg["members"] = {"worker1": dict(first, name="worker1", pane="%1"),
                          "worker2": dict(first, name="worker2", pane="%2"),
                          "far": {k: v for k, v in dict(first, name="far").items() if k != "pane"}}
        cfg["remotes"] = {"other": dict(host="second", members={"far": ["next", "inbox"]})}
        eng.write(cfg)
        self.cfg = cfg
        self.job = self.add(only=["worker1"])
        self.gets("worker1", self.job)
        with eng.data() as db:
            value(db, "tmux", test_chat_delivery.PIN)
            value(db, "mode", "live")
            chat.run(db, cfg, "lead", "dm", target="worker1", body="sample")
            value(db, "timed_wakes", {"worker2": "pending"})
            loop.keep(db, [loop.notice("NOW", "pending", None, None, "pending", "lead")], time.time())
            self.pending = eng.col(db, "SELECT id FROM notice WHERE key='pending' AND told IS NULL")
            self.assertEqual(len(self.pending), 1)
        self.connector = Connector(Path(self.dir) / "journal.json", {"far": StandIn(self.dir, "far")})
        self.addCleanup(self.connector.close)
        self.join()

    def join(self):
        self.up, self.down = [], []
        self.link = remote_hub.Link("other", self.cfg["remotes"], eng.data, {}, self.down.append)
        self.connector.connect(self.up.append)
        self.pump()

    def pump(self):
        while self.up or self.down:
            while self.up:
                self.link.receive(self.up.pop(0))
            while self.down:
                self.connector.receive(self.down.pop(0))

    def engine(self, phase="normal", code=0):
        result = subprocess.run([sys.executable, __file__, phase], capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, HOME=self.dir, TEST_ADAPTER_TEAM=self.team))
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(eng.team(), self.cfg)
        self.assertEqual(self.task(self.job)["state"], "RUNNING")
        with eng.data() as db:
            self.assertEqual(value(db, "timed_wakes"), {"worker2": "pending"})
            self.assertEqual(eng.col(db, "SELECT id FROM task"), [self.job])
            self.assertEqual(eng.col(db, "SELECT id FROM notice WHERE key='pending' AND told IS NULL"), self.pending)
            self.assertEqual(remote_hub.load(db)["members"]["far"]["conn"], self.link.conn)
            return value(db, "embedded"), value(db, chat_wake.STATE)["worker1"]

    def test_queued_crash_reattaches_once_while_remote_reconnects(self):
        first, queued = self.engine("queued", 21)
        self.assertEqual(queued["phase"], "queued")
        self.assertFalse((self.root / "entered").exists())
        live = eng.status()["embedded"]
        self.assertEqual(set(live["members"]), {"worker1", "worker2"})
        self.assertEqual(live["members"]["worker1"]["state"], "idle")
        self.assertNotRegex(json.dumps(live), "session|%1|pin|token")
        with eng.data() as db:
            no = remote_hub.submit(db, self.cfg["remotes"], "far", "inbox", {}, time.time())
        self.link.poll()
        self.connector.receive(self.down.pop(0))  # lost remote reply
        self.join()
        second, done = self.engine()
        third, again = self.engine()
        self.link.poll()
        self.pump()
        self.assertEqual(self.connector.drivers["far"].text("got"), "inbox")
        with eng.data() as db:
            self.assertEqual(remote_hub.outcome(db, "far", no, time.time())[0], "delivered")
        self.assertEqual(len({s["id"] for s in (first, second, third)}), 1)
        self.assertEqual(len({s["generation"] for s in (first, second, third)}), 3)
        self.assertEqual(third["state"], "stopped")
        self.assertEqual(done["status"], "sent")
        self.assertEqual(done["id"], queued["id"])
        self.assertEqual(again, done)
        self.assertEqual(len((self.root / "entered").read_text().splitlines()), 1)

    def test_crash_after_enter_never_replays_even_if_pid_reused(self):
        first, armed = self.engine("entered", 22)
        self.assertEqual(armed["phase"], "armed")
        with eng.data() as db:
            wakes = value(db, chat_wake.STATE)
            wakes["worker1"]["pid"] = os.getpid()
            value(db, chat_wake.STATE, wakes)
        for _ in range(2):
            current, result = self.engine()
            self.assertEqual(current["id"], first["id"])
            self.assertEqual((result["id"], result["status"]), (armed["id"], "uncertain"))
        self.assertEqual(len((self.root / "entered").read_text().splitlines()), 1)

    def test_queued_wake_cannot_follow_a_changed_owner_or_pin(self):
        _, queued = self.engine("queued", 21)
        for phase in ("conflict", "changed"):
            _, entry = self.engine(phase)
            self.assertEqual(entry["id"], queued["id"])
            self.assertFalse((self.root / "entered").exists())
        self.assertEqual(self.engine()[1]["status"], "sent")

    def test_snapshot_is_read_only_and_stale_members_lose_actions(self):
        self.engine("queued", 21)
        with eng.data() as db:
            marker = value(db, "embedded")
            snapshot = embedded_runtime.snapshot(db, self.cfg, value(db, "states"), marker["updated"] + 60)
            self.assertEqual(snapshot["state"], "disconnected")
            self.assertEqual(snapshot["members"]["worker1"]["actions"], [])
            self.assertEqual(snapshot["members"]["worker1"]["state"], "unreadable")
            self.assertEqual(value(db, "embedded"), marker)
        self.assertFalse((self.root / "entered").exists())

    def test_stale_generation_cannot_publish_or_replace_new_owner(self):
        with loop._service() as channel:
            with loop._service() as other:
                self.assertIs(other, channel)
            with eng.data() as db:
                newer = embedded_runtime._start(db)
                with self.assertRaises(eng.No):
                    embedded_runtime.observed(db, time.time())
        with eng.data() as db:
            self.assertEqual(value(db, "embedded"), newer)


class NativeRestart(test_window.Windows):
    def test_new_cli_process_reattaches_without_repeating_the_inbox_wake(self):
        self.settings(lambda cfg: cfg["members"]["ada"].update(
            pane=self.window("ada", "-e", "CLAUDE_TOKENS=0")))
        self.live()
        with eng.data() as db:
            chat.run(db, eng.team(), "lead", "dm", target="ada", body="sample")
        panes = self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}")
        snapshots = []
        for _ in range(2):
            result = subprocess.run([sys.executable, eng.__file__, "run", "--dir", self.team, "--rounds", "1"],
                                    timeout=30, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("the round failed", result.stdout)
            self.assertEqual(self.got(), [FixedLine("inbox", "ada", program=str(Path(eng.__file__).resolve()), folder=eng.folder())])
            self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"), panes)
            snapshots.append(eng.status())
        first, second = snapshots
        self.assertEqual(first["embedded"]["id"], second["embedded"]["id"])
        self.assertNotEqual(first["embedded"]["generation"], second["embedded"]["generation"])
        self.assertEqual(first["states"]["ada"]["session"], second["states"]["ada"]["session"])


if __name__ == "__main__":
    child(sys.argv[1])
