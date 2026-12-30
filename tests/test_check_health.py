"""Persist recent project check outcomes without activating disabled checks."""
import json
from pathlib import Path
import subprocess
import sys

from test_checks import CONTROL_SCRIPT
from test_eng import ROOT, eng
from test_loop import Loop
import loop


class CheckHealth(Loop):
    def setUp(self):
        super().setUp()
        self.control = Path(self.dir, "control")
        self.ran = Path(self.dir, "input")
        self.check = dict(name="sample", timeout=1,
                          run=[sys.executable, "-c", CONTROL_SCRIPT, str(self.control), str(self.ran)])

    def configure(self, *checks):
        eng.config("lead", json.dumps(dict(eng.team(), checks=checks)))

    def saved(self):
        with eng.data() as db:
            return loop.value(db, "checks") or {}

    def test_optional_boolean(self):
        for bad in (0, 1, None, "false"):
            self.no(r"checks\[0\].enabled: must be true or false", self.configure, dict(self.check, enabled=bad))
        for check in (self.check, dict(self.check, enabled=True), dict(self.check, enabled=False)):
            self.configure(check)
            self.assertEqual(loop.due_checks([check], {}, self.now), [check] if check.get("enabled", True) else [])

    def test_failure_timeout_recovery_and_legacy_state(self):
        self.configure(self.check)
        with eng.data() as db:
            loop.value(db, "checks", {"sample": dict(last_run=self.now - 60, ok_at=self.now - 60, seq=4)})
        failures = [({"mode": "raw", "raw": "private response"}, "broken JSON"),
                    ({"out": {"busy": {"private resource": "unknown"}}}, "unknown resource"),
                    ({"mode": "exit", "stderr": "bad\x1b[2J" + "x" * 300 + "\nmore"}, "exited 2"),
                    ({"mode": "sleep", "seconds": 3}, "timed out")]
        last_ok = self.now - 60
        for index, (control, reason) in enumerate(failures, 1):
            self.control.write_text(json.dumps(control))
            self.round(60)
            state = self.saved()["sample"]
            self.assertEqual((state["last_run"], state["ok_at"], state["err_seq"]), (self.now, last_ok, 5))
            self.assertEqual(len(state["history"]), index)
            entry = state["history"][-1]
            self.assertIs(entry["ok"], False)
            self.assertEqual(entry["at"], self.now)
            self.assertIn(reason, entry["summary"])
            self.assertLessEqual(len(entry["summary"]), 120)
            self.assertNotRegex(entry["summary"], r"private|[\x00-\x1f]")
        self.control.write_text(json.dumps({"out": {"busy": {"bench": "private"},
                                                    "tell": [{"key": "k", "text": "private"}]}}))
        self.round(60)
        state = self.saved()["sample"]
        self.assertEqual(state["history"][-1], dict(at=self.now, ok=True, summary="1 busy, 1 notice"))
        self.assertEqual((state["ok_at"], state["err_seq"]), (self.now, None))
        self.round(1)
        self.assertEqual(self.saved()["sample"]["history"], state["history"])

    def test_disabled_ignores_stale_busy_and_late_results(self):
        self.configure(self.check)
        self.control.write_text(json.dumps({"out": {"busy": {"bench": "occupied"}}}))
        self.round()
        original = self.saved()["sample"]
        self.assertEqual(eng.status()["machines"]["bench"]["busy"], "occupied")
        self.ran.rename(Path(self.dir, "first"))
        other = dict(name="other", run=[sys.executable, "-c", "print('{}')"])
        self.configure(dict(self.check, enabled=False), other)
        self.assertIsNone(eng.status()["machines"]["bench"]["busy"])
        self.gets("ada", self.add())
        with eng.data() as db:
            late = [dict(name="sample", ok=False, error="late")]
            self.assertEqual(loop.apply_checks(db, eng.team(), late, self.now), [])
        self.round(60)
        self.assertFalse(self.ran.exists())
        self.assertEqual(self.saved().get("sample"), original)
        self.assertEqual(self.saved()["other"]["history"], [dict(at=self.now, ok=True, summary="0 busy, 0 notices")])
        with eng.data() as db:
            self.assertFalse(any(n["key"].startswith("check-") for n in loop.value(db, "batch") or []))
        self.gets("ben", self.add(machines=["bench"]))
        self.configure(dict(self.check, enabled=False))
        self.round(loop.CHECK_TTL + 1)
        self.assertEqual(self.saved(), {"sample": original})
        self.control.write_text("{}")
        self.configure(dict(self.check, enabled=True))
        self.round()
        self.assertEqual(self.saved()["sample"]["history"], original["history"] + [
            dict(at=self.now, ok=True, summary="0 busy, 0 notices")])
        self.configure(other)
        self.round()
        self.assertNotIn("sample", self.saved())

    def test_five_most_recent_survive_restart(self):
        self.configure(self.check)
        self.control.write_text("{}")
        self.now -= 600
        times = []
        for _ in range(6):
            self.round(60)
            times.append(self.now)
        self.assertEqual([h["at"] for h in self.saved()["sample"]["history"]], times[-5:])
        subprocess.run([sys.executable, "-B", str(Path(ROOT, "eng", "eng.py")), "run", "--rounds", "1",
                        "--dir", self.team], check=True, timeout=15)
        state = self.saved()["sample"]
        self.assertGreater(state["last_run"], times[-1])
        self.assertEqual([h["at"] for h in state["history"]], times[-4:] + [state["last_run"]])
