"""Seniority, availability and handoffs in temporary teams."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import time
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop


class Seniority(Case):
    def ranks(self, **ranks):
        cfg = eng.team()
        for who, rank in ranks.items():
            cfg["members"][who]["seniority"] = rank
        eng.config("lead", json.dumps(cfg))

    def observe(self, age=1000, lag=0, **states):
        now = time.time()
        with eng.data() as db:
            loop.value(db, "beat", now - lag)
            loop.value(db, "states", {w: dict(state=s, since=now - age, used=0) for w, s in states.items()})

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            eng.main([*args, "--from", "lead"])
        return out.getvalue(), err.getvalue()

    def test_config_and_minimum_validation(self):
        self.no("members.ada.seniority", self.ranks, ada="expert")
        self.no("seniority", self.add, seniority="expert")
        for rank in ("junior", "senior", "staff", "srstaff", "principal"):
            self.ranks(ada=rank)
            self.assertEqual(eng.team()["members"]["ada"]["seniority"], rank)

    def test_old_database_and_snapshot_without_assignment_table(self):
        with patch("store.assignment.ensure"):
            self.new_team("previous")
            with eng.data() as db:
                no = eng.insert(db, title="job", priority=2, kind="read", level="low")
        self.assertEqual(eng.status(dash.copied)["tasks"][0]["id"], no)
        self.gets("ada", no)

    def test_cli_edit_clear_show_and_warn(self):
        out, err = self.cli("add", "job", "--kind", "read", "--seniority", "staff", "--only", "ada")
        self.assertIn("Seniority: staff", out)
        self.assertRegex(err, "WARNING.*--only.*waiting")
        self.cli("edit", "1", "--seniority", "srstaff")
        self.assertIn("Seniority: srstaff", eng.show(1))
        self.assertEqual(eng.status(dash.copied)["tasks"][0]["seniority"], "srstaff")
        self.refused("ada", 1, "seniority")
        _, err = self.cli("edit", "1", "--only", "ben", "--seniority", "")
        self.assertIn("waiting", err)
        self.assertNotIn("Seniority:", eng.show(1))
        self.gets("ben", 1)

    def test_minimum_is_inclusive_and_explains_idle_members(self):
        self.ranks(ada="senior", ben="staff", cleo="principal")
        no = self.add(level="medium", seniority="staff")
        self.observe(ada="idle", ben="idle", cleo="idle", dora="idle")
        self.refused("ada", no, "seniority staff")
        self.refused("dora", no, "seniority staff")
        self.refused("cleo", no, "level")
        self.assertIn("seniority staff", eng.status()["plain"]["ada"])
        self.gets("ben", no)
        self.no("hold", self.edit, no, seniority="principal")
        self.assertIn("Seniority: staff", eng.show(no))

    def test_extremes_beat_first_flags_and_respect_availability(self):
        self.ranks(ada="staff", dora="srstaff", ben="senior", cleo="junior")
        cfg = eng.team()
        cfg["members"]["ada"].update(first=True, takes_first=["high"])
        eng.config("lead", json.dumps(cfg))
        hard = self.add(level="high")
        easy = self.add(level="low", seniority="senior")
        self.observe(ada="idle", dora="idle", ben="idle", cleo="idle")
        self.refused("ada", hard, "left for dora")
        self.refused("ada", easy, "left for ben")
        self.gets("dora", hard)
        self.observe(ada="idle", ben="busy")
        self.gets("ada", easy)

    def test_rank_does_not_override_never_or_a_machine_lease(self):
        self.ranks(ada="senior", dora="principal")
        first = self.add(machines=["bench"], only=["ben"])
        self.gets("ben", first)
        no = self.add(level="high", never=["dora"], machines=["bench"])
        self.refused("ada", no, "bench")
        self.done("ben", first)
        self.refused("dora", no, "somebody else")
        self.gets("ada", no)

    def test_exact_requests_and_answer_handoffs_require_the_minimum(self):
        self.ranks(ada="staff", ben="senior")
        no = self.add(seniority="staff", only=["ben", "ada"])
        self.no("seniority staff", eng.next_task, "ben", no)
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        self.no("seniority staff", lambda: eng.answer("lead", no, "second", to="ben"))
        self.assertEqual(self.task(no)["state"], "WAITS")

    def test_raising_the_minimum_before_an_answer_does_not_strand_work(self):
        self.ranks(ada="senior", ben="staff")
        no = self.add(seniority="senior")
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        self.edit(no, seniority="staff")
        eng.answer("lead", no, "second")
        self.gets("ben", no)

    def test_timed_reservation_prefers_free_ranked_candidates(self):
        self.ranks(ada="staff", dora="principal")
        no = self.add(level="high")
        self.observe(ada="idle", dora="busy")
        now = time.time()
        with eng.data() as db:
            eng.put(db, no, not_before=now + 180)
            loop.value(db, "mode", "live")  # Only prepare reservations in this temporary database.
            for state, expected in (("busy", "ada"), ("idle", "dora")):
                states = loop.value(db, "states")
                states["dora"]["state"] = state
                loop.value(db, "reservations", {})
                loop.prepare_timed(db, eng.team(), states, now, lambda *args: None)
                self.assertEqual(loop.value(db, "reservations")[str(no)]["member"], expected)

    def test_only_and_missing_observations_keep_the_return_with_its_owner(self):
        no = self.add(only=["ada"])
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        self.observe(ada="busy", ben="idle")
        eng.answer("lead", no, "second")
        self.refused("ben", no, "somebody else")
        self.edit(no, only=[])
        self.observe(ada="busy")
        self.refused("ben", no, "belongs")
        self.observe(ada="idle", ben="idle")
        self.refused("ben", no, "belongs")
        self.gets("ada", no)

    def test_busy_answer_needs_recent_observations_and_free_replacement(self):
        no = self.add()
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        self.observe(age=800, ada="busy", ben="idle")
        eng.answer("lead", no, "second")
        self.refused("ben", no, "belongs")
        self.observe(age=1500, lag=300, ada="busy", ben="idle")
        self.refused("ben", no, "belongs")
        self.observe(ada="busy", ben="busy")
        self.refused("ben", no, "belongs")
        self.observe(ada="busy", ben="idle")
        with eng.data() as db:
            loop.value(db, "awake", time.time() - 30)
        self.refused("ben", no, "belongs")
        with eng.data() as db:
            loop.value(db, "awake", time.time() - 1500)
        self.assertIn("busy", eng.status()["tasks"][0]["why"])
        self.assertIn("Answer: second", eng.next_task("ben"))
        self.assertEqual(self.task(no)["member"], "ben")
        self.no("RUNNING", eng.next_task, "ada", no)

    def test_repair_keeps_review_separation_and_minimum(self):
        self.ranks(ada="staff", ben="staff", cleo="junior", dora="principal")
        no = self.add(look_by=["ben"], seniority="staff")
        self.gets("ada", no)
        self.done("ada", no)
        self.gets("ben", no + 1)
        self.done("ben", no + 1, "NOGO")
        self.observe(ada="busy", ben="idle", cleo="idle", dora="idle")
        self.refused("ben", no, "looked at it")
        self.refused("cleo", no, "seniority staff")
        self.gets("dora", no)

    def test_long_busy_owner_keeps_running_work_and_answer_lease(self):
        no = self.add(machines=["bench"])
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        running = self.add(only=["ada"])
        self.gets("ada", running)
        self.observe(ada="busy", ben="idle")
        eng.answer("lead", no, "second")
        self.refused("ben", no, "belongs")
        self.assertEqual(self.used(), {"bench": no})
        self.assertEqual(self.task(running)["state"], "RUNNING")
        eng.free("ada", "bench")
        self.gets("ben", no)
        self.assertEqual(self.used(), {"bench": no})
        self.assertEqual(self.task(running)["member"], "ada")
