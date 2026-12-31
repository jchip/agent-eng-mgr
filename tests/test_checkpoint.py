"""The lead's one-time save of a warm, idle member: from the warning's own command to the resumed task."""
import contextlib
import io
import json
import os
import shlex
import subprocess
import time
import unittest
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
from test_window import Windows
from engine import idle_rotation
from engine.member_context import checkpoint_wanted
from store import loop_notices
import loop
import test_idle_rotation

SAVE, NEXT = loop.SAVE, loop.NEXT


class Requests(FakeLive):
    """Ada works on a task, is idle for 20 minutes and has 60k tokens. Her cache ends in 8 minutes."""

    def setUp(self):
        super().setUp()
        self.now = int(self.now)
        p = patch("loop.session_of", lambda cfg, who: self.states[cfg["members"][who]["pane"]])
        p.start()
        self.addCleanup(p.stop)
        self.no_ = self.add(only=["ada"])
        self.gets("ada", self.no_)
        self.idle()

    def idle(self, ago=1200, left=480, **more):
        self.set("ada", ago=ago, **{"used": 60000, "cache_ends": self.now + left, **more})

    def warning(self):
        found = [n["text"] for n in self.lead_notices() if "Large idle context" in n["text"]]
        self.assertEqual(len(found), 1, found)
        return found[0]

    def run_text(self, text):
        """What the shell would run, through the real parser."""
        words = shlex.split(text)
        self.assertEqual(words[:2], ["python3", os.path.abspath(eng.__file__)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            eng.main(words[2:])
        return out.getvalue()

    def ask(self, name="ada", lead="lead"):
        return loop.checkpoint(eng.whose, lead, name)

    def refused(self, why, **kw):
        self.no(why, self.ask, **kw)
        with eng.data() as db:
            self.assertFalse(loop.value(db, "checkpoints"))
        self.round(15)
        self.assertNotIn(loop.line(SAVE, "ada"), self.typed_to())

    def observed(self):
        """The loop saw the member. Its automatic lines are not part of the test."""
        with eng.data() as db:
            loop.value(db, "states", {"ada": dict(self.states["%1"])})
            loop.value(db, "beat", self.now)

    def test_the_warning_names_a_command_that_saves_clears_and_resumes_once(self):
        before = json.dumps(eng.team())
        self.round()
        text = self.warning()
        self.assertNotIn("compact", text)
        command = text.split("To save it while warm: ")[1].splitlines()[0]
        self.assertTrue(command.endswith(" --from lead ada"), command)
        self.assertEqual(self.typed_to(), [])
        self.assertIn("checkpoint requested", self.run_text(command))
        self.assertIn("requested already", self.run_text(command))
        self.assertEqual(self.typed_to(), [])
        self.round(15)
        self.assertEqual(self.typed_to(), [loop.line(SAVE, "ada")])
        self.assertIn("sent it a context command at", self.run_text(command))
        self.round(15)
        self.assertEqual(self.typed_to(), [loop.line(SAVE, "ada")])           # asked once, and no clear without a handoff
        os.utime(self.file, (self.now, self.now))
        self.now += 5
        loop.save("ada", self.file)
        self.now += 1
        self.idle(ago=0, left=3600, asked=self.now - 10)
        self.observed()
        self.assertIn("AEM clears it", self.run_text(command))
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(SAVE, "ada"), "/clear"])
        self.set("ada", used=0, session="new", session_started_at=self.now, user_prompt=False)
        for _ in range(3):
            self.round(130)
        self.assertEqual(self.typed_to(), [loop.line(SAVE, "ada"), "/clear", loop.line(NEXT, "ada")])
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))
        self.assertEqual(self.task(self.no_)["state"], "RUNNING")
        self.assertEqual(json.dumps(eng.team()), before)

    def test_a_free_member_with_a_valid_report_is_cleared_without_a_save(self):
        self.done("ada", self.no_)
        os.utime(self.file, (self.now, self.now))
        self.idle(ago=0, left=3000)
        self.round(60)
        self.assertEqual(self.typed_to(), [])
        self.ask()
        self.round(15)
        self.assertEqual(self.typed_to(), ["/clear"])

    def test_a_request_counts_only_for_its_idle_time_and_session(self):
        for change in (dict(ago=0), dict(session="other")):
            with self.subTest(change=change):
                self.idle()
                self.observed()
                self.ask()
                self.idle(**change)
                self.typed.clear()
                self.round(1)
                self.round(14)
                self.assertNotIn(loop.line(SAVE, "ada"), self.typed_to())
                with eng.data() as db:
                    loop.value(db, "checkpoints", {})

    def test_what_changed_after_the_request_stops_the_save(self):
        for change in (dict(state="busy", wrote=self.now), dict(state="waiting"), dict(state="shell"), dict(cache_ends=self.now + 14)):
            with self.subTest(change=change):
                self.idle()
                self.observed()
                self.ask()
                self.states["%1"].update(change)
                self.typed.clear()
                self.round(15)
                self.assertNotIn(loop.line(SAVE, "ada"), self.typed_to())
                with eng.data() as db:
                    loop.value(db, "checkpoints", {})
        self.idle()
        self.observed()
        self.ask()
        self.typed.clear()
        look = loop.look
        with patch("loop.look", side_effect=lambda m, seat, seen=[]: seen.append(m) or (
                {**look(m, seat), "state": "busy"} if m["pane"] == "%1" and len([x for x in seen if x["pane"] == "%1"]) > 1 else look(m, seat))):
            self.round(1)                                                     # busy when the pane is looked at again
        self.assertEqual(self.typed_to(), [])

    def test_an_expired_request_does_not_keep_other_work_back(self):
        self.done("ada", self.no_)
        self.idle(ago=60, left=10)
        self.observed()
        with eng.data() as db:
            loop.value(db, "checkpoints", {"ada": {"episode": f"ada {self.now - 60} sess-ada", "at": self.now}})
        task = self.add(only=["ada"])
        self.round(400)
        self.round(15)
        self.assertEqual(self.typed_to(), [loop.line(NEXT, "ada")])
        self.assertEqual(self.task(task)["state"], "READY")

    def test_every_refusal_says_why_and_leaves_nothing(self):
        self.no("lead", self.ask, lead="ben")
        self.no("lead", self.ask, lead="ada")
        self.no("not a member. For the lead: aem compact", self.ask, name="lead")
        self.no("not seen yet", self.ask, name="ben")
        for why, change in (("busy", dict(state="busy", wrote=self.now)), ("waiting", dict(state="waiting")), ("shell", dict(state="shell")),
                            ("empty input line", dict(draft=True)), ("expiry is unknown", dict(cache_ends=None)),
                            ("cache has expired", dict(cache_ends=self.now)), ("timer of its own", dict(timer_end=self.now + 900))):
            with self.subTest(why=why):
                self.idle()
                self.states["%1"].update(change)
                self.states["%1"] = {k: v for k, v in self.states["%1"].items() if v is not None}
                self.observed()
                self.typed.clear()
                self.refused(why)
        self.idle()
        self.observed()
        for mode in ("dry", "off"):
            loop.mode("lead", mode)
            self.no("not live", self.ask)
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.value(db, "beat", self.now - loop.DEAD - 1)
        self.no("no round of the loop", self.ask)

    def test_paused_work_and_an_ended_wait_come_first(self):
        self.observed()
        with eng.data() as db:
            loop.value(db, "untils", {str(self.no_): dict(id=1, task=self.no_, member="ada", file="/x", matches=["x"], by=self.now, ended="matched")})
        self.no("log wait has ended", self.ask)
        with eng.data() as db:
            loop.value(db, "untils", {})
        self.edit(self.no_, hold="pause")
        self.no("task 1 is stopped", self.ask)
        eng.out("lead", "ada", "away")
        self.no("it is out", self.ask)

    def test_an_unmanaged_external_member_is_refused_and_its_warning_gives_no_command(self):
        for agent in ("codex", "agy"):
            for sender in ({}, dict(send=["start"], answer_send=["answer"])):
                with self.subTest(agent=agent, sender=sender):
                    cfg = eng.team()
                    cfg["limits"]["cache_minutes"] = {cfg["members"]["ada"]["group"]: 25}
                    cfg["members"]["ada"] = {**{k: v for k, v in cfg["members"]["ada"].items() if k not in ("send", "answer_send")}, "agent": agent, **sender}
                    eng.config("lead", json.dumps(cfg))
                    self.idle(agent=agent)
                    self.observed()
                    self.no("needs manage_context, send and answer_send", self.ask)
                    message = eng.status()["idle_cache"]["ada"]["message"]
                    self.assertIn("AEM can't save it now: it needs manage_context", message)
                    self.assertNotIn("checkpoint", message)

    def test_status_gives_the_command_and_an_expired_or_unknown_cache_gives_none(self):
        self.observed()
        self.assertIn("To save it while warm: python3 ", eng.status()["idle_cache"]["ada"]["message"])
        for ends in (self.now, None):
            self.states["%1"]["cache_ends"] = ends
            self.observed()
            message = eng.status()["idle_cache"]["ada"]["message"]
            self.assertNotIn("checkpoint", message)
            self.assertIn("fresh session", message)

    def test_a_display_name_finds_the_member_and_the_command_keeps_the_id(self):
        cfg = eng.team()
        cfg["members"]["m9"] = {**cfg["members"].pop("ada"), "name": "shown"}
        self.edit(self.no_, state="DROPPED")
        eng.write(cfg)
        with eng.data() as db:
            loop.value(db, "states", {"m9": dict(self.states["%1"])})
            loop.value(db, "beat", self.now)
        self.assertTrue(eng.status()["idle_cache"]["m9"]["message"].endswith(" --from lead m9"))
        self.assertIn("checkpoint requested", self.ask("shown"))


class Managed(test_idle_rotation.Rotation):
    """A managed Codex member: the request moves its checkpoint forward, and all of the rotation's proofs stay."""
    locals().update(dict.fromkeys(n for n in dir(test_idle_rotation.Rotation) if n.startswith("test_")))    # they run in their own file

    def ready(self, **screen):
        cfg = eng.team()
        cfg["limits"]["cache_minutes"] = {cfg["members"]["ada"]["group"]: 60}
        eng.config("lead", json.dumps(cfg))
        self.native_external("codex", context_left=60, **screen)
        self.no_ = self.add(only=["ada"])
        self.gets("ada", self.no_)
        self.round()
        self.round(30)

    def test_a_request_starts_the_verified_rotation_early_and_once(self):
        self.ready()
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(30)
            send.assert_not_called()
            self.assertIn("checkpoint requested", loop.checkpoint(eng.whose, "lead", "ada"))
            self.round(1)
            self.assertEqual((self.phase(), [c.args for c in send.call_args_list]), ("saving", [(["answer"], loop.line(SAVE, "ada"))]))
            self.assertIn("Nothing more is sent", loop.checkpoint(eng.whose, "lead", "ada"))
            self.round(15)
            self.assertEqual(send.call_count, 1)
            self.save()
            self.round(1)
            self.assertEqual((self.phase(), send.call_args.args), ("cleared", (["answer"], "/clear")))
        self.assertEqual(self.task(self.no_)["state"], "RUNNING")

    def test_report_clear_fulfills_the_checkpoint_without_a_thread_id(self):
        self.ready(user_prompt=True)
        os.utime(self.file, (self.now, self.now))
        self.done("ada", self.no_)
        self.assertIn("checkpoint requested", loop.checkpoint(eng.whose, "lead", "ada"))
        with eng.data() as db:
            request = loop.value(db, "checkpoints")["ada"]
            other = {"episode": "ben 1 ", "at": self.now}
            loop.value(db, "checkpoints", {"ada": request, "ben": other})
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(1)
            with eng.data() as db:
                item = loop.value(db, "idle_rotation")["ada"]
                self.assertEqual((item["phase"], item["key"], item["session"]),
                                 ("cleared", "idle-clear " + request["episode"], None))
            self.assertIn(self.file, self.inbox()[0])
            self.round(1)
            send.assert_called_once_with(["answer"], "/clear", retry_busy=False)
            with eng.data() as db:
                self.assertEqual(loop.value(db, "checkpoints"), {"ben": other})
                # Simulate an older database that retained the fulfilled request.
                loop.value(db, "checkpoints", {"ada": request, "ben": other})
                state = loop.value(db, "states")["ada"]
                self.assertEqual(request["episode"], f"ada {int(state['since'])} ")
                self.assertFalse(checkpoint_wanted(db, "ada", state))
            self.screen.pop("user_prompt")
            self.round(1)
            self.screen.update(user_prompt=False, context_left=100)
            self.round(1)
            send.assert_called_once()
            self.gets("ada", self.add(only=["ada"]))
            self.round(1)
            send.assert_called_once()
            self.round(299)
            self.assertEqual([c.args[1] for c in send.call_args_list], ["/clear", loop.line(SAVE, "ada")])

    def test_only_a_verified_reset_after_the_request_retires_it(self):
        self.ready()
        loop.checkpoint(eng.whose, "lead", "ada")
        with eng.data() as db:
            state = loop.value(db, "states")["ada"]
            request = loop.value(db, "checkpoints")["ada"]
            reset = {"phase": "cleared", "epoch": request["at"], "key": "idle-clear " + request["episode"]}
            for change in ({"phase": "blocked"}, {"phase": "clearing"}, {"key": None}, {"epoch": request["at"] - 1}, {}):
                with self.subTest(change=change):
                    loop.value(db, "idle_rotation", {"ada": {**reset, **change}})
                    self.assertIs(checkpoint_wanted(db, "ada", state), bool(change))

    def stale_save(self):
        """Run the old loop's two rounds. Only its checkpoint bookkeeping differed."""
        self.ready(user_prompt=True)
        os.utime(self.file, (self.now, self.now))
        self.done("ada", self.no_)
        loop.checkpoint(eng.whose, "lead", "ada")
        with eng.data() as db:
            episode = loop.value(db, "checkpoints")["ada"]["episode"]
        with patch("loop.invoke_send", return_value=(True, "verified")) as send, \
                patch.object(idle_rotation, "retire_checkpoint"), \
                patch.object(idle_rotation, "checkpoint_wanted", side_effect=lambda db, who, s: idle_rotation.episode(who, s) == episode):
            self.round(1)
            self.round(1)
        self.assertEqual([c.args[1] for c in send.call_args_list], ["/clear", loop.line(SAVE, "ada")])
        with eng.data() as db:
            item = idle_rotation.entry(db, "ada")
            self.assertEqual((item["phase"], item["key"]), ("saving", "idle-save " + episode))
            self.assertEqual(loop_notices.typed_at(db, "idle-clear " + episode), item["epoch"])
            self.assertGreater(loop_notices.typed_at(db, item["key"]), item["epoch"])
        self.now += 1
        self.file = os.path.join(self.dir, "handoff.md")
        with open(self.file, "w") as file:
            file.write("saved work")
        self.save()
        return episode

    def test_upgrade_resumes_after_duplicate_save_without_a_second_reset(self):
        episode = self.stale_save()
        task = self.add(only=["ada"], machines=["bench"])
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(3700)  # The old deadline passed before the upgrade.
            self.round(1)
            self.assertEqual(self.phase(), "cleared")
            send.assert_called_once_with(["answer"], loop.line(NEXT, "ada"), retry_busy=False)
        with eng.data() as db:
            item = idle_rotation.entry(db, "ada")
            self.assertEqual(item["key"], "idle-clear " + episode)
            self.assertEqual(item["epoch"], loop_notices.typed_at(db, item["key"]))
            self.assertNotIn("ada", loop.value(db, "checkpoints"))
            self.assertEqual(loop.value(db, "saved")["ada"]["file"], self.file)
        self.assertEqual(self.task(task)["state"], "READY")
        self.assertIn(f"Task {task} ", eng.next_task("ada"))
        self.assertEqual(self.used(), {"bench": task})

    def test_upgrade_requires_both_deliveries_and_the_registered_handoff(self):
        episode = self.stale_save()
        self.add(only=["ada"])
        by_key = loop_notices.by_key
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            for prefix in ("idle-clear ", "idle-save "):
                for damage in (None, {"typed": None}, {"typed": self.now + 30}, {"member": "other"}, {"types": "next"}):
                    def damaged(db, key):
                        row = by_key(db, key)
                        if key != prefix + episode:
                            return row
                        return {**row, **damage} if damage else None
                    with self.subTest(prefix=prefix, damage=damage), patch.object(loop_notices, "by_key", damaged):
                        self.round(1)
                        self.assertEqual(self.phase(), "saving")
                        send.assert_not_called()
            for request in (None, {"episode": "ada 1 ", "at": self.now - 20}, {"episode": episode, "at": self.now}):
                def read(db, key, *args):
                    if key == "checkpoints" and not args:
                        return {"ada": request}
                    return loop.value(db, key, *args)
                with self.subTest(request=request), patch("engine.member_context.value", read):
                    self.round(1)
                    self.assertEqual(self.phase(), "saving")
                    send.assert_not_called()
            for change in ({"draft": "text"}, {"dialog": "question"}, {"session": "other"}, {"timer_end": self.now + 600}):
                with self.subTest(change=change), patch.dict(self.screen, change):
                    self.round(1)
                    self.assertEqual(self.phase(), "saving")
                    send.assert_not_called()
            os.rename(self.file, self.file + ".missing")
            self.round(1)
            self.assertEqual(self.phase(), "saving")
            send.assert_not_called()

    def test_upgrade_does_not_discard_intervening_work(self):
        self.stale_save()
        task = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", task)
        with patch("loop.invoke_send", return_value=(True, "verified")) as send:
            self.round(1)
            self.assertEqual(self.phase(), "saving")
            send.assert_not_called()
        self.assertEqual(self.used(), {"bench": task})
        with eng.data() as db:
            self.assertEqual(loop.value(db, "saved")["ada"]["file"], self.file)

    def test_an_unverified_reset_is_not_bypassed(self):
        self.ready()
        with patch("loop.invoke_send", return_value=(True, "verified")):
            loop.checkpoint(eng.whose, "lead", "ada")
            self.round(1)
            self.save()
        with patch("loop.invoke_send", return_value=(False, "not verified")) as send:
            self.round(1)
            self.assertEqual(self.phase(), "blocked")
            with eng.data() as db:
                self.assertIn("ada", loop.value(db, "checkpoints"))
            self.no("earlier reset was not verified", loop.checkpoint, eng.whose, "lead", "ada")
            self.round(15)
            self.assertEqual(send.call_count, 1)

    def test_a_member_that_works_again_gets_nothing(self):
        self.ready()
        with patch("loop.invoke_send") as send:
            loop.checkpoint(eng.whose, "lead", "ada")
            self.screen["state"] = "busy"
            self.round(15)
            self.no("busy", loop.checkpoint, eng.whose, "lead", "ada")
            self.screen["state"] = "idle"
            self.round(15)
            send.assert_not_called()


class Live(Windows):
    """The real pane checks and the real command, against a made-up session on a private tmux server."""

    def test_command_to_resumed_task(self):
        self.settings(lambda c: c["limits"].update(cache_minutes={c["members"]["ada"]["group"]: 60}, idle_warning={c["members"]["ada"]["group"]: 1}))
        task = self.add(only=["ada"], machines=["bench"])
        self.gets("ada", task)
        self.live()
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.assertEqual(self.got(), ["work"])
        self.round(1)
        command = [*shlex.split(eng.command("checkpoint", "lead")), "ada"]
        p = subprocess.run(command, capture_output=True, text=True, cwd="/", timeout=20)
        self.assertEqual((p.returncode, p.stdout[:20]), (0, "checkpoint requested"), p.stderr)
        self.round(1)
        self.assertEqual(self.got(), ["work", self.line(SAVE)])
        self.round(1)
        self.assertEqual(self.got(), ["work", self.line(SAVE)])
        os.utime(self.file, (time.time(), time.time()))
        loop.save("ada", self.file)
        self.round()
        self.assertEqual(self.got(), ["work", self.line(SAVE), "/clear"])
        self.round(130)
        self.round(130)
        self.assertEqual(self.got(), ["work", self.line(SAVE), "/clear", self.line(NEXT)])
        self.assertIn(f"Read your handoff first: {self.file}", eng.next_task("ada"))
        self.assertEqual(self.used(), {"bench": task})


if __name__ == "__main__":
    unittest.main()
