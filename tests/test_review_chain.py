"""Opt-in automatic review, durable decisions and GO prerequisites on a private team."""
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
from unittest.mock import patch

from test_eng import Case, eng
import loop
from lead_wake import LeadWake
from store import chains, tasks
from store.state import value


class Chain(Case):
    def reports(self):
        with eng.data() as db:
            return loop.of_reports(db, eng.team())

    def cli(self, *args):
        text = io.StringIO()
        with redirect_stdout(text), redirect_stderr(text):
            eng.main(["add", "change", "--kind", "read", "--from", "lead", *args])
        return text.getvalue()

    def test_template_is_data_and_another_member_reviews(self):
        marker = Path(self.dir, "unwanted")
        branch = f"$(touch {marker})"
        raw = "{task} {job} {report} {line} {branch} {task.__class__}"
        result = self.cli("--job", "a {report}", "--branch", branch, "--with-look", raw, "--look-level", "medium")
        self.assertIn("Task 1 ", result)
        self.gets("ada", 1)
        self.done("ada", 1, line="done {job}")
        self.refused("ada", 2, "own work")
        self.assertEqual(self.task(2)["level"], "medium")
        expected = f"1 a {{report}} {self.file} done {{job}} {branch} {{task.__class__}}"
        self.assertIn(expected, eng.next_task("ben", 2))
        self.assertFalse(marker.exists())
        self.assertEqual(self.reports(), [])
        self.done("ben", 2, "GO")
        self.done("ben", 2, "GO")
        self.assertEqual([(r["mark"], r["task"]) for r in self.reports()], [("NOW", 2)])

    def test_repair_reuses_look_and_refreshes_report_across_restarts(self):
        follow = self.add(only=["dora"])
        with eng.data() as db:
            value(db, "ready_assignments", {"dora": dict(task=follow, at=1.)})
        self.cli("--then", str(follow), "--only", "ada", "--look-by", "ben")
        with eng.data() as db:
            self.assertFalse(value(db, "ready_assignments"))
        self.refused("dora", follow, "depends on task 2")
        self.gets("ada", 2)
        self.done("ada", 2)
        self.done("ada", 2)
        self.no("depends on task 3", eng.next_task, "dora", follow)
        self.gets("ben", 3)
        self.done("ben", 3, "NOGO", "missing check")
        self.no("already returned", self.done, "ben", 3, "GO")
        self.refused("dora", follow, "depends on task 2")
        self.assertIn("missing check", eng.next_task("ada"))
        repair = Path(self.dir, "second.txt")
        repair.write_text("fixed")
        eng.report("ada", 2, "DONE", "second pass", str(repair))
        self.assertIn(str(repair), self.task(3)["done_when"])
        self.assertEqual(self.task(3)["job"], str(repair))
        with eng.data() as db:
            self.assertEqual(tasks.look_ids(db, 2), [3])
            self.assertEqual(chains.source(db, 2)["round"], 2)
        self.gets("ben", 3)
        self.refused("dora", follow, "depends on task 3")
        self.done("ben", 3, "GO")
        self.assertEqual(self.reports(), [])
        self.gets("dora", follow)
        self.done("dora", follow)
        self.assertEqual([(r["task"], r["mark"]) for r in self.reports()], [(follow, "NOW")])

    def test_limit_requires_a_lead_decision_and_restarts_a_bounded_cycle(self):
        follow = self.add(only=["dora"])
        work = self.add(then=follow, look_rounds=2, only=["ada"], look_by=["ben"])
        review = work + 1
        for n in (1, 2):
            self.gets("ada", work)
            self.done("ada", work)
            self.edit(review, machines=["bench"])
            self.gets("ben", review)
            self.assertEqual(self.used(), {"bench": review})
            self.done("ben", review, "NOGO", "fix")
            self.assertFalse(self.used())
            if n == 1:
                self.assertEqual(self.reports(), [])
                self.assertEqual(self.task(work)["state"], "READY")
        self.assertEqual(self.task(work)["state"], "WAITS")
        self.no("WAITS", eng.next_task, "ada", work)
        self.refused("dora", follow, "depends")
        event, = self.reports()
        self.assertEqual(event["mark"], "NOW")
        self.assertIn("limit of 2", event["text"])
        self.assertIn(f"aem edit {work}", event["text"])
        LeadWake.mark_read(LeadWake.read_notices("lead"))
        self.edit(work, title="Revised")
        self.assertIn("limit of 2", LeadWake.read_notices("lead")[0]["text"])
        self.edit(work, state="READY")
        self.assertEqual(LeadWake.read_notices("lead"), [])
        self.gets("ada", work)
        self.done("ada", work)
        self.assertIn("Review round: 1 of 2", eng.show(review))
        self.gets("ben", review)
        self.done("ben", review, "GO")
        self.gets("dora", follow)

    def test_invalid_gates_cycles_and_edits_roll_back(self):
        follow = self.add(only=["dora"])
        for options, error in ((dict(then=9), "no task"), (dict(then=0), "existing"), (dict(then=2), "another"),
                               (dict(then=follow, after=[follow]), "itself"), (dict(then=follow, look_rounds=0), "positive"),
                               (dict(then=follow, kind="look"), "adding work"), (dict(look_rounds=2), "require"),
                               (dict(then=follow, look_at=[follow]), "automatic review")):
            with self.subTest(options=options):
                self.no(error, self.add, **options)
                with eng.data() as db:
                    self.assertEqual(len(tasks.all_tasks(db)), 1)
                    self.assertEqual(tasks.prerequisites(db, follow), [])
        work = self.add(then=follow, only=["ada"])
        self.no("automatic review", self.edit, work, needs_look=False)
        self.no("GO", self.edit, follow, after=[])
        self.no("itself", self.edit, work, after=[follow])
        self.gets("ada", work)
        self.done("ada", work)
        review = work + 1
        self.no("GO", self.edit, review, state="DROPPED")
        self.no("automatic review", self.edit, review, look_at=[])
        self.no("itself", self.edit, review, after=[follow])
        self.no("depends", eng.next_task, "dora", follow)

    def test_only_unstarted_targets_and_all_previous_prerequisites(self):
        earlier = self.add(only=["cleo"])
        target = self.add(after=[earlier], only=["dora"])
        self.gets("cleo", earlier)
        self.no("unstarted READY", self.add, then=earlier)
        self.add(then=target, only=["ada"])
        self.gets("ada", 3)
        self.done("ada", 3)
        self.gets("ben", 4)
        self.done("ben", 4, "GO")
        self.refused("dora", target, f"depends on task {earlier}")
        self.done("cleo", earlier)
        self.no("unstarted READY", self.add, then=earlier)
        self.gets("dora", target)

    def test_question_wakes_and_ordinary_done_stays_in_summary(self):
        self.cli("--with-look", "--only", "ada")
        self.gets("ada", 1)
        eng.report("ada", 1, "QUESTION", "which check?")
        self.assertEqual([r["mark"] for r in self.reports()], ["NOW"])
        eng.answer("lead", 1, "both")
        self.done("ada", 1)
        self.gets("ben", 2)
        eng.report("ben", 2, "QUESTION", "expected result?")
        ordinary = self.add(only=["cleo"])
        self.gets("cleo", ordinary)
        self.done("cleo", ordinary)
        self.assertEqual([(r["task"], r["mark"]) for r in self.reports()], [(1, "NOW"), (2, "NOW"), (ordinary, "LATER")])

    def test_early_reopen_cannot_reuse_an_old_report_or_evade_limit(self):
        work = self.add(with_look="", look_rounds=2, only=["ada"], look_by=["ben"])
        self.gets("ada", work)
        self.done("ada", work)
        self.gets("ben", 2)
        self.no("active review", self.edit, work, state="READY")
        self.done("ben", 2, "NOGO")
        self.edit(2, state="READY")
        self.gets("ada", work)
        second = Path(self.dir, "updated")
        second.write_text("new")
        eng.report("ada", work, "DONE", "fixed", str(second))
        self.assertIn(str(second), eng.next_task("ben"))
        self.done("ben", 2, "NOGO")
        self.assertEqual(self.task(work)["state"], "WAITS")

    def test_followup_with_an_ordinary_look_ends_on_go(self):
        follow = self.add(needs_look=True, only=["cleo"], look_by=["dora"])
        work = self.add(only=["ada"], then=follow, look_by=["ben"])
        self.gets("ada", work)
        self.done("ada", work)
        self.gets("ben", 3)
        self.done("ben", 3, "GO")
        self.gets("cleo", follow)
        self.done("cleo", follow)
        self.assertEqual(self.reports(), [])
        self.gets("dora", 4)
        self.done("dora", 4, "GO")
        self.assertEqual([(r["mark"], r["task"]) for r in self.reports()], [("NOW", 4)])

    def test_interruption_rolls_back_the_whole_report(self):
        self.add(with_look="", only=["ada"])
        self.gets("ada", 1)
        with patch.object(chains, "event", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.done("ada", 1)
        with eng.data() as db:
            self.assertEqual(tasks.look_ids(db, 1), [])
            self.assertEqual(chains.source(db, 1)["round"], 0)
        self.assertEqual(self.task(1)["state"], "RUNNING")
        self.done("ada", 1)
        self.assertEqual(self.task(2)["kind"], "look")

    def reviewed(self, **options):
        """Work of ada that ben is looking at."""
        work = self.add(only=["ada"], look_by=["ben"], **{"with_look": "", **options})
        self.gets("ada", work)
        self.done("ada", work)
        self.gets("ben", work + 1)
        return work, work + 1

    def told(self):
        return [(r["mark"], r["task"], r["text"].split(":")[0]) for r in self.reports()]

    def test_a_red_that_goes_on_reaches_the_lead(self):
        work = self.add(with_look="", only=["ada"])
        self.gets("ada", work)
        eng.report("ada", work, "RED", "stuck", self.file, keep=True)
        self.assertEqual(self.told(), [("NOW", work, "RED (going on)")])

    def test_a_review_failure_wakes_without_losing_the_round_limit(self):
        work, look = self.reviewed(look_rounds=2)
        self.done("ben", look, "RED", "check failed")
        self.assertEqual(self.told(), [("NOW", look, "RED")])
        self.gets("ada", work)
        self.done("ada", work)
        self.gets("ben", look)
        self.done("ben", look, "RED", "check still fails")
        self.assertEqual(self.task(work)["state"], "WAITS")
        self.assertEqual(len(self.reports()), 2)
        self.assertIn("limit of 2", self.reports()[1]["text"])

    def test_review_instructions_explain_when_to_escalate(self):
        work = self.add(with_look="", only=["ada"], look_by=["ben"])
        self.gets("ada", work)
        self.done("ada", work)
        self.assertIn("--escalate", eng.next_task("ben"))
        help_text = eng.parser().format_help()
        self.assertIn("automatic review chain, use --escalate", help_text)
        self.assertIn("Standalone and ordinary linked NOGO reports are urgent", help_text)

    def test_an_explicit_escalation_is_never_quiet(self):
        for name, on_task, on_report, rounds in (("report", False, True, 3), ("task", True, False, 3), ("limit", True, True, 1)):
            with self.subTest(name):
                self.new_team(name)
                _, look = self.reviewed(look_rounds=rounds, **({"escalate": True} if on_task else {}))
                eng.report("ben", look, "NOGO", "danger", self.file, escalate=on_report)
                events = self.told()
                self.assertEqual(len(events), 1)
                mark, no, text = events[0]
                self.assertEqual((mark, no), ("NOW", look))
                self.assertRegex(text, "limit of 1" if name == "limit" else "^NO GO$")      # at the limit, the decision

    def test_a_verdict_after_go_or_on_a_stopped_task_is_not_swallowed(self):
        _, look = self.reviewed()
        self.done("ben", look, "GO")
        self.done("ben", look, "NOGO", "seen too late")
        self.assertIn(("NOW", look, "NO GO"), self.told())
        for state, label in (("NOGO", "NO GO"), ("GO", "GO")):
            with self.subTest(held=state):
                self.new_team("held" + state)
                work, look = self.reviewed()
                self.edit(look, hold="stop here")
                before = self.task(look)["state"]
                self.done("ben", look, state, "stopped")
                self.assertEqual(self.told()[-1], ("NOW" if state == "NOGO" else "LATER", look, label))
                self.assertEqual((self.task(work)["state"], self.task(look)["state"]), ("DONE", before))

    def test_go_ends_the_chain_when_the_follow_up_was_dropped(self):
        follow = self.add()
        _, look = self.reviewed(then=follow)
        self.edit(follow, state="DROPPED")
        self.done("ben", look, "GO")
        self.assertEqual(self.told(), [("NOW", look, f"Chain complete at task {look}. GO")])

    def test_reopening_after_go_starts_a_new_cycle(self):
        work, look = self.reviewed(look_rounds=1)
        self.done("ben", look, "GO")
        self.edit(work, state="READY")
        self.assertNotIn("limit", self.task(work)["note"])
        self.gets("ada", work)
        self.done("ada", work)
        self.assertIn("Review round: 1 of 1", eng.show(look))
        self.assertIn("Review round: 1 of 1", eng.show(work))

    def test_cli_numbers(self):
        for flag, value in (("--then", "next"), ("--then", "-1"), ("--look-rounds", "x")):
            with self.subTest(flag=flag, value=value), self.assertRaises(SystemExit):
                self.cli(f"{flag}={value}")
        self.no("there is no task 9", eng.show, 9)
        with eng.data() as db:
            self.assertEqual(tasks.all_tasks(db), [])
