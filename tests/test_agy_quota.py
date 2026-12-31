"""Verified quota snapshots in a temporary team with synthetic pane probes."""

import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop


FIVE = {"remaining_fraction": 0, "reset_time": "2030-01-01T00:00:00.125Z", "reset_in_seconds": 1}
WEEK = {"remaining_fraction": 0.375, "reset_in_seconds": 900}
QUOTA = {"gemini-5h": FIVE, "gemini-weekly": WEEK, "3p-weekly": {"remaining_fraction": 1}}


class Quota(Case):
    def setUp(self):
        super().setUp()
        self.status = Path(self.new_team(".temp/eng-mgr")).resolve() / "status"
        self.status.mkdir(mode=0o700)
        self.file = self.status / "agy-one.json"
        self.birth = [int(time.time()) - 60, 0]
        (self.status / "agy-42.owner.json").write_text(json.dumps(dict(conversation_id="one", birth=self.birth)))
        for name, result in (("agents.agy_snapshot._process", ((42, self.birth), ())),
                             ("agents.agy_snapshot._started_at", self.birth[0]),
                             ("agents.member_probe._pane_state", {"state": "busy", "user_prompt": True}),
                             ("loop.live_lead_panes", {"%9"})):
            mock = patch(name, return_value=result)
            mock.start()
            self.addCleanup(mock.stop)

    def save(self, quota=QUOTA, **fields):
        payload = dict(conversation_id="one", workspace={"project_dir": str(Path(self.dir).resolve())},
                       agent_state="idle", context_window={"remaining_percentage": 82},
                       model={"quota_bucket": "gemini-weekly"}, quota=quota)
        self.file.write_text(json.dumps({**payload, **fields}))
        os.utime(self.file, (time.time() - 10,) * 2)
        return self.file.stat().st_mtime

    def read(self):
        return loop.agy_state({}, "%1")

    def test_both_windows_reset_precedence_and_session_boundary(self):
        stamp = self.save()
        expected = dict(five=0.0, five_reset=1893456000.125, weekly=37.5, weekly_reset=stamp + 900, at=stamp)
        self.assertEqual(self.read(), dict(state="idle", user_prompt=True, context_left=82, agy_quota=expected))
        os.utime(self.file, (self.birth[0] - 1,) * 2)
        self.assertEqual(self.read(), dict(state="busy", user_prompt=True))
        self.save(conversation_id="other")
        self.assertEqual(self.read(), dict(state="busy", user_prompt=True))
        self.save()
        (self.status / "agy-one.event.json").write_text(json.dumps(
            dict(event="SessionStart", session_id="one", at=int(time.time()))))
        self.assertEqual(self.read(), dict(state="busy", user_prompt=True))

    def test_bad_buckets_do_not_hide_other_readings(self):
        for bad in (None, [], True, False, -0.1, 1.01, "0", 10 ** 400):
            with self.subTest(bad=bad):
                self.save({"gemini-5h": {"remaining_fraction": bad}, "3p-5h": FIVE, "gemini-weekly": []})
                self.assertEqual(self.read(), dict(state="idle", user_prompt=True, context_left=82))
                stamp = self.save({"gemini-5h": {"remaining_fraction": bad}, "gemini-weekly": {"remaining_fraction": 1}},
                                  context_window=None, email=bad)
                self.assertEqual(self.read().get("agy_quota"), dict(weekly=100.0, at=stamp))
        for bad in (None, [], 1, {}, {"3p-5h": FIVE}):
            self.save(bad, email="test@example.invalid")
            self.assertNotIn("agy_quota", self.read())

    def test_optional_resets_and_unknown_account(self):
        for bad in (None, [], True, -1, "0", 10 ** 400):
            bucket = dict(FIVE, reset_time="2030-01-01T00:00:00", reset_in_seconds=bad)
            stamp = self.save({"gemini-5h": bucket}, email="a\ud800@example.invalid")
            self.assertEqual(self.read().get("agy_quota"), dict(five=0.0, at=stamp))
        stamp = self.save({"gemini-5h": dict(FIVE, reset_time="2030-02-30T00:00:00Z", reset_in_seconds=0)})
        self.assertEqual(self.read().get("agy_quota"), dict(five=0.0, five_reset=stamp, at=stamp))
        stamp = self.save({"gemini-weekly": dict(WEEK, reset_time="2030-01-01T00:00:00Z")}, model=None)
        self.assertEqual(self.read().get("agy_quota"), dict(weekly=37.5, weekly_reset=1893456000, at=stamp))

    def test_account_groups_survive_member_and_lead_storage_without_affecting_availability(self):
        cfg = eng.team()
        cfg["meta"].update(lead_panes={"lead": "%9"}, lead_agents={"lead": "agy"})
        cfg["members"]["ada"].update(agent="agy", state=["example"])
        cfg["members"]["ben"].update(agent="agy")
        eng.config("lead", json.dumps(cfg))
        server = ["1", "2"]
        states = {}
        for who in ("ada", "ben"):
            self.save(email=who + "@example.invalid")
            custom = dict(state="idle", used=7, quota=12, since=None, model="Other")
            with patch("loop.asked", return_value=custom):
                states[who] = dict(loop.look(cfg["members"][who], None), agent="agy")
        self.save(email=" ADA@example.invalid ")
        leads = loop.read_lead_context(cfg, server)
        with eng.data() as db:
            loop.value(db, "states", states)
            loop.value(db, "tmux", server)
            loop.value(db, "lead_context", leads)
            for who in states:
                self.assertTrue(eng.member_free(db, cfg, who, {"side": False}, states, {}))
        data = dash.snapshot()
        self.assertNotIn("example.invalid", json.dumps(data).lower())
        self.assertEqual(data["states"], states)
        self.assertEqual(states["ada"]["quota"], 12)
        self.assertNotIn("quota", states["ben"])
        first, second = (states[who].get("agy_quota", {}) for who in ("ada", "ben"))
        self.assertEqual((first.get("five"), second.get("weekly")), (0.0, 37.5))
        self.assertRegex(first["account"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(first["account"], second["account"])
        lead = data["lead_context"]["lead"]
        self.assertEqual(lead.get("agy_quota", {}).get("account"), first["account"])
