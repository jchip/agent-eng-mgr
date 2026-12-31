"""Lead checkpoint CLI and loop against disposable team databases."""
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from test_eng import Case, eng
from domain.values import ActionKind as Action, FixedLine
from engine import lead_cache, lead_reset, lead_reset_state
import lead_wake
from store.state import read, value


class LeadReset(Case):
    def setUp(self):
        super().setUp()
        self.pin = ["100", "200"]
        self.t = time.time()
        self.seen = {}
        self.sent = []
        self.configure("claude")
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", self.pin)
        for target, fake in (("window.server", lambda cfg: self.pin),
                             ("window.seats", lambda cfg: None),
                             ("lead_wake._observe", lambda *args: dict(self.seen)),
                             ("lead_wake._send_reset", self.send)):
            patcher = patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def configure(self, agent, limit=500):
        cfg = eng.team()
        cfg["meta"].update(lead_panes={"lead": "%80"}, lead_agents={"lead": agent})
        cfg["limits"]["lead_clear_tokens"] = {"lead": limit} if limit else {}
        eng.write(cfg)
        self.seen = dict(agent=agent, pane="%80", pin=[self.pin, "%80", "123", "456", agent],
                         session="first", state="idle", nonempty=True, _model_identity=[123, ["birth", "time"]])
        self.seen.update({"used" if agent == "claude" else "context_used_tokens": 500})

    def send(self, cfg, who, seen, line, ready, authorized):
        self.assertIs(type(line), FixedLine)
        self.assertTrue(ready() and authorized())
        self.sent.append(line)
        return "sent"

    def cli(self, cmd, flag=None, who="lead"):
        with patch("time.time", return_value=self.t):
            return eng.do(cmd, who, {"operation" if cmd == "lead-guard" else "file": flag})

    def item(self):
        with eng.data() as db:
            return (read(db, lead_reset.STATE) or {}).get("lead", {})

    def step(self):
        self.t += 5
        with patch("time.time", return_value=self.t):
            return lead_wake._cache_step(eng.team(), self.t)

    def request(self):
        self.assertTrue(self.step())
        self.assertEqual(self.sent[-1], lead_wake._reset().line(Action.LEAD_SAVE, "lead"))
        self.assertEqual(self.item()["phase"], "requested")
        self.seen.update(state="busy", lead_checkpoint_prompt=self.sent[-1])
        if self.seen["agent"] == "claude":
            self.seen["asked"] = self.t + 1
        self.t += 2
        path = Path(self.item()["file"])
        self.assertIn(str(path), self.cli("lead-save"))
        return path

    def save(self):
        path = self.request()
        path.write_text("Example handoff\n")
        os.utime(path, (self.t - 0.5, self.t - 0.5))
        self.assertIn("registered", self.cli("lead-save", str(path)))
        return path

    def test_save_clear_restore_once_for_each_adapter(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), eng.data() as db:
                value(db, lead_reset.STATE, {})
            self.configure(agent)
            path = self.save()
            self.assertFalse(self.step())  # save turn still running
            self.seen["state"] = "idle"
            self.assertTrue(self.step())
            self.assertEqual(self.sent[-1], "/clear")
            self.assertFalse(self.step())  # unchanged session, including after the loop restarts
            self.seen.update(session="second", nonempty=False, user_prompt=False, used=0)
            self.assertTrue(self.step())
            self.assertEqual(self.sent[-1], lead_wake._reset().line(Action.LEAD_RESTORE, "lead"))
            self.assertIn(str(path), self.cli("lead-restore"))
            self.assertFalse(self.step())
        self.assertEqual(len(self.sent), 6)

    def test_codex_save_prompt_has_to_be_the_most_recent_styled_prompt(self):
        from agents import adapters, codex
        self.configure("codex")
        cfg = eng.team()
        prompt = lead_wake._reset().line(Action.LEAD_SAVE, "lead")
        history = ["› " + prompt.labelled("example"), "• Example reply"]
        for suffix in ([], ["› newer prompt"]):
            for styled in (False, True):
                rows = history + suffix
                plain = "\n".join(rows)
                rendered = "\n".join("\x1b[1;2m" + row + "\x1b[0m" if styled else row for row in rows)
                with patch.object(adapters.terminal_read, "capture", return_value=rendered):
                    seen = adapters._pane_activity(None, cfg, "%80", plain, rows, None,
                                                   codex._history_message, {"1", "2"})
                self.assertEqual(seen.get("lead_checkpoint_prompt"), prompt if styled and not suffix else None)

    def test_native_codex_restore_holds_notices_until_the_verified_handoff_is_read(self):
        from agents import codex
        from domain.notice import notice
        from store import loop_notices
        from test_codex_reset import thread
        from test_codex_startup_art import ready_frame
        import loop

        for view in ("cleared", "fresh", "resumed"):
            with self.subTest(view=view):
                self.configure("codex")
                self.seen["session"] = thread(self.t - 60)
                with eng.data() as db:
                    value(db, lead_reset.STATE, {})
                    loop_notices.insert(db, self.t, notice("NOW", view, None, None, "example notice", "lead"))
                path = self.save()
                self.seen["state"] = "idle"
                self.assertTrue(self.step())
                record, saved = self.item(), path.read_bytes()
                frame = ready_frame(thread(self.t + 1), tips=view == "fresh", art=view != "resumed")
                frame = frame._replace(process=record["identity"][2] if view == "cleared" else [31, [2, 3]])
                if view == "cleared":
                    frame = frame._replace(layout=frame.layout._replace(resume_thread=record["identity"][-1]))
                sent = list(self.sent)
                pane = {k: self.seen[k] for k in ("agent", "pane", "pin")}
                for fault in ("old context", "dialog", "wrong thread", "draft"):
                    with self.subTest(fault=fault):
                        rows = list(frame.rows)
                        changes = {"old context": (31, "earlier reply"), "draft": (frame.y, "› example draft"),
                                   "dialog": (42, "Press Enter to confirm or Esc to cancel"),
                                   "wrong thread": (41, rows[41].replace(frame.footer().thread_id, thread(record["clear_at"] - 20)))}
                        row, text = changes[fault]
                        rows[row] = text
                        wrong = frame._replace(rows=tuple(rows))
                        self.seen = {**pane, "state": "idle", "nonempty": True, **codex._identity(wrong, "idle", 0)}
                        self.assertFalse(self.step())
                        self.assertEqual(self.item(), record)
                        self.assertEqual(path.read_bytes(), saved)
                        self.assertEqual(self.sent, sent)
                self.seen = dict(pane, nonempty=True, **codex._identity(frame, "idle", 0))
                self.assertEqual(bool(self.step()), view == "cleared")
                self.assertEqual(self.item()["phase"], "restoring" if view == "cleared" else "clearing")
                self.no("after aem lead-restore", loop.wait, "lead", hours=0)
                self.assertIn(f"Read your lead handoff at {path}", self.cli("lead-restore"))
                self.assertEqual(self.item()["phase"], "restored")
                self.assertIn(view, [n["key"] for n in loop.wait("lead", hours=0)])

    def test_restore_turn_alone_cannot_trigger_another_checkpoint(self):
        self.configure("codex")
        self.save()
        self.seen["state"] = "idle"
        self.assertTrue(self.step())
        self.seen.update(session="second", nonempty=False)
        self.assertTrue(self.step())
        self.cli("lead-restore")
        self.seen.update(nonempty=True, lead_checkpoint_prompt=self.sent[-1])
        self.assertFalse(self.step())
        self.seen["lead_checkpoint_prompt"] = lead_wake._reset().line(Action.WAKE_LEAD, "lead")
        self.assertTrue(self.step())
        self.assertEqual(self.sent[-1], lead_wake._reset().line(Action.LEAD_SAVE, "lead"))

    def test_disabled_and_codex_without_exact_tokens(self):
        self.configure("claude", limit=0)
        self.assertFalse(self.step())
        self.configure("codex")
        self.seen.pop("context_used_tokens")
        self.seen.update(used=999, context_left=1)
        self.assertFalse(self.step())
        self.assertEqual(self.sent, [])

    def test_config_validates_limit(self):
        for who, tokens in (("other", 10), ("lead", True), ("lead", 0), ("lead", "500")):
            cfg = eng.team()
            cfg["limits"]["lead_clear_tokens"] = {who: tokens}
            self.no("lead_clear_tokens", eng.config, "lead", json.dumps(cfg))

    def test_failed_save_never_clears_or_repeats(self):
        for agent in ("claude", "codex"):
            self.configure(agent)
            with eng.data() as db:
                value(db, lead_reset.STATE, {})
            with self.subTest(agent=agent):
                path = self.request()
                self.no("fresh, nonempty", self.cli, "lead-save", str(path))
                path.write_text("Old notes")
                before_request = self.item()["at"] - 1
                os.utime(path, (before_request, before_request))
                self.no("fresh, nonempty", self.cli, "lead-save", str(path))
                self.seen["state"] = "idle"
                self.assertFalse(self.step())
                self.assertEqual(self.item()["phase"], "requested")
        self.assertEqual(len(self.sent), 2)

    def test_save_evidence_and_file_are_required_at_clear(self):
        for changed in ("session", "process", "draft", "state", "lead_checkpoint_prompt", "asked", "file", "age", "tokens"):
            with self.subTest(changed=changed):
                self.configure("claude")
                with eng.data() as db:
                    value(db, lead_reset.STATE, {})
                path = self.save()
                self.seen["state"] = "idle"
                if changed == "file":
                    path.write_text("replacement")
                elif changed == "age":
                    self.t += lead_reset_state.SAVE_AGE
                elif changed == "tokens":
                    self.seen["used"] = 1
                else:
                    self.seen[{"process": "_model_identity"}.get(changed, changed)] = {
                        "process": [], "session": "other", "draft": "text", "state": "waiting",
                        "lead_checkpoint_prompt": None, "asked": self.t}[changed]
                self.t += 1
                # A changed, warm session may start its own save, but it cannot use the old handoff.
                self.step()
                self.assertNotIn("/clear", self.sent)

    def test_guard_persists_and_only_leads_control_it(self):
        self.no("only", self.cli, "lead-guard", "start", "ada")
        self.assertIn("started", self.cli("lead-guard", "start"))
        for _ in range(2):
            self.assertFalse(self.step())
        self.assertIn("ended", self.cli("lead-guard", "end"))
        self.assertTrue(self.step())
        self.assertEqual(len(self.sent), 1)

    def test_guard_start_and_end_between_reservation_and_clear(self):
        self.save()
        self.seen["state"] = "idle"
        reset = lead_wake._reset()
        transaction = reset.data
        from contextlib import contextmanager
        calls = 0

        @contextmanager
        def race():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.cli("lead-guard", "start")
                self.cli("lead-guard", "end")
            with transaction() as db:
                yield db

        from dataclasses import replace
        self.assertFalse(replace(reset, data=race).step("lead", self.seen, lambda: self.t))
        self.assertFalse(self.step())
        self.assertNotIn("/clear", self.sent)

    def test_crash_after_clear_submission_never_retries_clear(self):
        path = self.save()
        self.seen["state"] = "idle"
        reset = lead_wake._reset()
        from dataclasses import replace

        def crash(*args):
            self.sent.append(args[3])
            raise RuntimeError("sender ended")

        with self.assertRaisesRegex(RuntimeError, "sender ended"):
            replace(reset, send=crash).step("lead", self.seen, lambda: self.t)
        self.assertEqual(self.item()["phase"], "clearing")
        lead_cache.recover(eng.data, lambda pid: False)
        self.assertFalse(self.step())
        self.seen.update(session="second", nonempty=False, user_prompt=False, used=0)
        self.assertTrue(self.step())
        self.assertEqual(self.sent.count("/clear"), 1)
        self.assertIn(str(path), self.cli("lead-restore"))

    def test_abandoned_reset_claim_releases_the_fence_without_retrying(self):
        from dataclasses import replace
        path = self.save()
        self.seen["state"] = "idle"
        reset = lead_wake._reset()

        def interrupt(*args):
            raise RuntimeError("round interrupted")

        with self.assertRaisesRegex(RuntimeError, "round interrupted"):
            replace(reset, send=interrupt).step("lead", self.seen, lambda: self.t)
        self.t += lead_reset.CLAIM_AGE
        self.assertFalse(self.step())
        with eng.data() as db:
            self.assertFalse(read(db, "lead_send_active"))
        self.assertNotIn("/clear", self.sent)
        self.assertIn(str(path), self.cli("lead-restore"))

    def test_manual_compaction_has_priority_and_pending_checkpoint_blocks_upkeep(self):
        with patch("time.time", return_value=self.t):
            lead_wake.request_compact("lead")
        with patch.object(lead_wake, "_send_cache_line", return_value="sent") as compact:
            self.assertTrue(self.step())
            compact.assert_called_once()
        self.assertEqual(self.sent, [])
        self.request()
        with patch("time.time", return_value=self.t):
            self.no("checkpoint is in progress", lead_wake.request_compact, "lead")
