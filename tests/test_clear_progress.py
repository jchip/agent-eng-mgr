"""A task start and a token reading have different effects on clear warnings."""
import json
import os
from pathlib import Path
import sys
import time
from unittest import mock

from test_eng import Case, eng
from engine.session_activity import fresh
import loop


class ClearProgress(Case):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        clock = mock.patch("time.time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.sent = Path(self.dir) / "clear-lines"
        self.observe(430000)
        loop.mode("lead", "live")

    def observe(self, used):
        cfg = eng.team()
        m = cfg["members"]["ada"]
        m.pop("pane", None)
        m.update(state=[sys.executable, "-c", f"print('idle {used} 90.0')"], send=["false"],
                 answer_send=[sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.stdin.read()); print('typed')",
                              str(self.sent)])
        eng.config("lead", json.dumps(cfg))

    def saved(self):
        with eng.data() as db:
            loop.value(db, "saved", {"ada": {"at": self.now, "file": self.file}})

    def finish_task(self, who, *, idle_ok=False):
        task = self.add(only=[who])
        self.gets(who, task)
        self.now += 1
        os.utime(self.file, (self.now, self.now))
        self.done(who, task)
        if idle_ok:
            cfg = eng.team()
            cfg["limits"]["cache_minutes"] = {"red": 9}
            eng.config("lead", json.dumps(cfg))
            until = time.strftime("%H:%M", time.localtime(self.now + 1800))
            eng.idle_ok("lead", who, until, "wait for work")

    def warnings(self):
        with eng.data() as db:
            return eng.col(db, "SELECT text FROM notice WHERE mark = 'NOW' AND text LIKE '%nothing came of it%/clear%'")

    def assert_one_unconfirmed_clear(self):
        self.assertEqual(self.sent.read_text().splitlines(), ["/clear"])
        with eng.data() as db:
            clear = loop.value(db, "clear_contexts")["ada"]
        self.assertIsNone(clear["session"])
        self.assertNotIn("confirmed", clear)

    def test_direct_clear_warning_stays_quiet_after_same_member_finishes_next_task(self):
        self.finish_task("ada", idle_ok=True)
        loop.one_round()
        self.assert_one_unconfirmed_clear()

        self.now += 60
        self.finish_task("ada", idle_ok=True)
        self.now += loop.TELL
        loop.one_round()
        self.assertEqual(self.warnings(), [])
        self.assert_one_unconfirmed_clear()
        with eng.data() as db:
            self.assertIs(fresh(db, "ada", loop.value(db, "states")["ada"]), False)

    def test_raw_drop_to_zero_and_another_members_start_leave_warning(self):
        self.finish_task("ada")
        self.saved()
        loop.one_round()
        self.assert_one_unconfirmed_clear()

        self.now += 60
        self.observe(0)
        loop.one_round()
        self.assertEqual(eng.status()["states"]["ada"]["used"], 0)
        self.assert_one_unconfirmed_clear()
        self.finish_task("ben")

        self.observe(430000)
        self.saved()
        self.now += loop.TELL - 62
        loop.one_round()
        self.assertEqual(self.warnings(), [])
        self.now += 1
        loop.one_round()
        self.now += 60
        loop.one_round()
        self.assertEqual(len(self.warnings()), 1)
        self.assert_one_unconfirmed_clear()
