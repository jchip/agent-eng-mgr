"""A lead's hold requests a safe stop. Only the member can confirm it."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

from test_eng import eng
from test_ctx import FakeLive
from test_window import Windows
import loop


class HoldStop(FakeLive):
    def test_owner_confirms_before_release_and_can_resume(self):
        task = self.add(machines=["bench"])
        self.gets("ada", task)
        other = self.add(only=["ada"])
        self.edit(task, state="READY", hold="pause")
        self.set("ada", "busy")
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.set("ada")
        self.round()
        self.round(30)
        self.assertEqual(self.typed_to(), [loop.line(loop.STOP, "ada")])
        self.assertIn(f"{task} now --file", eng.stop_msg("ada"))
        self.assertNotIn("pause", eng.stop_msg("ben"))
        self.no("does not run", eng.later, "ben", task, "now", self.file)
        self.no("needs --file", eng.later, "ada", task, "now")
        self.assertNotIn("YOUR TASK", eng.next_task("ada", other))
        self.assertEqual(self.task(task)["member"], "ada")
        self.assertEqual(self.used(), {"bench": task})
        self.assertIn("on hold", eng.later("ada", task, "now", self.file))
        held = self.task(task)
        self.assertEqual((held["state"], held["hold"], held["member"]), ("WAITS", "pause", None))
        self.assertEqual(self.used(), {})
        self.no("does not run", eng.later, "ada", task, "now", self.file)
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT member FROM worked_on WHERE task = ?", task), ["ada"])
            self.assertIsNone(loop.never_type(db, "ada", "idle", what=loop.NEXT))
        self.gets("ada", other)
        self.edit(task, state="READY")
        self.refused("ben", task, "belongs to ada")
        self.assertIn(f"Continue from state file: {self.file}", self.done("ada", other))
        self.assertEqual(self.used(), {"bench": task})

    def test_cancel_and_repeat_stop(self):
        task = self.add()
        self.gets("ada", task)
        self.set("ada")
        # A previous stop for a timed reservation is a different request.
        with eng.data() as db:
            loop.keep(db, [loop.notice("ACT", "stop ada 2", "ada", task, "timed", "", loop.STOP)], self.now)
            db.execute("UPDATE notice SET typed = ? WHERE key = 'stop ada 2'", (self.now,))
        for _ in range(2):
            self.edit(task, hold="pause")
            self.round()
            self.edit(task, state="READY")
            self.gets("ada", task)
        self.assertEqual(self.typed_to(), [loop.line(loop.STOP, "ada")] * 2)

    def test_side_stop_keeps_main_work_and_reassignment_keeps_credit(self):
        main = self.add(machines=["bench"])
        self.gets("ada", main)
        side = self.add(side=True, machines=["vm-1"])
        eng.next_task("ada", side)
        self.edit(side, hold="pause")
        self.assertIn(f"{side} now --file", eng.stop_msg("ada"))
        eng.later("ada", side, "now", self.file)
        self.assertEqual(self.used(), {"bench": main})
        with eng.data() as db:
            self.assertNotIn("ada", loop.value(db, "saved") or {})
        self.edit(side, state="READY", only=["ben"])
        self.gets("ben", side)
        self.done("ben", side)
        self.done("ada", main)
        review = self.add(kind="look", look_at=[side])
        self.refused("ada", review, "own work")

    def test_unhold_between_decision_and_delivery(self):
        task = self.add()
        self.gets("ada", task)
        self.edit(task, hold="pause")
        self.set("ada")
        judge = loop.judge
        def cancel(db, *args):
            found = judge(db, *args)
            self.assertIn(loop.STOP, [n["types"] for n in found])
            eng.put(db, task, state="READY", hold="")
            return found
        with patch("loop.judge", cancel):
            self.round()
        self.assertEqual(self.typed_to(), [])

    def test_send_uses_only_guarded_answer_line(self):
        path = Path(self.dir, "sent")
        send = [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.argv[2]+sys.stdin.read())", str(path)]
        cfg = eng.team()
        cfg["members"]["ada"].update(state=["unused"], send=send + ["new "], answer_send=send + ["answer "])
        eng.config("lead", json.dumps(cfg))
        task = self.add()
        self.set("ada", ago=150)
        self.round()
        first = f"new {loop.line(loop.NEXT, 'ada')}\n"
        self.assertEqual(path.read_text(), first)
        self.gets("ada", task)
        self.edit(task, hold="private reason")
        for state in ("waiting", "shell", "busy"):
            self.set("ada", state)
            self.round()
            self.assertEqual(path.read_text(), first)
        self.set("ada")
        self.round()
        self.round(30)
        stopped = first + f"answer {loop.line(loop.STOP, 'ada')}\n"
        self.assertEqual(path.read_text(), stopped)
        eng.later("ada", task, "now", self.file)
        # The old handout must not block resumption even without an intervening clear.
        self.now += loop.SETTLE + 1
        self.edit(task, state="READY")
        self.set("ada")
        self.round(150)
        self.assertEqual(path.read_text(), stopped + first)


class HoldWindow(Windows):
    def test_fixed_stop_then_next(self):
        task = self.add()
        self.gets("ada", task)
        self.add(only=["ada"])
        self.live()
        self.edit(task, hold="private reason")
        self.round()
        self.assertEqual(self.got(), [self.line("stop")])
        eng.later("ada", task, "now", self.file)
        self.round(1)
        self.assertEqual(self.got(), [self.line("stop"), "/clear"])
        self.round(150)
        self.assertEqual(self.got(), [self.line("stop"), "/clear", self.line("next")])
