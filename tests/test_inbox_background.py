"""An inbox wake reaches the empty prompt of a member that has a background command, and nothing else there."""
import glob
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

from test_eng import eng
from domain.values import FixedLine
from engine import chat, chat_wake
from store.state import REFRESH_CLAIM, value
import test_chat_wake
import test_window


class RealTyping(test_window.Windows):
    def setUp(self):
        super().setUp()
        self.live()
        self.fixed = FixedLine("inbox", "ada", program=str(Path(eng.__file__).resolve()), folder=eng.folder())

    def registration(self):
        file, = glob.glob(os.path.join(self.dir, ".claude/sessions/*.json"))
        return file

    def session(self, **new):
        """What the session says about itself. A background command that never ends keeps it at "shell"."""
        file = self.registration()
        row = {**json.loads(Path(file).read_text()), "statusUpdatedAt": int(time.time() * 1000), **new}
        Path(file + ".test").write_text(json.dumps(row))
        os.replace(file + ".test", file)

    def typed(self):
        file = Path(self.dir, "ada.got")
        return file.read_text().splitlines() if file.exists() else []

    def chat(self, who, op, **args):
        with eng.data() as db:
            return chat.run(db, eng.team(), who, op, **args)

    def dm(self, body="sample"):
        return self.chat("lead", "dm", target="ada", body=body)

    def wake(self):
        with eng.data() as db:
            return (value(db, chat_wake.STATE) or {}).get("ada", {}).get("status")

    def restart(self, *env, shows="status"):
        """Another session takes the place of the first one."""
        self.tmux("kill-pane", "-t", self.pane())
        os.unlink(self.registration())
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", *env, "-e", f"HOME={self.dir}", sys.executable, test_window.FAKE, "ada")
        self.until(lambda: shows in self.tmux("capture-pane", "-p", "-t", pane))
        self.settings(lambda c: c["members"]["ada"].update(pane=pane))
        self.session(status="shell")

    def test_the_running_scheduler_wakes_once_beside_an_endless_command(self):
        self.session(status="shell")
        first = self.dm()
        with open(os.path.join(self.dir, "run.log"), "w") as log:
            engine = subprocess.Popen([sys.executable, eng.__file__, "run", "--dir", self.team], stdout=log, stderr=log)
        try:
            self.until(self.typed)
            self.until(lambda: self.wake() == "sent")
            self.until(lambda: json.loads(Path(self.registration()).read_text())["status"] == "idle")
            self.session(status="shell")
        finally:
            engine.send_signal(signal.SIGINT)
            try:
                engine.wait(timeout=10)
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
        self.round(400)
        self.assertEqual(self.typed(), [self.fixed])        # still unread, still the same message
        self.chat("ada", "ack", ref=first["id"], through=first["message_id"])
        self.dm("another")
        self.round()
        self.assertEqual(self.typed(), [self.fixed] * 2)

    def test_a_mention_by_the_lead_wakes_and_other_room_talk_does_not(self):
        room = self.chat("lead", "room_create", name="general")["id"]
        self.chat("ada", "join", ref=room)
        self.session(status="shell")
        self.chat("lead", "send", ref=room, body="for all")
        self.round()
        self.assertEqual(self.typed(), [])
        self.chat("lead", "send", ref=room, body="ping @ada")
        self.round()
        self.assertEqual(self.typed(), [self.fixed])

    def test_busy_or_asking_gets_nothing_until_the_prompt_is_back(self):
        self.dm()
        for status in ("busy", "waiting", "unknown"):
            self.session(status=status)
            self.round()
            self.assertEqual((self.typed(), self.wake()), ([], None), status)
        self.session(status="shell")
        self.round()
        self.assertEqual(self.typed(), [self.fixed])

    def test_a_draft_or_dialog_is_left_alone_and_tried_again_later(self):
        for name, how, shows in (("draft", "", "my own words"), ("dialog", "dialog", "1. Yes")):
            with self.subTest(name):
                self.how(how)
                self.restart("-e", "DRAFT=my own words", shows=shows)
                before = self.tmux("capture-pane", "-p", "-t", self.pane())
                self.dm(name)
                self.round(400)
                self.assertEqual((self.typed(), self.wake()), ([], "backoff"))
                self.assertEqual(self.tmux("capture-pane", "-p", "-t", self.pane()), before)
        self.how("")
        self.restart()
        self.round(10)
        self.assertEqual(self.typed(), [])      # the wait after a refusal still counts
        self.round(400)
        self.assertEqual(self.typed(), [self.fixed])

    def test_another_session_before_enter_gets_no_enter(self):
        self.session(status="shell")
        self.dm()
        real = test_window.window.type_line

        def replaced(cfg, pane, line, before_enter=None, *more):
            def last():
                self.session(status="shell", sessionId=str(uuid.uuid4()))
                before_enter()
            return real(cfg, pane, line, last, *more)

        with test_window.mock.patch("window.type_line", replaced):
            self.round()
        self.assertEqual((self.typed(), self.wake()), ([], "uncertain"))      # the line may stand there, so it never comes again
        self.round(400)
        self.assertEqual((self.typed(), self.wake()), ([], "uncertain"))


class Rules(test_chat_wake.ChatWakeRealServiceTests):
    def setUp(self):
        super().setUp()
        self.look(state="shell")
        with eng.data() as db:
            chat.run(db, eng.team(), "lead", "dm", target="ada", body="sample")

    def look(self, **new):
        self.member_states["ada"].update(new)
        with eng.data() as db:
            value(db, "states", dict(self.member_states))

    def member(self, **new):
        cfg = eng.team()
        cfg["members"]["ada"].update(new)
        eng.write(cfg)

    def test_guards_of_an_idle_member_hold(self):
        for name, bad, good in (("draft", dict(draft=True), dict(draft=None)), ("dialog", dict(dialog=True), dict(dialog=None)),
                                ("quota", dict(quota=0), dict(quota=None))):
            with self.subTest(name):
                self.look(**bad)
                self.assertEqual(self._step(), [])
                self.look(**good)
        self.member(out="sample")
        self.assertEqual(self._step(), [])
        cfg = eng.team()
        del cfg["members"]["ada"]["out"]
        eng.write(cfg)
        self.assertEqual(self._step(), ["ada"])

    def test_only_a_rotation_that_has_begun_holds_the_wake(self):
        self.member(manage_context=True)
        for state in ({"idle_rotation": {"ada": {"phase": phase}}} for phase in ("saving", "clearing", "blocked")):
            with self.subTest(state), eng.data() as db:
                value(db, "idle_rotation", state["idle_rotation"])
            self.assertEqual(self._step(), [])
        with eng.data() as db:
            value(db, "idle_rotation", {})
            value(db, REFRESH_CLAIM, dict(who="ada"))
        self.assertEqual(self._step(), [])
        with eng.data() as db:
            value(db, REFRESH_CLAIM, {})
        self.look(timer_end=self.now + 60)
        self.assertEqual(self._step(), [])
        self.look(timer_end=None)
        self.assertEqual(self._step(), ["ada"])

    def test_a_member_with_its_own_sender_or_state_command_must_be_idle(self):
        for extra in (dict(send=["sample"]), dict(state=["sample"]), dict(agent="codex")):
            with self.subTest(extra):
                old = eng.team()
                self.member(**extra)
                self.assertEqual(self._step(), [])
                eng.write(old)
        self.assertEqual(self._step(), ["ada"])

    def test_a_lead_must_still_be_idle(self):
        with eng.data() as db:
            chat.run(db, eng.team(), "ben", "dm", target="lead", body="sample")
        self.look(state="busy")
        self.lead_states["lead"]["state"] = "shell"
        self.assertEqual(self._step(), [])
        self.lead_states["lead"]["state"] = "idle"
        self.assertEqual(self._step(), ["lead"])

    def test_work_that_starts_before_enter_stops_it(self):
        look = self.writing(self.member_states, "ada", lambda db: self.member_states["ada"].update(state="busy"), at=2)
        self.assertEqual(self._step(observe_member=look), [])
        self.assertEqual(self.delivered, [])


for name in dir(test_chat_wake.ChatWakeRealServiceTests):
    if name.startswith("test_"):
        setattr(Rules, name, None)
