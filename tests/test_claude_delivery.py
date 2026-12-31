"""Real dispatch to made-up sessions in private tmux panes, with a fake message socket."""
from dataclasses import replace
import json
import os
import sys
import time
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import eng
from test_window import Windows
import agents
from agents import adapters, claude_input, session_delivery
from domain.errors import ValidationError
from domain.notice import notice
from engine import idle_rotation, lead_reset_state
from store import loop_notices
from store.state import read
import lead_wake
import loop
import window

SECRET = "/private/socket-value"
NEAR_EXPIRY = 51 * 60  # The fake session records a one-hour cache.


class Sessions(Windows):
    def member(self, **env):
        """Replace the member by a session with this environment. Nothing here opens the socket path."""
        words = [w for name, text in env.items() for w in ("-e", f"{name}={text}")]
        self.settings(lambda c: c["members"]["ada"].update(pane=self.window("ada", *words)))

    def seen(self, who="ada"):
        return loop.look(eng.team()["members"][who], window.seats(eng.team()))

    def told(self):
        with eng.data() as db:
            return [n["text"] for n in db.execute("SELECT text FROM notice WHERE types IS NULL")]


class ClaudeDelivery(Sessions):
    def setUp(self):
        super().setUp()
        self.member(SOCKET="/invented.sock")
        self.sent, self.claims, self.before, self.result = [], [], lambda: None, ""
        stub = SimpleNamespace(send=self.send)
        for p in (patch.object(agents, "claude_socket", stub, create=True),
                  patch.dict(sys.modules, {"agents.claude_socket": stub})):
            p.start()
            self.addCleanup(p.stop)

    def send(self, session, line, before_send, project):
        """The contract of the socket module. None is only for no endpoint, before anything is sent."""
        if self.result is None:
            return None
        self.before()
        before_send()
        self.assertEqual(project, eng.team()["meta"]["project"])
        with eng.data() as db:              # the claim is committed before the first byte
            self.claims.append((read(db, "lead_send_active"),
                                eng.col(db, "SELECT key FROM notice WHERE typed IS NOT NULL")))
        self.sent.append((session["sessionId"], line))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def due(self):
        """One idle member with a task it may start."""
        task = self.add(only=["ada"])
        self.live()
        return task

    def screen(self, who="ada"):
        return self.tmux("capture-pane", "-p", "-t", self.pane(who))

    def lead(self):
        pane = self.window("lead", "-e", "SESSION_NAME=lead", "-e", "SOCKET=/invented.sock")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": pane}))
        self.live()
        with eng.data() as db:
            loop_notices.insert(db, time.time(), notice("NOW", "for the lead", None, None, "look", "lead"))
        return pane

    def state(self, key):
        with eng.data() as db:
            return read(db, key) or {}

    def text(self):
        with eng.data() as db:
            found = "\n".join(db.iterdump())
        with open(os.path.join(self.team, "loop.log")) as f:
            return found + f.read()

    def test_member_line_goes_through_the_socket_once(self):
        self.due()
        self.round(130)
        self.assertEqual([line for _, line in self.sent], [self.line("next")])
        self.assertTrue(self.claims[0][1])
        self.round(130)
        self.assertEqual((len(self.sent), self.got()), (1, []))

    def test_no_endpoint_uses_the_guarded_pane(self):
        self.result = None
        self.due()
        self.round(130)
        self.assertEqual((self.sent, self.got()), ([], [self.line("next")]))

    def test_uncertain_member_delivery_is_never_repeated_or_typed(self):
        for result in (f"no reply from {SECRET}", OSError(SECRET), None):
            with self.subTest(result=result):
                self.sent.clear()
                self.result = result
                if result is None:          # an answer the contract forbids after the claim
                    self.result = ""
                    real = agents.claude_socket.send
                    agents.claude_socket.send = lambda *a: (real(*a), None)[1]
                self.due()
                told = self.round(130) + self.round(130) + self.round(400)
                self.assertEqual((len(self.sent), self.got()), (1, []))
                self.assertEqual(sum(session_delivery.UNCERTAIN in text for text in told), 1, told)
                self.assertNotIn(SECRET, self.text())
                self.member(SOCKET="/invented.sock")
                with eng.data() as db:
                    db.execute("DELETE FROM notice")
                    db.execute("UPDATE task SET state = 'DROPPED'")

    def test_refusal_before_the_claim_is_retried_without_typing(self):
        self.due()
        real = agents.claude_socket.send
        agents.claude_socket.send = lambda *a: f"refused by {SECRET}"
        self.round(130)
        self.assertEqual((self.sent, self.got()), ([], []))
        self.round(400)
        self.assertNotIn(SECRET, self.text())
        agents.claude_socket.send = real
        self.round(10)
        self.assertEqual((len(self.sent), self.got()), (1, []))

    def test_changes_right_before_sending_block_it(self):
        def other_team():
            self.settings(lambda c: c["meta"].update(project="other"))

        def draft():
            self.tmux("send-keys", "-t", self.pane(), "-l", "half")
            self.until(lambda: "half" in self.screen())

        def rewrite(**new):
            def change():
                for name in os.listdir(folder):
                    path = os.path.join(folder, name)
                    with open(path) as f:
                        saved = json.load(f)
                    with open(path, "w") as f:
                        json.dump({**saved, **new}, f)
            return change
        folder = os.path.join(self.dir, ".claude", "sessions")
        cfg, seen = eng.team(), self.seen()
        claimed = []

        def deliver():
            return lead_wake.deliver_line(cfg, self.pane(), self.line("next"), lambda: claimed.append(1), seen=seen)
        self.assertEqual(lead_wake.deliver_line(cfg, self.pane(), self.line("next"), seen={**seen, "session": "old"}), session_delivery.CHANGED)
        for name, change in (("socket", rewrite(messagingSocketPath="other")), ("busy", rewrite(status="busy")),
                             ("session", rewrite(sessionId="other")), ("prompted", rewrite(statusUpdatedAt=1)),
                             ("server", lambda: patches.append(patch("window.server", return_value=["1", "2"]))),
                             ("process", lambda: patches.append(patch("lead_wake.process_started", return_value=["new"]))),
                             ("team", other_team), ("draft", draft)):
            with self.subTest(name):
                patches, saved = [], {}
                for file in os.listdir(folder):
                    with open(os.path.join(folder, file)) as f:
                        saved[file] = f.read()

                def before():
                    change()
                    for p in patches:
                        p.start()
                self.before = before
                self.assertEqual(deliver(), session_delivery.CHANGED)
                for p in patches:
                    p.stop()
                for file, text in saved.items():
                    with open(os.path.join(folder, file), "w") as f:
                        f.write(text)
        self.assertEqual((self.sent, claimed, self.got()), ([], [], []))
        self.before = lambda: None
        self.assertEqual(deliver(), "a text stands in its input line")
        self.tmux("copy-mode", "-t", self.pane())
        self.assertEqual(deliver(), "no input line is to be seen")
        self.assertEqual((self.sent, claimed), ([], []))

    def test_slash_and_free_text_never_reach_the_socket(self):
        seen = self.seen()
        self.assertIsNone(lead_wake.deliver_line(eng.team(), self.pane(), self.line("clear"), seen=seen))
        with self.assertRaises(TypeError):
            lead_wake.deliver_line(eng.team(), self.pane(), "Run: anything", seen=seen)
        self.assertEqual((self.sent, self.got()), ([], ["/clear"]))

    def test_checkpoint_clear_uses_guarded_input_and_rechecks_its_claim(self):
        from agents.claude_probe import process_started
        from domain.values import FixedLine
        self.lead()
        cfg = eng.team()
        pane = cfg["meta"]["lead_panes"]["lead"]
        pid = int(self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}").strip())
        seen = lead_wake._observe(cfg, "lead", pane, window.seats(cfg), window.server(cfg))
        self.assertEqual(seen["_model_identity"][:2], [pid, process_started(pid)])
        line = FixedLine("clear", "lead")
        self.assertEqual(lead_wake._send_reset(cfg, "lead", seen, line, lambda: True, lambda: True), "sent")
        observe = lambda: lead_wake._observe(cfg, "lead", pane, window.seats(cfg), window.server(cfg))
        self.until(lambda: observe()["session"] != seen["session"])
        self.assertEqual(lead_wake._send_reset(cfg, "lead", seen, line, lambda: True, lambda: True), "blocked")
        self.assertEqual(lead_wake._send_reset(cfg, "lead", observe(), line, lambda: True, lambda: False), "uncertain")
        self.assertEqual(Path(self.dir, "lead.got").read_text().splitlines(), ["/clear"])
        self.assertEqual(window.input_line(cfg, pane), "/clear")

    def claude_screen(self, above=("Done.",), footer=("  auto mode on",), typed=""):
        rule = "─" * 40
        rows = [*above, "", rule, "❯ " + typed, rule, *footer]
        fields = ["1", "2", "%1", "3", "4", "5", "240", "0", "0", "sample", str(len(above) + 2), "2"]
        return claude_input.Capture(tuple(fields), tuple(rows))

    def test_background_work_in_the_status_blocks_a_reset(self):
        for work in ("1 shell", "2 shells", "12 shells", "1 shell still running", "1 background command",
                     "2 background commands running", "1 background shell", "1 background task", "3 background jobs",
                     "2 background terminals", "timer running"):
            for footer in (f"  {work}", f"  ⏵⏵ auto mode on (shift+tab to cycle) · {work} · ↓ to manage", f"  status      {work.upper()}"):
                for typed in ("", "/clear"):
                    with self.subTest(footer=footer, typed=typed):
                        self.assertTrue(self.claude_screen(footer=("  status", footer), typed=typed).reset_blocked())
        for status in ("✻ Cooked for 40s · 1 shell still running", "· Worked for 1m 2s · 2 shells still running · ↓ to manage",
                       "✻ Worked for 9s · 1 background command still running", "  1 shell still running", "✻ timer running"):
            with self.subTest(status=status):
                self.assertTrue(self.claude_screen(above=("Done.", "", status)).reset_blocked())
                self.assertTrue(self.claude_screen(above=("Done.", "", status, "")).reset_blocked())

    def test_prose_history_and_an_idle_status_do_not_block_a_reset(self):
        for row in ("The 2 shells still running belong to the sample.", "⏺ 1 shell still running", "- 2 shells running",
                    "I started 1 background task · 1 shell still running", "✻ Cooked for 40s", "❯ 1 shell still running",
                    "  1 shell", "The timer running there is a sample.", "✻ Worked for 9s · 0 shells still running"):
            with self.subTest(above=row):
                self.assertFalse(self.claude_screen(above=("Done.", "", row)).reset_blocked())
        old = ("✻ Cooked for 40s · 1 shell still running", "", "❯ next", "", "⏺ Done.", "", "✻ Cooked for 3s")
        self.assertFalse(self.claude_screen(above=old).reset_blocked())
        for footer in ("  auto mode on", "  0 shells", "  shell: sample", "  eggshells", "  ? for shortcuts", "  sample1 shell"):
            with self.subTest(footer=footer):
                self.assertFalse(self.claude_screen(footer=(footer,)).reset_blocked())
        self.assertFalse(self.claude_screen(typed="Run: sample --file '1 shell.md'").reset_blocked())

    def test_checkpoint_refuses_shells_before_typing_and_before_enter_without_hooks(self):
        """The registration says idle and no current hook reports the shell, so only the screen shows it."""
        from domain.values import FixedLine
        read, got = claude_input.Capture.read, Path(self.dir, "lead.got")
        never = lambda draft, authorized: False
        always = lambda draft, authorized: True
        drafted = lambda draft, authorized: draft
        late = lambda draft, authorized: draft and authorized       # after the last claim, just before Enter
        stale = ("idle", time.time() - 3600)
        for appears, work, hook, result, line, claims in (
                (always, "1 shell", None, "blocked", "", 0), (always, "2 shells", stale, "blocked", "", 0),
                (always, "1 shell still running", None, "blocked", "", 0), (always, "1 background command", stale, "blocked", "", 0),
                (drafted, "1 shell", None, "uncertain", "/clear", 0), (drafted, "2 shells", stale, "uncertain", "/clear", 0),
                (late, "1 shell", None, "uncertain", "/clear", 1), (never, "", None, "sent", "", 1)):
            with self.subTest(work=work, hook=hook, result=result, claims=claims):
                pane, cfg, authorized = self.lead(), eng.team(), []
                self.until(lambda: window.input_line(cfg, pane) == "")
                seen = lead_wake._observe(cfg, "lead", pane, window.seats(cfg), window.server(cfg))
                self.assertEqual(seen["state"], "idle")

                def capture(term, pane, pin):
                    found = read(term, pane, pin)
                    if found and appears("/clear" in found.rows[int(found.fields[-2])], authorized):
                        found = replace(found, rows=(*found.rows[:-1], "  auto mode on · " + work))
                    return found

                with patch.object(claude_input.Capture, "read", capture), \
                        patch("agents.claude_probe._hook_state", return_value=hook):
                    self.assertEqual(lead_wake._send_reset(cfg, "lead", seen, FixedLine("clear", "lead"), lambda: True,
                                                           lambda: authorized.append(1) or True), result)
                self.assertEqual(len(authorized), claims)
                if result == "sent":
                    self.until(got.exists)
                else:
                    self.assertFalse(got.exists())
                self.until(lambda: window.input_line(cfg, pane) == line)
                self.tmux("kill-pane", "-t", pane)
        self.assertEqual(got.read_text().splitlines(), ["/clear"])

    def test_checkpoint_recognizes_the_save_turn_and_recovers_into_the_new_session(self):
        pane = self.window("lead", "-e", "SESSION_NAME=lead")
        self.tmux("resize-window", "-t", pane, "-x", "240")

        def configure(cfg):
            cfg["meta"]["lead_panes"] = {"lead": pane}
            cfg["limits"]["lead_clear_tokens"] = {"lead": 150000}

        self.settings(configure)
        self.live()
        cfg = eng.team()

        def observed():
            return lead_wake._observe(cfg, "lead", pane, window.seats(cfg), window.server(cfg))

        self.tmux("send-keys", "-t", pane, "example", "Enter")
        self.until(lambda: observed()["state"] == "idle" and observed()["used"] == 200000)
        self.how("busy", "lead")
        self.assertTrue(lead_wake._cache_step(cfg, time.time()))
        self.until(lambda: observed().get("lead_checkpoint_prompt") and observed()["state"] == "busy")
        with eng.data() as db:
            item = lead_reset_state.item(db, "lead")
        file = Path(item["file"])
        file.write_text("Example handoff\n")
        self.assertIn("registered", eng.do("lead-save", "lead", {"file": str(file)}))
        self.how("hold-clear", "lead")
        registration = Path(self.dir, ".claude", "sessions", str(observed()["_model_identity"][0]) + ".json")
        session = json.loads(registration.read_text())
        registration.write_text(json.dumps(dict(session, status="idle")))
        self.assertTrue(lead_wake._cache_step(cfg, time.time()))
        self.until(lambda: (seen := observed()) and seen["session"] != session["sessionId"])
        self.assertIsNone(lead_wake._cache_step(cfg, time.time()))
        with eng.data() as db:
            self.assertEqual(lead_reset_state.item(db, "lead")["phase"], "clearing")
            self.assertTrue(lead_reset_state.blocks_wakes(db, "lead", time.time()))
        self.how("", "lead")
        self.until(lambda: (seen := observed()) and seen["session"] != session["sessionId"]
                   and seen["state"] == "idle" and lead_reset_state.blank(seen) and window.input_line(cfg, pane) == "")
        self.assertTrue(lead_wake._cache_step(cfg, time.time()))
        got = Path(self.dir, "lead.got")
        self.until(lambda: " lead-restore " in got.read_text())
        self.assertIsNone(lead_wake._cache_step(cfg, time.time()))
        self.assertIn(str(file), eng.do("lead-restore", "lead", {}))
        with eng.data() as db:
            self.assertEqual(lead_reset_state.item(db, "lead")["phase"], "restored")
            self.assertFalse(lead_reset_state.blocks_wakes(db, "lead", time.time()))
        self.assertEqual(sum(" lead-restore " in line for line in got.read_text().splitlines()), 1)

    def test_manual_clear_from_the_cli_with_automatic_clear_off(self):
        pane = self.window("lead", "-e", "SESSION_NAME=lead")
        self.tmux("resize-window", "-t", pane, "-x", "240")
        self.settings(lambda cfg: cfg["meta"].update(lead_panes={"lead": pane}))
        self.live()
        cfg = eng.team()

        def observed():
            return lead_wake._observe(cfg, "lead", pane, window.seats(cfg), window.server(cfg))

        self.tmux("send-keys", "-t", pane, "example", "Enter")
        self.until(lambda: observed()["state"] == "idle" and observed()["used"] == 200000)
        session = observed()["session"]
        eng.main(["clear", "--file", self.file, "--from", "lead"])
        self.assertTrue(lead_wake._cache_step(cfg, time.time()))
        self.until(lambda: observed()["session"] != session)
        self.assertTrue(lead_wake._cache_step(cfg, time.time()))
        self.until(lambda: " lead-restore " in Path(self.dir, "lead.got").read_text())
        self.assertIn(self.file, eng.do("lead-restore", "lead", {}))
        self.assertFalse(lead_wake._cache_step(cfg, time.time()))
        self.assertEqual(Path(self.dir, "lead.got").read_text().splitlines().count("/clear"), 1)

    def test_rotation_saves_by_socket_and_clears_by_typing(self):
        self.settings(lambda c: c["members"]["ada"].update(manage_context=True))
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.assertEqual(self.got(), ["work"])
        self.live()
        self.round(NEAR_EXPIRY)
        self.assertEqual([line for _, line in self.sent], [self.line("save")])
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "saving")
        self.later += 1
        os.utime(self.file, (time.time(), time.time()))
        loop.save("ada", self.file)
        self.round()
        self.assertEqual((len(self.sent), self.got()), (1, ["work", "/clear"]))

    def test_uncertain_save_is_not_repeated(self):
        self.settings(lambda c: c["members"]["ada"].update(manage_context=True))
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.got()
        self.live()
        self.result = "no reply"
        for later in (NEAR_EXPIRY, 60, 60):
            self.round(later)
        self.assertEqual((len(self.sent), self.got()), (1, ["work"]))
        with eng.data() as db:
            self.assertEqual(idle_rotation.entry(db, "ada")["phase"], "saving")
        self.assertEqual(sum(session_delivery.UNCERTAIN in text for text in self.told()), 1)

    def test_lead_notice_goes_through_the_socket(self):
        self.lead()
        self.round()
        self.assertEqual([line for _, line in self.sent], [f"Run: {eng.command('notices', 'lead')}"])
        self.assertEqual(self.claims[0][0]["who"], "lead")
        self.assertEqual((self.state("lead_wake")["tries"], self.state("lead_send_active")), (1, {}))
        self.assertEqual(self.got_lead(), [])

    def got_lead(self):
        try:
            with open(os.path.join(self.dir, "lead.got")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def test_uncertain_lead_notice_waits_until_the_lead_reads(self):
        self.lead()
        self.result = f"lost {SECRET}"
        for later in (0, 400, 700):
            self.round_only(later)
        self.assertEqual((len(self.sent), self.got_lead()), (1, []))
        self.assertEqual(self.state("lead_notice_uncertain"), {"who": "lead"})
        self.assertNotIn(SECRET, self.text())
        with eng.data() as db:
            status = lead_wake.LeadWake.status(db, time.time())
            self.assertEqual((status["blocked"], status["blocked_why"]), (True, session_delivery.UNCERTAIN))
            waiting = [dict(n) for n in db.execute("SELECT * FROM notice WHERE types IS NULL AND told IS NULL")]
        lead_wake.LeadWake.mark_read(waiting)
        with eng.data() as db:
            loop_notices.insert(db, time.time(), notice("NOW", "another", None, None, "look", "lead"))
        self.result = ""
        self.round_only(10)
        self.assertEqual(len(self.sent), 2)

    def round_only(self, later):
        """A round that leaves the lead's notices unread."""
        self.later += later
        loop.one_round()

    def test_a_working_lead_keeps_guarded_typing(self):
        with open(os.path.join(self.dir, "lead.how"), "w") as f:
            f.write("busy")
        self.lead()
        self.round_only(0)
        self.until(self.got_lead)
        self.assertEqual((self.sent, len(self.got_lead())), ([], 1))

    def test_warm_line_uses_the_socket_and_keeps_its_outcome(self):
        pane = self.lead()
        cfg = eng.team()
        pin = self.state("tmux")

        def warm(kind="alert", expiry=60):
            seen = lead_wake._observe(cfg, "lead", pane, window.seats(cfg), pin)
            return lead_wake._send_cache_line(cfg, "lead", seen, kind, time.time() + expiry)
        self.assertEqual((warm(), len(self.sent)), ("sent", 1))
        self.result = "no reply"
        self.assertEqual((warm(), len(self.sent)), ("uncertain", 2))
        self.round_only(700)            # its notice is unread, but the same line does not go out again
        self.assertEqual((len(self.sent), self.got_lead()), (2, []))
        self.assertEqual(self.state("lead_notice_uncertain"), {"who": "lead"})
        self.assertEqual(self.state("lead_wake")["blocked_why"], session_delivery.UNCERTAIN)
        self.assertEqual((warm(expiry=-1), len(self.sent)), ("uncertain", 2))
        self.result = ""
        self.assertEqual((warm("compact"), len(self.sent)), ("sent", 2))
        self.until(self.got_lead)
        self.assertEqual(self.got_lead(), ["/compact"])
        real = agents.claude_socket.send
        agents.claude_socket.send = lambda *a: "refused"
        self.until(lambda: lead_wake._observe(cfg, "lead", pane, window.seats(cfg), pin)["state"] == "idle")
        self.assertEqual(warm(), "blocked")
        agents.claude_socket.send = real

    def test_a_changed_session_is_not_typed_to(self):
        folder = os.path.join(self.dir, ".claude", "sessions")
        seen, cfg = self.seen(), eng.team()
        for name in os.listdir(folder):
            with open(os.path.join(folder, name)) as f:
                found = json.load(f)
            if found["sessionId"] == seen["session"]:
                path, saved = os.path.join(folder, name), found
        no_channel = {k: v for k, v in saved.items() if k != "messagingSocketPath"}
        legacy = {k: v for k, v in seen.items() if k != "message_channel"}
        typed, changed = [], session_delivery.CHANGED
        for name, now, before, expected in (
                ("became busy", {**saved, "status": "busy"}, seen, changed),
                ("other busy session", {**saved, "status": "busy", "sessionId": "x"}, {**seen, "state": "busy"}, changed),
                ("other session without a channel", {**no_channel, "sessionId": "x"}, legacy, changed),
                ("vanished", None, seen, changed),
                ("channel vanished", no_channel, seen, changed),
                ("busy as seen", {**saved, "status": "busy"}, {**seen, "state": "busy"}, None),
                ("shell as seen", {**saved, "status": "shell"}, {**seen, "state": "shell"}, None),
                ("never registered", None, legacy, None),
                ("no channel, became busy", {**no_channel, "status": "busy"}, legacy, None)):
            with self.subTest(name), patch("window.type_line", side_effect=lambda *a, **k: typed.append(name)):
                os.unlink(path)
                if now:
                    with open(path, "w") as f:
                        json.dump(now, f)
                typed.clear()
                self.assertEqual(lead_wake.deliver_line(cfg, self.pane(), self.line("next"), seen=before), expected)
                self.assertEqual((typed, self.sent), ([] if expected else [name], []))
                with open(path, "w") as f:
                    json.dump(saved, f)
        with patch("lead_wake.process_started", return_value=None), patch("window.type_line") as typing:
            self.assertEqual(lead_wake.deliver_line(cfg, self.pane(), self.line("next"), seen=seen), changed)
            typing.assert_not_called()

    def test_a_sender_that_breaks_the_contract_fails_safe(self):
        cfg, seen, claims = eng.team(), self.seen(), []

        class Cancelled(Exception):
            pass

        def swallow(claim):
            try:
                claim()
            except Exception:
                pass

        def crash(claim):
            raise OSError(SECRET)

        def cancel():
            raise Cancelled

        def deliver(act, claim=lambda: claims.append(1)):
            claims.clear()
            with patch.object(agents.claude_socket, "send", lambda session, line, before, project: act(before)), \
                 patch("window.type_line") as typing:
                why = lead_wake.deliver_line(cfg, self.pane(), self.line("next"), claim, seen=seen)
            typing.assert_not_called()
            return why, len(claims)
        for name, act, expected in (
                ("success without a claim", lambda claim: "", (session_delivery.UNCERTAIN, 1)),
                ("no text without a claim", lambda claim: True, (session_delivery.UNCERTAIN, 1)),
                ("no text after a claim", lambda claim: claim(), (session_delivery.UNCERTAIN, 1)),
                ("crash", crash, (session_delivery.REFUSED, 0)),
                ("two claims", lambda claim: (claim(), claim()), (session_delivery.UNCERTAIN, 1))):
            with self.subTest(name):
                self.assertEqual(deliver(act), expected)
        with patch("lead_wake.process_started", side_effect=[["same"], ["new"]]):
            self.assertEqual(deliver(swallow), (session_delivery.CHANGED, 0))
        with self.assertRaises(Cancelled):
            deliver(lambda claim: claim(), cancel)

    def test_success_without_a_claim_is_kept_for_member_and_rotation(self):
        calls = []
        agents.claude_socket.send = lambda *a: calls.append(1) or ""
        self.due()
        for later in (130, 60, 400):
            self.round(later)
        self.assertEqual((len(calls), self.got()), (1, []))
        self.member(SOCKET="/invented.sock")
        self.settings(lambda c: c["members"]["ada"].update(manage_context=True))
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.got()
        calls.clear()
        for later in (NEAR_EXPIRY - self.later, 60, 60):
            self.round(later)
        with eng.data() as db:
            self.assertEqual((len(calls), idle_rotation.entry(db, "ada")["phase"]), (1, "saving"))

    def test_an_uncertain_reminder_is_told(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.live()
        self.result = "no reply"
        told = self.round(130) + self.round(130)
        with eng.data() as db:
            keys = eng.col(db, "SELECT key FROM notice WHERE typed IS NOT NULL")
        self.assertTrue(keys and keys[0].startswith("remind "), keys)
        self.assertEqual(sum(session_delivery.UNCERTAIN in text for text in told), 1, told)

    def test_warm_line_is_not_typed_when_the_lead_vanished(self):
        pane, cfg = self.lead(), eng.team()
        seen = lead_wake._observe(cfg, "lead", pane, window.seats(cfg), self.state("tmux"))
        with patch("lead_wake.sessions", return_value=[]), patch("window.type_line", return_value=None) as typing:
            self.assertEqual(lead_wake._send_cache_line(cfg, "lead", seen, "alert", time.time() + 60), "blocked")
            typing.assert_not_called()

    def test_only_a_session_assistant_can_have_a_message_sender(self):
        self.assertIsNotNone(adapters.adapter().message)
        for name, sender in (("codex", self.send), ("claude", "send")):
            changed = {name: replace(adapters.ADAPTERS[name], message=sender)}
            with self.subTest(name), patch.dict(adapters.ADAPTERS, changed), self.assertRaises(ValidationError):
                adapters.adapter(name)


@unittest.skipUnless(find_spec("agents.claude_socket"), "the socket module is not here")
class RealSocket(Sessions):
    """The real socket module and a made-up session that listens in its own private folder."""

    def setUp(self):
        super().setUp()
        self.member(SOCKET=os.path.join(self.dir, "s", "a.sock"))
        p = patch("agents.claude_socket.RECEIPT_TIMEOUT", 0.5)
        p.start()
        self.addCleanup(p.stop)
        self.task_id = self.add(only=["ada"])
        self.live()

    def arrived(self):
        try:
            with open(os.path.join(self.dir, "ada.socket")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def check_wakes(self, count, alerts=0):
        rows = self.arrived()
        self.assertEqual(len(rows), 3 * count)
        self.assertFalse(Path(self.dir, "ada.got").exists())
        self.assertEqual(len(set(rows[1::3])), count)
        for i in range(0, len(rows), 3):
            self.assertRegex(rows[i + 1], r"^\(one\) \[[0-9a-f]{12}\] Run: ")
            self.assertEqual(agents.claude_socket.unnamed("\n".join(rows[i:i + 3])), self.line("next"))
        self.assertEqual(sum(session_delivery.UNCERTAIN in text for text in self.told()), alerts)

    def test_receipt_confirms_one_delivery(self):
        for later in (130, 60):
            self.round(later)
        self.check_wakes(1)

    def test_successive_log_waits_send_distinct_wakes(self):
        self.gets("ada", self.task_id)
        for i in range(2):
            log = Path(self.dir, f"{i}.log")
            by = time.strftime("%H:%M", time.localtime(time.time() + 600))
            eng.until("ada", self.task_id, str(log), ["ready"], by)
            log.write_text("ready\n")
            self.round(10)
            self.assertIn("WAIT ENDED:", eng.next_task("ada"))
        self.check_wakes(2)

    def after_miss(self, action=lambda: None, *, during_retry=False):
        self.how("mute")
        receive = agents.claude_socket._received

        def wait(session, attempts, timeout):
            if during_retry and len(attempts) == 2:
                action()
            result = receive(session, attempts, timeout)
            if not during_retry and len(attempts) == 1 and timeout:
                action()
            return result

        with patch.object(agents.claude_socket, "_received", wait), patch("window.type_line") as typed:
            self.round(130)
            typed.assert_not_called()

    def test_retry_succeeds_with_one_committed_claim(self):
        with patch.object(loop_notices, "commit_delivery", wraps=loop_notices.commit_delivery) as commit:
            self.after_miss(lambda: self.how(""))
            commit.assert_called_once()
        self.round(60)
        self.check_wakes(2)

    def test_two_missing_receipts_are_told_once(self):
        self.after_miss()
        for later in (60, 400):
            self.round(later)
        self.check_wakes(2, alerts=1)

    def record_first(self):
        path = Path(self.dir, ".claude/projects/x", self.seen()["session"] + ".jsonl")
        receipt = dict(type="queue-operation", operation="enqueue", content="\n".join(self.arrived()[:3]))
        path.write_text(json.dumps(receipt) + "\n")

    def test_late_receipt_prevents_retry(self):
        self.after_miss(self.record_first)
        self.check_wakes(1)

    def test_first_receipt_during_retry_still_confirms_delivery(self):
        self.after_miss(self.record_first, during_retry=True)
        self.check_wakes(2)

    def test_peer_must_match_again_on_retry(self):
        peer = agents.claude_socket._peer
        with patch.object(agents.claude_socket, "_peer", side_effect=lambda link: peer(link) if not self.arrived() else None):
            self.after_miss()
        self.check_wakes(1, alerts=1)

    def changed_before_retry(self, **changes):
        session = self.seen()["session"]
        path = next(p for p in Path(self.dir, ".claude/sessions").glob("*.json") if json.loads(p.read_text())["sessionId"] == session)
        changed = {**json.loads(path.read_text()), **changes}
        self.after_miss(lambda: path.write_text(json.dumps(changed)))
        self.assertEqual(json.loads(path.read_text()), changed)
        self.check_wakes(1, alerts=1)

    def test_new_activity_before_retry_blocks_it(self):
        self.changed_before_retry(statusUpdatedAt=1)

    def test_busy_before_retry_blocks_it(self):
        self.changed_before_retry(status="busy")

    def test_draft_before_retry_blocks_it(self):
        def draft():
            self.tmux("send-keys", "-t", self.pane(), "-l", "half")
            self.until(lambda: window.input_line(eng.team(), self.pane()) == "half")

        self.after_miss(draft)
        self.assertEqual(window.input_line(eng.team(), self.pane()), "half")
        self.check_wakes(1, alerts=1)

    def test_an_unsafe_socket_is_neither_used_nor_typed_around(self):
        os.chmod(os.path.join(self.dir, "s"), 0o755)
        for later in (130, 400):
            self.round(later)
        self.assertEqual((self.arrived(), self.got()), ([], []))
        self.assertTrue(any(session_delivery.REFUSED in text for text in self.told()))
