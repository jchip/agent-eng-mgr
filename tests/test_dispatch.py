"""The public loop hooks and the delivery fence survive extraction."""
import inspect
from unittest.mock import patch

from test_eng import Case, eng
import loop
from store import loop_notices


class Dispatch(Case):
    def test_loop_only_adapts_the_dispatch_calls(self):
        for hook in (loop.prepare_send, loop._run_cmd, loop.due_checks, loop.check_input, loop.run_one_check,
                     loop.run_checks, loop.parse_check_output, loop.busy_resources, loop.apply_checks,
                     loop.invoke_send, loop.run_send, loop.act):
            if hook.__module__ == "loop":
                self.assertLessEqual(len(inspect.getsourcelines(hook)[0]), 5, hook.__name__)

    def test_checks_and_sends_use_the_current_runner(self):
        check = dict(name="sample", run=["sample"])
        with patch("loop._run_cmd", return_value=(2, "busy", "", None)) as run:
            self.assertEqual(loop.invoke_send(["sample"], "line", retry_busy=True), (None, "busy"))
            run.assert_called_once_with(["sample"], "line\n", loop.SEND_TIMEOUT)
            self.assertEqual(loop.run_checks([check], {})[0]["error"], "exited 2")
            run.assert_called_with(["sample"], "{}", loop.CHECK_TIMEOUT)
        with patch("loop.run_one_check", side_effect=lambda c, text: c["name"]):
            self.assertEqual(loop.run_checks([check, dict(name="other")], {}), ["sample", "other"])

    def next_notice(self, db):
        task = eng.insert(db, title="sample", level="low", priority=2, kind="read")
        n = loop.notice("ACT", "next sample", "ada", task, "ready", "lead", loop.NEXT)
        loop_notices.insert(db, 1, n)
        return dict(loop_notices.by_key(db, n["key"]))

    def test_busy_results_expire_and_notices_stay_lead_only(self):
        cfg = dict(eng.team(), checks=[dict(name="sample")])
        result = dict(name="sample", ok=True, stdout='{"busy":{"bench":"work"},"tell":[{"key":"note","text":"ready"}]}')
        with eng.data() as db:
            notices = loop.apply_checks(db, cfg, [result], 10)
            self.assertEqual([(n["mark"], n["types"], n["helper"]) for n in notices], [("LATER", None, "lead")])
            self.assertEqual(loop.apply_checks(db, cfg, [result], 11), [])
            end = 11 + loop.CHECK_TTL
            self.assertIn("bench", loop.busy_resources(db, cfg, end))
            self.assertEqual(loop.busy_resources(db, cfg, end + 1), {})

    def test_pane_commits_before_enter_and_rechecks_session(self):
        cfg = dict(eng.team(), numbered=[])
        state = dict(state="idle", since=1, session="sample")
        with eng.data() as db:
            n = self.next_notice(db)

            def type_line(cfg, pane, text, before_enter):
                self.assertTrue(db.in_transaction)
                before_enter()
                self.assertFalse(db.in_transaction)
                self.assertEqual(loop_notices.typed_at(db, n["key"]), 100)

            with patch("window.type_line", side_effect=type_line) as typed, patch("window.server"), \
                    patch("window.seats"), patch("loop.look", return_value=state), patch("time.time", return_value=100):
                loop.act(db, cfg, None, dict(state, session="stale"), n["key"])
                typed.assert_not_called()
                loop.act(db, cfg, None, state, n["key"])
                typed.assert_called_once()

    def test_external_invocation_is_outside_the_write_lock(self):
        with eng.data() as db:
            n = self.next_notice(db)

        def invoke(*args, **kwargs):
            with patch("eng.PATIENCE", 0.1), eng.data() as other:
                self.assertTrue(loop_notices.typed_at(other, n["key"]))    # claimed, so nobody sends it twice
            return True, "started"

        job = dict(notice=n, cmd=["sample"], who="ada", key=n["key"], text=loop.line(loop.NEXT, "ada"))
        acts = []
        with patch("loop.invoke_send", side_effect=invoke), patch("loop.log", side_effect=OSError):
            loop.run_send(job, 10, acts)
        with eng.data() as db:
            self.assertEqual(loop_notices.typed_at(db, n["key"]), acts[0]["typed"])
