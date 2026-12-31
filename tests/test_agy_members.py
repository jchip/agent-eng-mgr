"""Synthetic agy members and fail-closed delivery guards."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_eng import Case, ROOT, eng
from agents import agy
from agents.agy_delivery import Capture
from store.state import SERVER_PIN
import loop
import shuffle


CUSTOM = "\ue0b0 ◆ sample 42% \ue0b2\n\ue0b0 ◇ 12k / 48k \ue0b2"
RULE = "─" * 60
EMPTY = f"{RULE}\n> \n{RULE}\n{CUSTOM}"


class AgyMembers(Case):
    def configure(self, **values):
        cfg = eng.team()
        cfg["members"]["ben"].update(agent="agy", **values)
        eng.config("lead", json.dumps(cfg))
        return cfg

    def test_config_and_pane_resolution(self):
        cfg = self.configure(pane="%19")
        with eng.data() as db:
            numbered = loop.placed(cfg, db, ({}, {}))
            self.assertEqual(numbered["members"]["ben"]["pane"], "%19")
            self.assertIn("ben", numbered["numbered"])
            claimed = loop.placed(cfg, db, ({}, {"%20": {"ben"}}))
            self.assertEqual(claimed["members"]["ben"]["pane"], "%20")
            self.assertIn("ben", claimed["env"])
            for carriers in ({"%19": {"other"}}, {"%20": {"ben", "other"}},
                             {"%20": {"ben"}, "%21": {"ben"}}):
                self.assertNotIn("pane", loop.placed(cfg, db, ({}, carriers))["members"]["ben"])

    def test_observe_foreground_and_explicit_state_metadata(self):
        cfg = self.configure(pane="%19", state=["example"])
        def tmux(cfg, command, *args):
            return "0 2 0 0 agy" if command == "display-message" else "> "
        with mock.patch.object(agy, "observe", return_value={"state": "idle", "model": "sample", "effort": "high"}), \
             mock.patch("window.tmux", tmux), \
             mock.patch("loop.asked", return_value={"state": "busy", "since": None, "used": 12}):
            state = loop.look(cfg["members"]["ben"], None)
            self.assertEqual((state["state"], state["model"], state["effort"]), ("busy", "sample", "high"))
            self.assertEqual(loop.agy_state(cfg, "%19")["state"], "idle")
        with mock.patch("loop.asked", return_value={"state": "idle", "since": None, "used": 12}), \
             mock.patch("loop.agy_state", return_value={"state": "waiting", "model": "sample"}):
            self.assertEqual(loop.look(cfg["members"]["ben"], None)["state"], "waiting")
        for response in ("0 2 0 0 sh", "0 2 1 0 agy", "0 2 0 1 agy", ""):
            with self.subTest(response=response), mock.patch("window.tmux", return_value=response):
                self.assertNotEqual(loop.agy_state(cfg, "%19")["state"], "idle")

    def test_custom_footer_needs_current_idle_and_empty_frame(self):
        member = self.configure(pane="%19", state=["example"])["members"]["ben"]
        def read(text=EMPTY, state="idle", y=1, x=2):
            position = ("here", y, x, 0, 0, "agy", "0")
            with mock.patch("agents.agy_snapshot._process", return_value=None), \
                 mock.patch.object(agy.terminal_read, "agy_pane", return_value=position), \
                 mock.patch.object(agy.terminal_read, "capture", return_value=text), \
                 mock.patch("loop.asked", return_value={"state": state, "used": 7}):
                return loop.look(member, None)
        self.assertEqual(read(), {"state": "idle", "used": 7})
        stacked = EMPTY.replace(CUSTOM, "? for shortcuts    Example · high\n" + CUSTOM)
        self.assertEqual(read(stacked)["state"], "idle")
        self.assertEqual(read(EMPTY.replace(CUSTOM, "◆ 40%"))["state"], "idle")
        for state in ("busy", "waiting", "unreadable", "unknown", "gone"):
            self.assertEqual(read(state=state)["state"], state)
        for text in (None, "", ">", EMPTY.replace("> ", "> draft"), EMPTY.replace("> ", "> \n  more"),
                     EMPTY.replace(RULE, RULE[:-1], 1), EMPTY.split(CUSTOM)[0],
                     EMPTY + "\n" + EMPTY, EMPTY + "\n> 1. Yes", EMPTY + "\nRequesting permission for: sample",
                     EMPTY + "\nRun this command?", EMPTY + "\nGrant requested permission?",
                     EMPTY + "\nPress Enter to confirm or Esc to cancel", EMPTY + "\nState: busy",
                     EMPTY + "\nTOOL", EMPTY + "\nesc to interrupt    Example", EMPTY + "\nesc to cancel"):
            with self.subTest(text=text):
                self.assertNotEqual(read(text)["state"], "idle")
        self.assertNotEqual(read(x=3)["state"], "idle")
        for signal in ("Working (esc to interrupt)", "⠹ Working", "esc to cancel", "Run this command?"):
            self.assertNotEqual(read(signal + "\n" + EMPTY, y=2)["state"], "idle", signal)
        member.pop("state")
        self.assertEqual(read()["state"], "unreadable")

    def test_custom_guard_rechecks_both_pane_and_frame(self):
        cfg = loop.placed(self.configure(pane="%19", state=["example"], send=["send"]), seen=({}, {}))
        member = cfg["members"]["ben"]
        pin = ["1", "2"]
        with eng.data() as db:
            loop.value(db, SERVER_PIN, pin)
        pos = ("here", 1, 2, 0, 0, "agy", "0")
        with mock.patch("loop.placed", return_value=cfg), mock.patch("window.server", return_value=pin), \
             mock.patch("agents.agy_snapshot._process", return_value=None), \
             mock.patch.object(agy.terminal_read, "agy_pane", return_value=pos) as position, \
             mock.patch.object(agy.terminal_read, "capture", return_value=EMPTY) as capture, \
             mock.patch("loop.asked", side_effect=lambda cmd: {"state": "idle"}):
            self.assertTrue(loop.agy_ready("ben", cfg, member))
            for late in (None, "unknown", EMPTY.replace("> ", "> draft"), EMPTY + "\nRun this command?"):
                capture.side_effect = [EMPTY, late]
                self.assertFalse(loop.agy_ready("ben", cfg, member), late)
            capture.side_effect = None
            process = ((10, 20), "here")
            with mock.patch("agents.agy_snapshot._process", side_effect=[process, None]), \
                 mock.patch("agents.agy_snapshot._saved", return_value={"state": "idle"}):
                self.assertNotEqual(loop.look(member, None)["state"], "idle")
            position.side_effect = [pos, ("changed", *pos[1:])]
            self.assertNotEqual(loop.look(member, None)["state"], "idle")

    def test_custom_sender_rechecks_the_captured_prompt(self):
        def capture(text):
            return Capture((), 1, 2, len(RULE), text)
        with self.assertRaises(ValueError):
            capture(EMPTY).idle()
        with self.assertRaises(ValueError):
            capture(EMPTY).idle(confirm_custom=lambda: False)
        self.assertEqual(capture(EMPTY).idle(confirm_custom=lambda: True)["state"], "idle")
        for text in (EMPTY.replace("> ", "> draft"), EMPTY + "\nTOOL", EMPTY + "\nRun this command?",
                     EMPTY + "\nPress Enter to confirm or Esc to cancel", "unknown"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                capture(text).idle(confirm_custom=lambda: True)

    def test_custom_sender_requires_current_paired_idle_without_a_state_command(self):
        from types import SimpleNamespace
        import type_line
        cfg = self.configure(pane="%19", send=["send"])
        member = cfg["members"]["ben"]
        args = SimpleNamespace(lead=False, who="ben", prompt=">")
        frame = Capture((), 1, 2, len(RULE), EMPTY)
        with mock.patch("type_line.server_pin", return_value=["1", "2"]), \
             mock.patch("window.server", return_value=["1", "2"]), mock.patch("loop.agy_ready", return_value=True), \
             mock.patch.object(Capture, "read", return_value=frame), mock.patch("type_line.settle"), \
             mock.patch("type_line.driver") as driver, mock.patch("loop.agy_state") as probe:
            def deliver():
                type_line.deliver_agy(args, cfg, member, "%19", loop.line(loop.NEXT, "ben"))
            idle = {"state": "idle", "_empty_composer": True}
            for late in ({"state": "idle"}, {**idle, "state": "busy"}, {**idle, "state": "unreadable"}):
                probe.side_effect = [idle, late]
                with self.assertRaises(ValueError):
                    deliver()
            driver.return_value.send.assert_not_called()
            probe.side_effect = [idle, idle]
            deliver()
            self.assertEqual([c.args[1] for c in driver.return_value.send.call_args_list], [loop.line(loop.NEXT, "ben"), None])

    def test_failed_state_cannot_supply_idle(self):
        command = [sys.executable, "-c", "print('idle ? ?'); raise SystemExit(1)"]
        self.assertEqual(loop.asked(command)["state"], "unreadable")

    def test_unsafe_actions_and_context_are_blocked(self):
        cfg = self.configure()
        m = cfg["members"]["ben"]
        self.assertTrue(loop.external(m))
        self.assertFalse(loop.can_type_ctx(m))
        self.assertFalse(loop.uses_send(m, loop.NEXT))
        m.update(send=["send"], answer_send=["answer"])
        self.assertTrue(loop.uses_send(m, loop.NEXT))
        for action in (loop.CLEAR, loop.SAVE, loop.COMPACT, loop.RESTART):
            self.assertFalse(loop.uses_send(m, action))
        with eng.data() as db:
            loop.value(db, "states", {"ben": {"used": 999999}})
            m["context"] = 1
            self.assertIsNone(eng.over_limit(db, cfg, "ben"))

    def test_ready_requires_pinned_server_identity_and_idle(self):
        cfg = self.configure(pane="%19", send=["example"])
        with eng.data() as db:
            loop.value(db, "tmux", ["1", "2"])
        placed = loop.placed(cfg, seen=({}, {}))
        with mock.patch("loop.placed", return_value=placed), mock.patch("window.server", return_value=["1", "2"]), \
             mock.patch("loop.agy_state", return_value={"state": "idle"}):
            self.assertTrue(loop.agy_ready("ben", placed, placed["members"]["ben"]))
            with mock.patch("window.server", return_value=["3", "4"]):
                self.assertFalse(loop.agy_ready("ben", placed, placed["members"]["ben"]))
            with mock.patch("loop.agy_state", return_value={"state": "waiting"}):
                self.assertFalse(loop.agy_ready("ben", placed, placed["members"]["ben"]))
            with mock.patch("loop.placed", return_value={**placed, "members": {}}):
                self.assertFalse(loop.agy_ready("ben", placed, placed["members"]["ben"]))


class AgyTmux(__import__("test_window").Windows):
    def create_agy(self, draft="", env=False, menu=False, model="Example Model · medium", footer=None):
        import os
        import shutil
        import subprocess
        from pathlib import Path
        binary = Path(self.dir, "agy")
        compiler = shutil.which("cc")
        if not compiler:
            self.skipTest("C compiler unavailable for private foreground fixture")
        out = Path(self.dir, "received")
        program = Path(self.dir, "fixture.c")
        footer = footer or "? for shortcuts    " + model
        frame = "\r\n".join((RULE, "> " + draft, RULE, *footer.splitlines()))
        if menu:
            frame += "\r\n1. Yes\r\n2. No\r\nPress Enter to confirm or Esc to cancel"
        program.write_text('#include <stdio.h>\nint main(int n,char **v){char line[8192];'
                           'printf("%s\\033[2;3H",' + json.dumps(frame, ensure_ascii=False) + ');fflush(stdout);'
                           'if(fgets(line,sizeof(line),stdin)){FILE *f=fopen(v[1],"w");'
                           'if(f){fputs(line,f);fclose(f);}}return 0;}\n')
        subprocess.run([compiler, str(program), "-o", str(binary)], check=True, capture_output=True, timeout=20)
        args = ["new-window", "-d", "-P", "-F", "#{pane_id}"]
        if env:
            args += ["-e", "ENG_MEMBER=ben"]
        pane = self.tmux(*args, str(binary), str(out))
        self.tmux("resize-window", "-t", pane, "-x", "300", "-y", "30")
        self.until(lambda: footer.splitlines()[-1] in self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_current_command}"), "agy")
        return pane, out

    def configure_agy(self, pane, numbered=True):
        import sys
        send = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        def set_member(cfg):
            member = cfg["members"]["ben"]
            member.update(agent="agy", send=send, answer_send=send)
            if numbered:
                member["pane"] = pane
        self.settings(set_member)

    def test_custom_footer_dispatches_fixed_task_to_guarded_sender(self):
        pane, output = self.create_agy(env=True, footer=CUSTOM)
        sender = [sys.executable, str(Path(ROOT, "eng", "type_line.py")), "--dir", self.team,
                  "--from", "ben", "--prompt", ">"]
        self.settings(lambda c: c["members"]["ben"].update(
            agent="agy", pane=pane, state=[sys.executable, "-c", "print('idle 7 99')"], send=sender, answer_send=sender))
        self.add(only=["ben"])
        self.live()
        self.round()
        seen = eng.status()["states"]["ben"]
        self.assertEqual(seen["state"], "idle", seen)
        self.assertTrue(output.exists(), Path(self.team, "loop.log").read_text())
        self.assertEqual(output.read_text().splitlines(), [loop.line(loop.NEXT, "ben")])

    def test_numbered_agy_status_and_guarded_type_line(self):
        import os
        import subprocess
        import sys
        from pathlib import Path
        pane, output = self.create_agy()
        self.configure_agy(pane)
        self.round()
        seen = eng.status()["states"]["ben"]
        self.assertEqual((seen["agent"], seen["state"], seen["model"], seen["effort"]),
                         ("agy", "idle", "Example Model", "medium"))
        command = [sys.executable, os.path.join(ROOT, "eng", "type_line.py"), "--dir", self.team,
                   "--from", "ben", "--prompt", ">"]
        result = subprocess.run(command, input=str(loop.line(loop.NEXT, "ben")) + "\n", capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.until(output.exists)
        self.assertEqual(output.read_text().strip(), str(loop.line(loop.NEXT, "ben")))

    def test_native_model_mismatch_warns_once_on_a_private_server(self):
        from store import notices
        pane, output = self.create_agy(model="Gemini Neon · low")
        self.configure_agy(pane)
        self.settings(lambda c: c["meta"].update(model_defaults={"agy": "gemini-4-neon-high"}))
        settings = eng.team()
        loop.one_round()
        loop.one_round()
        with eng.data() as db:
            warnings = [n for n in notices.unread(db, True) if n["key"].startswith("agy model ")]
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual((warning["member"], warning["helper"], warning["types"]), ("ben", "lead", None))
        self.assertIn("Gemini Neon · low", warning["text"])
        self.assertIn("gemini-4-neon-high", warning["text"])
        self.assertEqual(eng.team(), settings)
        self.assertFalse(output.exists())

    def test_draft_and_copy_mode_refuse_delivery(self):
        import os
        import subprocess
        import sys
        pane, output = self.create_agy(draft="draft")
        self.configure_agy(pane)
        command = [sys.executable, os.path.join(ROOT, "eng", "type_line.py"), "--dir", self.team,
                   "--from", "ben", "--prompt", ">"]
        line = str(loop.line(loop.NEXT, "ben")) + "\n"
        p = subprocess.run(command, input=line, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(output.exists())
        self.tmux("kill-pane", "-t", pane)
        pane, output = self.create_agy()
        self.configure_agy(pane)
        self.tmux("copy-mode", "-t", pane)
        p = subprocess.run(command, input=line, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(output.exists())

    def test_claimed_member_delivers_only_with_hook_and_idle(self):
        import sys
        from pathlib import Path
        pane, output = self.create_agy(env=True)
        sent = Path(self.dir, "sent")
        self.configure_agy(pane, numbered=False)
        def hook(route):
            return [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + ' ' + sys.stdin.read())", str(sent), route]
        self.settings(lambda c: c["members"]["ben"].update(send=hook("start"), answer_send=hook("answer")))
        task = self.add(only=["ben"])
        self.live()
        self.round()
        self.round(130)
        self.gets("ben", task)
        eng.report("ben", task, "QUESTION", "Continue?")
        eng.answer("lead", task, "continue")
        self.round()
        self.assertEqual(sent.read_text().splitlines(), [f"{route} {loop.line(loop.NEXT, 'ben')}" for route in ("start", "answer")])
        self.assertFalse(output.exists())

    def test_shuffle_does_not_rename_a_managed_agy_session(self):
        import sys
        from pathlib import Path
        pane, output = self.create_agy()
        self.configure_agy(pane)
        sent = Path(self.dir, "sent")
        cfg = eng.team()
        hook = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write(sys.stdin.read())", str(sent)]
        cfg["members"]["ben"].update(name="eve", manage_context=True, answer_send=hook)
        shuffle.apply("lead", json.dumps(cfg))
        self.add(only=["eve"])
        self.live()
        observe = loop.agy_state
        with mock.patch("loop.agy_state", side_effect=lambda *args: {**observe(*args), "session": "sample"}):
            self.round()
            self.round(130)

        self.assertEqual(sent.read_text().splitlines(), [loop.line(loop.NEXT, "ben")])
        self.assertFalse(output.exists())
        self.assertNotIn('"/rename eve"', Path(self.team, "loop.log").read_text())

    def test_stale_server_blocks_observation_and_delivery(self):
        import os
        import subprocess
        import sys
        pane, output = self.create_agy()
        self.configure_agy(pane)
        with eng.data() as db:
            loop.value(db, "tmux", ["0", "0"])
        self.round()
        self.assertEqual(eng.status()["states"]["ben"]["state"], "gone")
        command = [sys.executable, os.path.join(ROOT, "eng", "type_line.py"), "--dir", self.team,
                   "--from", "ben", "--prompt", ">"]
        p = subprocess.run(command, input=str(loop.line(loop.NEXT, "ben")), capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(output.exists())

    def test_confirmation_menu_refuses_delivery(self):
        import os
        import subprocess
        import sys
        pane, output = self.create_agy(menu=True)
        self.configure_agy(pane)
        command = [sys.executable, os.path.join(ROOT, "eng", "type_line.py"), "--dir", self.team,
                   "--from", "ben", "--prompt", ">"]
        p = subprocess.run(command, input=str(loop.line(loop.NEXT, "ben")), capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(output.exists())

    def test_change_to_copy_mode_before_hook_blocks_dispatch(self):
        import sys
        from pathlib import Path
        pane, output = self.create_agy()
        sent = Path(self.dir, "sent")
        self.configure_agy(pane)
        self.settings(lambda c: c["members"]["ben"].update(send=[sys.executable, "-c",
                      "import sys; open(sys.argv[1], 'w').write(sys.stdin.read())", str(sent)]))
        self.add(only=["ben"])
        self.live()
        ready, checks = loop.agy_ready, []
        def change(who, cfg, member):        # the round saw idle and is sending: only this last check is left
            self.assertEqual(eng.status()["states"]["ben"]["state"], "idle")
            self.tmux("copy-mode", "-t", pane)
            checks.append((who, ready(who, cfg, member)))
            return checks[-1][1]
        with mock.patch("loop.agy_ready", change):
            self.round()
        self.assertEqual(checks, [("ben", False)])
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}"), "1")
        self.round(130)
        self.assertFalse(sent.exists())
        self.assertFalse(output.exists())

    def test_without_hook_never_types(self):
        pane, output = self.create_agy()
        self.settings(lambda c: c["members"]["ben"].update(agent="agy", pane=pane))
        self.add(only=["ben"])
        self.live()
        with mock.patch("window.type_line", side_effect=AssertionError("unexpected direct typing")):
            self.round()
            self.round(130)
        self.assertFalse(output.exists())
