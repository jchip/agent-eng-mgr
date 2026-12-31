"""Stop and resume one owned lead in its own shell. Private team, private tmux and stand-in assistants."""
import contextlib
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from agents.claude_probe import process_started
from engine import lead_relaunch, lead_reset_state
from private_tmux import PrivateTmux
from store.state import SERVER_PIN, read, value
import lead_wake
import loop
import team_launch
import test_held_lead_start as held
import test_team_launch as fixtures
import window

# Like the session of the held start tests, but it can resume an ID.
SESSION = held.SESSION.replace("sys.argv[1:] =", "asked = sys.argv[-1] if '--resume' in sys.argv else None\nsys.argv[1:] =").replace(
    ".read())", ".read().replace('sessionId=str(uuid.uuid4())', 'sessionId=asked or str(uuid.uuid4())', 1))")


class LeadRelaunch(Case):
    tmux, until, calls = (getattr(fixtures.Startup, name) for name in ("tmux", "until", "calls"))
    leads, got, observed = held.HeldLeadStart.leads, held.HeldLeadStart.got, held.HeldLeadStart.observed

    def setUp(self):
        super().setUp()
        self.root = Path(self.dir).resolve()
        (self.root / ".zshrc").write_text("unset HISTFILE\n")
        for name, text in (("claude", SESSION), ("codex", f"#!{fixtures.PYTHON}\n" + fixtures.FAKE)):
            exe = self.root / name
            exe.write_text(text)
            exe.chmod(0o700)
        env = patch.dict(os.environ, HOME=self.dir, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)
        for key in ("TMUX", "TMUX_PANE", "ENG_MEMBER"):
            os.environ.pop(key, None)
        server = PrivateTmux(socket=self.root / "socket", start=False)
        self.addCleanup(server.close)
        (self.root / "tmux").symlink_to(Path(server.bin, "tmux"))
        cfg = eng.team()
        cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"), lead_agents={"lead": "claude"},
                           lead_models={"lead": "large"})
        cfg["members"] = {"one": dict(name="worker", group="group", levels=cfg["levels"], agent="codex", model="small")}
        self.pane = team_launch._spawn(cfg, "lead", None, team_launch.command(cfg, "lead", notice=False), notice=False)
        cfg["members"]["one"]["pane"] = team_launch.launch(cfg, "one", team_launch.records()["session"][2])
        cfg["meta"]["lead_panes"] = {"lead": self.pane}
        eng.write(cfg)
        self.tmux("resize-window", "-t", self.pane, "-x", "240")
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, SERVER_PIN, window.server(cfg))
        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, lead_wake._observe_reset)
        self.until(lambda: self.observed().get("state") == "idle")

    def cleared(self):
        """A used session, a registered handoff and a delivered clear. The driver then holds the fence."""
        self.tmux("send-keys", "-t", self.pane, "example", "Enter")
        self.until(lambda: self.observed()["state"] == "idle" and self.observed()["used"])
        old = self.observed()["session"]
        eng.do("clear", "lead", {"file": self.file, "cancel": False})
        self.assertTrue(lead_wake._cache_step(eng.team(), time.time()))
        self.until(lambda: self.observed().get("session") not in (None, old))
        self.session = self.observed()["session"]
        self.write_clear()
        self.fence()
        with eng.data() as db:
            self.held = read(db, lead_reset_state.STATE)
        self.record = team_launch.records()["panes"]["lead"]

    def write_clear(self):
        """What Claude Code itself writes for a clear."""
        rows = ({"type": "user", "message": {"content": "<command-name>/clear</command-name>\n"
                                                        "<command-message>clear</command-message>\n<command-args></command-args>"}},
                {"type": "system", "subtype": "local_command"})
        file = self.root / ".claude/projects/x" / f"{self.session}.jsonl"
        file.write_text("".join(json.dumps({**row, "sessionId": self.session, "timestamp": "2030-01-01T00:00:00.000Z"}) + "\n" for row in rows))
        file.chmod(0o600)

    def fence(self, **change):
        with eng.data() as db:
            value(db, "lead_send_active", {**dict(who="lead", kind="refresh", pid=os.getpid()), **change})

    def stage(self):
        return team_launch.records().get("relaunch", {}).get("lead", {}).get("stage")

    def alive(self, record=None):
        record = record or self.record
        return process_started(record["pid"]) == record["birth"]

    def refused(self, why, *, late=False):
        """Refused before any signal, and nothing stays open. Only the last look comes after a record was made."""
        save = contextlib.nullcontext() if late else patch("team_launch.save", side_effect=AssertionError("recorded"))
        with save, patch("engine.lead_relaunch.os.kill", side_effect=AssertionError("signalled")):
            self.no(why, lead_relaunch.stop, self.io, "lead")
        self.assertTrue(self.alive())
        self.assertFalse(team_launch.records().get("relaunch"))

    def kept(self):
        """The handoff, its record and the member are as before."""
        with eng.data() as db:
            self.assertEqual(read(db, lead_reset_state.STATE), self.held)
            self.assertTrue(lead_reset_state.valid_file(self.held["lead"]))
        self.assertTrue(team_launch.owned(eng.team(), "one", eng.team()["members"]["one"]["pane"]))

    def test_the_same_shell_resumes_the_cleared_session_once(self):
        self.cleared()
        self.assertEqual(lead_relaunch.stop(self.io, "lead"), self.session)
        self.assertFalse(self.alive())
        self.no("no live|can't verify|another restart", lead_relaunch.stop, self.io, "lead")
        got = lead_relaunch.start(self.io, "lead")
        after = team_launch.records()["panes"]["lead"]
        self.assertEqual((after["pane"], after["shell"], after["window"]), tuple(self.record[k] for k in ("pane", "shell", "window")))
        self.assertEqual(got, dict(session=self.session, process=[after["pid"], after["birth"]]))
        self.assertTrue(team_launch.owned(eng.team(), "lead", self.pane))
        self.until(lambda: len(self.leads()) == 2 and self.observed().get("state") == "idle")
        self.assertEqual(self.leads()[1], ["--name", "lead", "--model", "large", "--resume", self.session])
        self.assertEqual(self.observed()["session"], self.session)
        self.assertEqual(self.got(), ["example", "/clear"])         # nothing was typed into the lead
        self.assertFalse(team_launch.records().get("relaunch"))
        self.kept()
        self.no("no stopped lead", lead_relaunch.start, self.io, "lead")
        self.assertEqual(len(self.leads()), 2)

    def test_what_refuses_a_stop(self):
        self.cleared()
        real = self.io.observe
        with eng.data() as db:
            state = value(db, lead_reset_state.STATE)["lead"]

        def database(key, new):
            with eng.data() as db:
                old = read(db, key)
                value(db, key, new)
            self.before = key, old or {}

        for name, key, new, why in (
                ("no fence", "lead_send_active", {}, "fence"),
                ("fence of another process", "lead_send_active", dict(who="lead", kind="refresh", pid=1), "fence"),
                ("an ordinary send", "lead_send_active", dict(who="lead", kind="notice", pid=os.getpid()), "fence"),
                ("guard", lead_reset_state.GUARDS, {"lead": dict(active=True, generation="x")}, "guard"),
                ("no handoff", lead_reset_state.STATE, {}, "handoff"),
                ("clear not sent", lead_reset_state.STATE, {"lead": dict(state, phase="saved")}, "handoff"),
                ("handoff changed", lead_reset_state.STATE, {"lead": dict(state, file_identity=[1])}, "handoff"),
                ("same session", lead_reset_state.STATE, {"lead": dict(state, identity=[*state["identity"][:-1], self.session])}, "verified clear"),
                ("other process", lead_reset_state.STATE, {"lead": dict(state, identity=[*state["identity"][:2], [1, [1, 1]], "x"])}, "verified clear"),
                ("dry", "mode", "dry", "live"), ("other server", SERVER_PIN, ["1", "2"], "live")):
            with self.subTest(name=name):
                database(key, new)
                self.refused(why)
                with eng.data() as db:
                    value(db, *self.before)
        for change, why in ((dict(state="busy"), "idle"), (dict(state="waiting"), "idle"), (dict(draft="text"), "idle"),
                            (dict(dialog=True), "idle"), (dict(background=True), "idle"), (dict(hook_state="busy"), "idle"),
                            (dict(user_prompt=True), "verified clear")):
            with self.subTest(change=change):
                self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, lambda *a: {**real(*a), **change})
                self.refused(why)
        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, real)
        file = self.root / ".claude/projects/x" / f"{self.session}.jsonl"
        text = file.read_text()
        file.write_text("")
        self.refused("records of the clear|verified clear")     # there is nothing to resume, so it keeps running
        file.write_text(text)
        self.tmux("send-keys", "-t", self.pane, "-l", "unsent")
        self.until(lambda: window.input_line(eng.team(), self.pane) == "unsent")
        self.refused("idle|verified clear")
        self.kept()

    def test_only_a_lead_that_aem_started(self):
        self.cleared()
        state = team_launch.records()
        for name, change in (("borrowed", lambda s: s.setdefault("borrowed", {}).update(lead=s["panes"].pop("lead"))),
                             ("not recorded", lambda s: s["panes"].pop("lead")),
                             ("reused ID", lambda s: s["panes"]["lead"].update(birth=[1, 1])),
                             ("other shell", lambda s: s["panes"]["lead"]["shell"].update(birth=[1, 1])),
                             ("other pane", lambda s: s["panes"]["lead"].update(pane="%99"))):
            with self.subTest(name=name):
                wrong = deepcopy(state)
                change(wrong)
                team_launch.save(wrong)
                self.refused("AEM did not start|can't verify")
        team_launch.save(state)
        for who in ("one", "nobody"):
            self.fence(who=who)
            with patch("engine.lead_relaunch.os.kill", side_effect=AssertionError("signalled")):
                self.no("pane of this lead", lead_relaunch.stop, self.io, who)
        self.fence()
        self.kept()

    def test_the_session_must_run_in_the_process_that_aem_started(self):
        """Codex may be a child of its launcher. Any other process, also one of the same pane, is refused."""
        self.cleared()
        real = self.io.observe
        with subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True) as launcher:
            child = int(launcher.stdout.readline())
            try:
                self.assertTrue(lead_relaunch._below(child, launcher.pid))
                self.assertFalse(lead_relaunch._below(launcher.pid, child))
                for pid in (child, self.record["shell"]["pid"]):
                    other = [pid, process_started(pid)]
                    with eng.data() as db:
                        state = value(db, lead_reset_state.STATE)
                        state["lead"]["identity"][2] = other
                        value(db, lead_reset_state.STATE, state)
                    self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team,
                                                       lambda *a: {**real(*a), "_model_identity": other})
                    self.refused("not in the process that AEM started")
            finally:
                os.kill(child, signal.SIGKILL)

    def test_the_last_look_decides(self):
        """Unsent text or a guard between the first look and the signal."""
        self.cleared()
        real, looks = self.io.observe, []

        def late(*args):
            looks.append(1)
            seen = real(*args)
            return {**seen, "draft": "late"} if len(looks) > 1 else seen

        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, late)
        self.refused("idle", late=True)
        self.assertEqual(len(looks), 2)
        self.kept()

    def between(self, change):
        """Run `change` after the plan was made and before the second look. Later looks see its result."""
        real, looks = lead_wake._observe_reset, []

        def observe(*args):
            looks.append(1)
            if len(looks) == 2:
                change()
            return real(*args)
        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, observe)
        return looks

    def test_a_second_clear_before_the_signal_never_resumes_the_first(self):
        self.cleared()

        def again():
            self.tmux("send-keys", "-t", self.pane, "/clear", "Enter")
            self.until(lambda: self.observed().get("session") not in (None, first))
            self.session = self.observed()["session"]
            self.write_clear()

        first = self.session
        self.between(again)
        self.refused("changed before the stop", late=True)
        self.assertNotEqual(self.session, first)
        self.kept()
        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, lead_wake._observe_reset)
        self.assertEqual(lead_relaunch.stop(self.io, "lead"), self.session)     # a new attempt plans the new session
        lead_relaunch.start(self.io, "lead")
        self.until(lambda: len(self.leads()) == 2)
        self.assertEqual(self.leads()[1][-1], self.session)

    def test_other_changes_before_the_signal(self):
        self.cleared()
        file = self.root / ".claude/projects/x" / f"{self.session}.jsonl"
        rows, state, cfg = file.read_text(), team_launch.records(), eng.team()

        def records(change):
            def do():
                now = team_launch.records()
                change(now)
                team_launch.save(now)
            return do

        def model():
            new = deepcopy(cfg)
            new["meta"]["lead_models"]["lead"] = "other"
            eng.write(new)

        def guard():
            eng.do("lead-guard", "lead", {"operation": "start"})

        for name, change, why, back in (
                ("resume evidence gone", lambda: file.write_text(rows.splitlines()[0] + "\n"), "records of the clear", lambda: file.write_text(rows)),
                ("owner record", records(lambda s: s["panes"]["lead"].update(prompt="other % ")), "changed before", lambda: team_launch.save(state)),
                ("another member restart", records(lambda s: s["relaunch"].update(one={})), "changed before", lambda: team_launch.save(state)),
                ("settings", model, "changed before", lambda: eng.write(cfg)),
                ("fence taken", lambda: self.fence(pid=1), "fence", self.fence),
                ("guard", guard, "guard", lambda: eng.do("lead-guard", "lead", {"operation": "end"})),
                ("handoff", lambda: Path(self.file).write_text("changed"), "handoff", None)):
            with self.subTest(name=name):
                real, saves = team_launch.save, []

                def save(new):
                    real(new)
                    saves.append(1)
                    if len(saves) == 1:     # the attempt is recorded, and the last look comes next
                        change()
                if name in ("fence taken", "guard"):    # during the look itself the database is locked
                    self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, lead_wake._observe_reset)
                    hook = patch("team_launch.save", save)
                else:
                    self.between(change)
                    hook = contextlib.nullcontext()
                with hook, patch("engine.lead_relaunch.os.kill", side_effect=AssertionError("signalled")):
                    self.no(why, lead_relaunch.stop, self.io, "lead")
                self.assertTrue(self.alive())
                self.assertIsNone(self.stage())
                if back:
                    back()

    def test_ownership_is_read_once_more_right_before_the_signal(self):
        self.cleared()
        real, seen = team_launch.verified, []

        def verified(*args):
            seen.append(1)
            return len(seen) < 3 and real(*args)
        with patch("team_launch.verified", verified):
            self.refused("AEM did not start", late=True)
        self.assertEqual(len(seen), 3)

    def test_counts_and_times_may_change(self):
        self.cleared()
        real, looks = lead_wake._observe_reset, []

        def observe(*args):
            looks.append(1)
            return {**real(*args), "used": len(looks), "context_left": 90 + len(looks), "cache_ends": len(looks), "asked": None}
        self.io = lead_relaunch.RelaunchIO(team_launch, window, eng.data, eng.team, observe)
        self.assertEqual(lead_relaunch.stop(self.io, "lead"), self.session)
        self.assertEqual((len(looks), self.stage()), (2, "stopped"))

    def test_waits_hold_no_database_lock_and_each_stage_is_saved_first(self):
        self.cleared()
        stages, ended, prompt, typed = [], lead_relaunch._ended, team_launch._prompt, team_launch._type

        def free(name, real):
            def call(*args, **kw):
                with sqlite3.connect(Path(self.team, "eng.db"), timeout=0, isolation_level=None) as db:
                    db.execute("BEGIN IMMEDIATE")       # fails at once while anybody holds the write lock
                    db.execute("ROLLBACK")
                db.close()
                stages.append((name, self.stage()))
                return real(*args, **kw)
            return call

        with patch.object(lead_relaunch, "_ended", free("wait", ended)), patch("team_launch._prompt", free("prompt", prompt)), \
             patch("team_launch._type", free("type", typed)):
            lead_relaunch.stop(self.io, "lead")
            lead_relaunch.start(self.io, "lead")
        self.assertEqual(list(dict.fromkeys(stages)), [("wait", "signalled"), ("prompt", "signalled"), ("prompt", "stopped"),
                                                       ("prompt", "typed"), ("type", "typed")])

    def test_a_crash_around_the_signal(self):
        """The record says that a signal may have been sent. Only the end of the old process allows a start."""
        self.cleared()
        real = os.kill
        for sent in (False, True):
            with self.subTest(sent=sent):
                def crash(*args):
                    if sent:
                        real(*args)
                    raise KeyboardInterrupt
                with patch("engine.lead_relaunch.os.kill", crash), self.assertRaises(KeyboardInterrupt):
                    lead_relaunch.stop(self.io, "lead")
                self.assertEqual(self.stage(), "stopping")
                self.no("another restart is open|can't verify", lead_relaunch.stop, self.io, "lead")
                if not sent:
                    self.no("old lead still runs", lead_relaunch.start, self.io, "lead")
                    lead_relaunch._mark(self.io, "lead", None)
        self.until(lambda: not self.alive())
        self.assertEqual(lead_relaunch.start(self.io, "lead")["session"], self.session)
        self.kept()

    def test_a_lost_fence_stops_the_line(self):
        self.cleared()
        lead_relaunch.stop(self.io, "lead")
        real = team_launch._run

        def run(*args, **kw):
            real(*args, **kw)
            self.fence(pid=1)
        with patch("team_launch._run", run):
            self.no("fence", lead_relaunch.start, self.io, "lead")
        self.assertEqual((self.stage(), len(self.leads())), ("stopped", 1))
        self.fence()
        lead_relaunch.start(self.io, "lead")
        self.assertTrue(team_launch.owned(eng.team(), "lead", self.pane))

    def test_a_lead_that_does_not_end_gets_one_signal(self):
        self.cleared()
        sent = []
        with patch("engine.lead_relaunch.os.kill", side_effect=lambda *a: sent.append(a)):
            self.no("could not confirm that the lead ended", lead_relaunch.stop, self.io, "lead")
            self.assertEqual((sent, self.stage()), ([(self.record["pid"], signal.SIGTERM)], "signalled"))
            self.no("another restart is open", lead_relaunch.stop, self.io, "lead")
            self.no("old lead still runs", lead_relaunch.start, self.io, "lead")
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.leads()), 1)
        self.kept()

    def test_a_failed_launch_is_not_repeated_and_the_owner_can_start_it(self):
        self.cleared()
        lead_relaunch.stop(self.io, "lead")
        program = (self.root / "claude").read_text()
        (self.root / "claude").write_text("#!/missing\n")
        self.no("did not start", lead_relaunch.start, self.io, "lead")
        (self.root / "claude").write_text(program)
        for _ in range(2):
            self.no("not typed again", lead_relaunch.start, self.io, "lead")
        self.assertEqual(len(self.leads()), 1)
        self.kept()
        # The way back by hand. The wakes stay held, so the lead starts without its notices line.
        with eng.data() as db:
            value(db, "lead_send_active", {})
        self.program = str(Path(fixtures.ROOT, "eng", "eng.py"))
        self.addCleanup(fixtures.Startup.cleanup_team, self)
        fixtures.Startup.start(self)
        after = team_launch.records()
        self.assertEqual((after["panes"]["lead"]["shell"], after.get("relaunch")), (self.record["shell"], {}))
        self.until(lambda: len(self.leads()) == 2)
        self.assertEqual(self.leads()[1], ["--name", "lead", "--model", "large"])
        self.assertIn(self.file, eng.do("lead-restore", "lead", {}))

    def test_a_crash_between_stop_and_start_and_after_the_line(self):
        self.cleared()
        lead_relaunch.stop(self.io, "lead")
        with patch("team_launch._type", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            lead_relaunch.start(self.io, "lead")
        self.assertEqual(self.stage(), "typed")
        self.no("not typed again", lead_relaunch.start, self.io, "lead")
        self.assertEqual(len(self.leads()), 1)
        self.kept()

    def test_a_crash_after_submission_accepts_only_its_own_process(self):
        self.cleared()
        lead_relaunch.stop(self.io, "lead")
        with patch("team_launch._record", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            lead_relaunch.start(self.io, "lead")
        self.until(lambda: len(self.leads()) == 2)
        state = team_launch.records()
        wrong = deepcopy(state)
        wrong["relaunch"]["lead"]["token"] = "0" * 32
        team_launch.save(wrong)
        self.no("not typed again", lead_relaunch.start, self.io, "lead")
        team_launch.save(state)
        got = lead_relaunch.start(self.io, "lead")
        self.assertEqual(got["process"], [team_launch.records()["panes"]["lead"][k] for k in ("pid", "birth")])
        self.assertTrue(team_launch.owned(eng.team(), "lead", self.pane))
        self.assertEqual(len(self.leads()), 2)
        self.kept()

    def test_text_in_the_shell_blocks_the_start_and_is_kept(self):
        self.cleared()
        lead_relaunch.stop(self.io, "lead")
        self.tmux("send-keys", "-t", self.pane, "-l", "echo mine")
        with patch.dict(os.environ, ENG_PROMPT_TIMEOUT="1"):
            self.no("shell prompt", lead_relaunch.start, self.io, "lead")
        self.assertIn("echo mine", self.tmux("capture-pane", "-pt", self.pane))
        self.assertEqual(self.stage(), "stopped")
        self.tmux("send-keys", "-t", self.pane, "C-u", "Enter")      # zsh leaves blanks where the text was
        lead_relaunch.start(self.io, "lead")        # nothing was typed before, so it may try again
        self.assertTrue(team_launch.owned(eng.team(), "lead", self.pane))


if __name__ == "__main__":
    unittest.main()
