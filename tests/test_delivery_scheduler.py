"""Exercise concurrent delivery, deadlines and a claimed send across an engine crash."""
import json
import os
from pathlib import Path
from threading import Event
import signal
import sys
import time
from unittest.mock import patch

import test_observation_scheduler as fixture
from engine import send_claims
from engine.async_dispatch import targets
from engine.delivery_workers import DeliveryWorkers
from private_processes import born
from store.state import value
from test_eng import Case, eng


SENDER = '''
from pathlib import Path
from threading import Event
import select
import sys

folder, who = Path(sys.argv[1]), sys.argv[2]
line = sys.stdin.read().strip()
with (folder / "send.log").open("a") as out:
    print(who, line, file=out)
if who == "ada":
    with (folder / "send.gate").open("rb", buffering=0) as gate:
        if select.select([gate], [], [], 12)[0]:
            gate.read(1)
'''


class DeliveryScheduler(Case):
    def start(self, *, rounds=128, save=False):
        self.harness = fixture.ObservationScheduler()
        self.harness.dir, self.harness.team = self.dir, self.team
        self.addCleanup(self.harness.doCleanups)
        root = Path(self.team)
        self.sends = root / "send.log"
        path = root / "send.gate"
        os.mkfifo(path)
        self.gate = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.gate)
        original = eng.config

        def configure(who, text):
            cfg = json.loads(text)
            cfg["members"]["ben"] = dict(cfg["members"]["ada"], name="ben")
            for name, member in cfg["members"].items():
                member.pop("pane", None)
                member["send"] = [sys.executable, "-c", SENDER, str(root), name]
                member["state"] = [sys.executable, "-c", "print('idle 0 90')"]
                member["answer_send"] = member["send"]
            if save:
                cfg["members"]["ada"]["out"] = "sample"
            return original(who, json.dumps(cfg))

        engine = fixture.ENGINE
        if save:
            engine += f"\nsince = {time.time() - 600!r}\n"
            engine += """
def read_member(member, seat):
    used = 150000 if member["name"] == "ada" else 0
    return dict(state="idle", since=since, used=used, session="sample", name=member["name"], user_prompt=True)
loop.look = read_member
"""
        with patch("eng.config", side_effect=configure), patch.object(fixture, "ENGINE", engine):
            self.harness.start()
        self.add(only=["ben"])
        os.write(self.harness.gate, b"x" * rounds)

    def received(self, who):
        lines = self.sends.read_text().splitlines() if self.sends.exists() else []
        return [line.partition(" ")[2] for line in lines if line.startswith(who + " ")]

    def claimed(self):
        with eng.data() as db:
            return value(db, send_claims.KEY) or {}

    def test_a_blocked_sender_does_not_block_other_members_or_deadlines(self):
        self.start()
        self.harness.until(lambda: self.received("ada"))
        due, ids = self.harness.timers()
        self.harness.until(lambda: self.received("ben") and all(item["count"] for item in self.harness.items(ids)))
        items = self.harness.items(ids)
        self.assertEqual([item["count"] for item in items], [1, 1])
        self.assertLess(max(item["last"]["started"] - due for item in items), 1)
        self.assertIn("ready", items[1]["last"]["result"])
        self.assertTrue(self.claimed())
        self.assertEqual(self.received("ada"), [fixture.loop.line("next", "ada")])
        self.assertEqual(self.received("ben"), [fixture.loop.line("next", "ben")])
        os.write(self.gate, b"x")
        self.harness.until(lambda: not self.claimed())

    def test_a_replacement_during_preflight_never_receives_the_old_send(self):
        hold = """
from engine import async_send
probe = async_send.SendDelivery.probe
def gated(self, member):
    if member["name"] == "ada":
        note("probe")
        with (root / "probe.gate").open("rb", buffering=0) as gate:
            gate.read(1)
    return probe(self, member)
async_send.SendDelivery.probe = gated
"""
        path = Path(self.team, "probe.gate")
        os.mkfifo(path)
        gate = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, gate)
        with patch.object(fixture, "ENGINE", fixture.ENGINE + hold):
            self.start(rounds=1)
        self.harness.until(lambda: self.harness.rows("probe") and self.received("ben"))
        with eng.data() as db:
            states = value(db, "states")
            fixture._forget(db, "ada")
            value(db, "states", states)  # the replacement can look identical to an unversioned observer
        os.write(gate, b"x")
        due, ids = self.harness.timers()
        self.harness.until(lambda: all(item["count"] for item in self.harness.items(ids)))
        self.assertEqual(self.received("ada"), [])
        self.assertFalse(self.claimed())

    def test_engine_crash_after_claim_never_replays_the_send(self):
        self.start(save=True)
        self.harness.until(lambda: self.received("ada") and self.received("ben"))
        self.assertTrue(self.claimed())
        engine = self.harness.private.running()["_engine"]
        birth = born(engine)
        self.assertIsNotNone(birth)
        self.assertEqual(self.harness.private.running()["_engine"], engine)
        os.kill(engine, signal.SIGKILL)  # the supervised fixture's registered engine
        os.write(self.gate, b"x")      # release the old fixture's stand-in process
        due, ids = self.harness.timers()
        self.harness.until(lambda: all(item["count"] for item in self.harness.items(ids)))
        self.assertNotEqual(self.harness.private.running()["_engine"], engine)
        self.assertNotEqual(born(engine), birth)
        self.assertLess(max(item["last"]["started"] - due for item in self.harness.items(ids)), 1)
        self.assertEqual(self.received("ada"), [fixture.loop.line("save", "ada")])
        with eng.data() as db:
            self.assertTrue(db.execute("SELECT 1 FROM notice WHERE key LIKE 'uncertain delivery save-out ada %'").fetchone())


class WorkerAdmission(Case):
    def test_member_and_terminal_target_are_reserved_across_the_queue(self):
        pool = DeliveryWorkers(limit=1)
        self.addCleanup(pool.close)
        cfg, started, release = eng.team(), Event(), Event()
        self.addCleanup(release.set)
        result = []

        def block(_):
            started.set()
            self.assertTrue(release.wait(4))
            return "first"

        def finish(future):
            result.append(future.result())

        self.assertTrue(pool.submit(targets(cfg, "ada", "%1"), block, finish))
        self.assertTrue(started.wait(2))
        self.assertFalse(pool.submit(targets(cfg, "ada", "%3"), lambda _: None, finish))
        self.assertFalse(pool.submit(targets(cfg, "cleo", "%1"), lambda _: None, finish))
        self.assertTrue(pool.submit(targets(cfg, "ben", "%2"), lambda _: "second", finish))
        self.assertFalse(pool.submit(targets(cfg, "dora", "%4"), lambda _: None, finish))
        release.set()
        for _ in range(2):
            pool.ready.result(timeout=3)
            self.assertTrue(pool.step())
        self.assertEqual(result, ["first", "second"])
