"""Large idle contexts, independent of assignment and delivery paths."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from test_ctx import FakeLive
from domain.idle_cache import assess
from engine.idle_rotation import measurement
import dash
import loop


class CacheRisk(unittest.TestCase):
    def assess(self, seconds, agent=None, limits=None, **fields):
        cfg = {"members": {"m": {"group": "g", "agent": agent}}, "limits": limits or {}}
        return assess(cfg, "m", {"state": "idle", "since": 100, **fields}, 100 + seconds)

    def test_thresholds_are_inclusive_independent_and_group_specific(self):
        self.assertIsNone(self.assess(600, "codex", used=49999, context_left=71))
        self.assertEqual(self.assess(600, used=50000)["tokens"], 50000)
        limits = dict(idle_context={"g": 80000}, idle_context_percent={"g": 45})
        self.assertIsNone(self.assess(600, "codex", limits=limits, used=79999, context_left=56))
        self.assertTrue(self.assess(600, limits=limits, used=80000)["warn"])
        self.assertEqual(self.assess(600, "codex", limits=limits, context_left=55)["percent_used"], 45)
        self.assertEqual(self.assess(600, "codex", context_left=0)["percent_used"], 100)
        self.assertIsNone(self.assess(700, used=49000, limits={"idle_context": {"other": 10000}}))
        self.assertIsNone(assess({"members": {}}, "m", None, 600))
        self.assertIsNone(assess({"members": {"m": {"out": "away"}}}, "m",
                                 dict(state="idle", since=0, used=50000), 700))

    def test_display_fields_do_not_trigger_token_warnings(self):
        fields = dict(context_left=5, context_input_tokens=100000, context_output_tokens=5000)
        for agent in (None, "claude", "agy"):
            self.assertIsNone(self.assess(600, agent, used=10000, **fields))
            risk = self.assess(600, agent, used=50000, **fields)
            self.assertEqual((risk["tokens"], risk["percent_used"]), (50000, None))
            self.assertIsNone(self.assess(600, agent, used=50000, context_unknown=True, **fields))
        risk = self.assess(600, "codex", used=10000, **fields)
        self.assertIsNotNone(risk)
        self.assertEqual(risk["percent_used"], 95)

    def test_rotation_uses_the_assistants_measurement(self):
        for agent, empty in ((None, False), ("claude", False), ("agy", None)):
            member = {"agent": agent}
            self.assertIs(measurement(member, dict(used=0, context_left=5)), empty)
            self.assertIsNone(measurement(member, dict(used=1, context_unknown=True, context_left=100)))
            self.assertIs(measurement(member, dict(used=1, context_left=100)), True)
        for left in (5, 100):
            self.assertIs(measurement({"agent": "codex"}, dict(used=0, context_left=left)), left < 100)

    def test_only_measured_idle_states(self):
        for state in ("busy", "waiting", "draft", "shell", "gone", "unreadable"):
            self.assertIsNone(self.assess(2000, state=state, used=90000, context_left=5))
        for fields in ({}, {"context_unknown": True, "used": 60000}, {"context_left": -1},
                       {"since": None, "used": 60000}, {"draft": True, "used": 60000}):
            self.assertIsNone(self.assess(2000, **fields))

    def test_codex_default_and_unknown_fallback(self):
        self.assertFalse(self.assess(1199, "codex", context_left=70)["warn"])
        risk = self.assess(1200, "codex", context_left=70)
        self.assertEqual((risk["source"], risk["risk"]), ("estimated", "expiring"))
        self.assertIsNone(risk["tokens"])
        self.assertIn("30% used", risk["message"])
        self.assertNotIn("tokens", risk["message"])
        self.assertEqual(self.assess(1800, "codex", context_left=70)["risk"], "expired")
        custom = self.assess(1800, "codex", {"cache_minutes": {"g": 60}}, context_left=70)
        self.assertFalse(custom["warn"])
        for agent in (None, "agy"):
            self.assertFalse(self.assess(599, agent, used=60000)["warn"])
            risk = self.assess(600, agent, used=60000)
            self.assertTrue(risk["warn"])
            self.assertEqual(risk["source"], "unknown")
            self.assertIn("unknown", risk["message"])

    def test_earliest_deadline_and_short_window(self):
        limits = {"cache_minutes": {"g": 5}}
        args = dict(used=70000, agent="codex", limits=limits, cache_ends=900)
        self.assertFalse(self.assess(149, **args)["warn"])
        self.assertEqual(self.assess(150, **args)["risk"], "expiring")
        self.assertEqual(self.assess(300, **args)["source"], "estimated")
        args["cache_ends"] = 220
        self.assertFalse(self.assess(59, **args)["warn"])
        self.assertEqual(self.assess(60, **args)["source"], "observed")
        self.assertTrue(self.assess(60, **args)["warn"])
        self.assertEqual(self.assess(120, **args)["risk"], "expired")
        self.assertEqual(self.assess(0, used=50000, cache_ends=80)["risk"], "expired")


class CacheLoop(FakeLive):
    def alerts(self):
        return [n for n in self.lead_notices() if "Large idle context" in n["text"]]

    def configure(self, **settings):
        cfg = eng.team()
        cfg["members"]["ada"].update(settings)
        eng.config("lead", json.dumps(cfg))

    def test_warning_survives_expiry_and_rearms_after_activity(self):
        self.set("ada", ago=1199, used=50000, cache_ends=self.now + 601)
        self.round()
        self.assertFalse(self.alerts())
        self.round(1)
        first, = self.alerts()
        self.assertEqual(first["mark"], "NOW")
        for text in ("50,000 tokens", "idle 20 min", "observed", "AEM takes care of it in this round"):
            self.assertIn(text, first["text"])
        self.round(600)
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(eng.status()["idle_cache"]["ada"]["risk"], "expired")
        self.set("ada", "busy", used=50000, wrote=self.now)
        self.round(1)
        self.assertFalse(eng.status()["idle_cache"])
        self.set("ada", used=50000, cache_ends=self.now - 1)
        self.round(1)
        self.assertEqual(len(self.alerts()), 2)

    def test_codex_percentage_status_and_dashboard_keep_the_task(self):
        self.configure(agent="codex")
        task = self.add("pending work", only=["ada"])
        self.gets("ada", task)
        self.set("ada", ago=1200, context_left=70)
        with patch("window.carriers", return_value={"%1": {"ada"}}):
            self.round()
        self.assertEqual(self.typed_to(), [])
        alert, = self.alerts()
        snap = dash.snapshot()
        info = snap["idle_cache"]["ada"]
        self.assertIn(info["message"], alert["text"])
        self.assertIn(info["message"], eng.screen(snap))
        self.assertIn("estimated", info["message"])
        self.assertEqual(info["idle_seconds"], 1200)
        self.assertEqual(snap["members"]["ada"], [task])
        row = next(r for r in dash.members_part(snap, self.now, 80)[4] if r.key == "ada")
        self.assertIn("CACHE", "".join(text for text, _ in row))
        self.assertIn(info["message"], row.details)
        self.assertIn("pending work", " ".join(row.details))
        self.assertNotIn("tokens", " ".join(row.details))
        self.assertIn("CACHE!", dash.plain(dash.picture(snap, 95, 35, self.now)))

    def test_metrics_disappearing_and_returning_do_not_repeat_warning(self):
        self.set("ada", ago=900, used=50000, cache_ends=self.now - 1)
        self.round()
        for amount in (49999, 50000):
            self.states["%1"]["used"] = amount
            self.round(15)
            self.assertEqual("ada" in eng.status()["idle_cache"], amount == 50000)
        self.assertEqual(len(self.alerts()), 1)
        self.now += loop.DEAD + 1
        self.assertFalse(eng.status()["idle_cache"])

    def test_unmeasured_context_does_not_invent_zero_tokens(self):
        with eng.data() as db:
            loop.value(db, "states", {"ada": dict(state="idle", since=self.now - 900, context_unknown=True)})
        snapshot = dash.snapshot()
        self.assertFalse(snapshot["idle_cache"])
        self.assertNotIn("0k", eng.screen(snapshot))
        row = next(r for r in dash.members_part(snapshot, self.now, 100)[4] if r.key == "ada")
        self.assertNotIn("0 tokens", " ".join(row.details))

    def test_agy_wait_and_side_work_do_not_hide_risk(self):
        self.configure(agent="agy")
        main = self.add(only=["ada"])
        self.gets("ada", main)
        side = self.add(side=True, only=["ada"])
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        by = time.strftime("%H:%M", time.localtime(self.now + 1200))
        eng.until("ada", main, str(Path(self.dir, "log")), ["done"], by)
        self.set("ada", ago=600, used=50000)
        with patch("window.carriers", return_value={"%1": {"ada"}}):
            self.round()
        self.assertFalse(self.alerts())
        self.assertIn("unknown", eng.status()["idle_cache"]["ada"]["message"])
        self.assertIn("waits for log", eng.status()["plain"]["ada"])
        self.assertEqual(self.typed_to(), [])

    def test_hold_still_stops_and_finished_idle_ok_still_warns(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.edit(task, hold="pause")
        self.set("ada", ago=900, used=90000, cache_ends=self.now - 1)
        other = self.add(only=["ben"])
        self.gets("ben", other)
        self.done("ben", other)
        eng.idle_ok("lead", "ben", time.strftime("%H:%M", time.localtime(self.now + 1200)), "waiting")
        self.set("ben", ago=900, used=50000, cache_ends=self.now - 1)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.STOP, "ada")])
        self.assertEqual(set(eng.status()["idle_cache"]), {"ada", "ben"})
        self.assertEqual(self.alerts()[0]["text"].count("Large idle context"), 2)

    def test_already_expired_pending_work_never_probes_or_saves(self):
        self.add(only=["ada"])
        self.set("ada", ago=1800, used=150000, cache_ends=self.now - 60)
        self.round()
        self.assertEqual(self.typed_to(), [])
        alert, = self.alerts()
        self.assertIn("expired", alert["text"])
        self.assertIn("fresh session", alert["text"])
        self.assertNotIn("save or compact", alert["text"])

    def test_expired_running_task_does_not_get_a_check_in_prompt(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.set("ada", ago=1200, used=50000, cache_ends=self.now - 1)
        self.round(180)
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_expiry_during_pane_recheck_blocks_save(self):
        self.set("ada", ago=900, used=60000, cache_ends=self.now + 1)
        act = loop.act

        def delay(*args):
            self.now += 1
            return act(*args)

        with patch("loop.act", side_effect=delay) as delivered:
            self.round()
        delivered.assert_called_once()
        self.assertFalse(self.typed_to())

    def test_expiry_after_external_preparation_blocks_save(self):
        self.configure(state=["state"], send=["start"], answer_send=["resume"])
        self.set("ada", ago=900, used=60000, cache_ends=self.now + 1)
        send = loop.run_send

        def delay(*args):
            self.now += 1
            return send(*args)

        with patch("window.carriers", return_value={"%1": {"ada"}}), patch("loop.invoke_send") as invoke, \
                patch("loop.run_send", side_effect=delay) as prepared:
            self.round()
        prepared.assert_called_once()
        invoke.assert_not_called()

    def test_expired_cache_preserves_a_real_log_completion(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        log = Path(self.dir, "log")
        eng.until("ada", task, str(log), ["done"], time.strftime("%H:%M", time.localtime(self.now + 1200)))
        self.set("ada", ago=1200, used=50000, cache_ends=self.now - 1)
        self.round()
        self.assertFalse(self.typed_to())
        log.write_text("done\n")
        self.round(15)
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
        self.assertIn("WAIT ENDED", eng.next_task("ada"))
        self.assertFalse(self.alerts())


class CacheSettings(Case):
    def test_percentage_range(self):
        cfg = eng.team()
        for n in (0, 101, 3.5, True, "30", 1, 100):
            cfg["limits"]["idle_context_percent"] = {"red": n}
            with self.subTest(n=n):
                if type(n) is int and 1 <= n <= 100:
                    eng.config("lead", json.dumps(cfg))
                else:
                    self.no("idle_context_percent", eng.config, "lead", json.dumps(cfg))

    def test_restart_retains_idle_episode_and_json_reports_unknown(self):
        cfg = eng.team()
        cfg["meta"]["tmux"] = str(Path(self.dir, "private"))
        for member in cfg["members"].values():
            member.pop("pane", None)
        cfg["members"]["ada"]["state"] = [sys.executable, "-c", "print('idle 50000 ?')"]
        eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            loop.value(db, "states", {"ada": dict(state="idle", used=50000, since=time.time() - 700)})

        def cli(*args):
            return subprocess.run([sys.executable, "-B", eng.__file__, *args, "--dir", self.team],
                                  check=True, capture_output=True, text=True, timeout=20).stdout

        for _ in range(2):
            cli("run", "--rounds", "1")
        risk = json.loads(cli("status", "--json"))["idle_cache"]["ada"]
        self.assertIn(risk["message"], cli("status"))
        self.assertEqual(risk["risk"], "unknown")
        with eng.data() as db:
            notes = db.execute("SELECT text FROM notice WHERE mark='NOW'").fetchall()
        self.assertEqual(sum("Large idle context" in n[0] for n in notes), 1)
