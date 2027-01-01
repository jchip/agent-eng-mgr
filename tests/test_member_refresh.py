"""The loop restarts one old, cleared member with its exact session. Private team, private tmux and stand-ins."""
from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from unittest.mock import patch

from test_eng import Case, eng
from agents.claude_probe import process_started
from engine import assistant_refresh as claims, idle_rotation, member_refresh, supervisor
from private_supervisor import PrivateSupervisor
from private_tmux import PrivateTmux
from store.state import SERVER_PIN, read, value
from store.timed import TimedRepo
import loop
import shuffle
import team_launch
import team_resize
import test_lead_relaunch as lead
import test_team_launch as fixtures
import window

# The lead's stand-in session, under the name that the launch gives it.
SESSION = lead.SESSION.replace('os.environ["SESSION_NAME"] = "lead"', 'os.environ["SESSION_NAME"] = sys.argv[sys.argv.index("--name") + 1]').replace(
    'sys.argv[1:] = ["lead"]', 'sys.argv[1:] = [os.environ["ENG_MEMBER"]]')


class MemberRefresh(Case):
    tmux, until, calls = (getattr(fixtures.Startup, name) for name in ("tmux", "until", "calls"))

    AGENT = {}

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
        self.real_tmux = Path(server.bin, "tmux")
        (self.root / "tmux").symlink_to(self.real_tmux)
        cfg = eng.team()
        cfg["meta"].update(repo=str(self.root), tmux=str(self.root / "socket"))
        cfg["meta"].pop("lead_panes", None)
        # AEM derives a name from the model. This model has no known role.
        member = dict(group="group", levels=cfg["levels"], model="large", manage_context=True)
        cfg["members"] = {"one": dict(member, name="unknown-1", **self.AGENT), "two": dict(member, name="unknown-2")}
        for who in cfg["members"]:
            session = team_launch.records().get("session", [None] * 3)[2] if who == "two" else None
            cfg["members"][who]["pane"] = team_launch._spawn(cfg, who, session, team_launch.command(cfg, who))
            self.tmux("resize-window", "-t", cfg["members"][who]["pane"], "-x", "200")
        eng.write(cfg)
        self.pane = cfg["members"]["one"]["pane"]
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, SERVER_PIN, window.server(cfg))
        self.age = {"one": claims.MAX_AGE}
        real = claims.age
        old = {}
        def age(process, now):
            """Only the first process of a named member is old."""
            for who, extra in self.age.items():
                old.setdefault(who, team_launch.records()["panes"][who]["pid"])
                if process[0] == old[who]:
                    return real(process, now) + extra
            return real(process, now)
        for who in ("one", "two"):
            old[who] = team_launch.records()["panes"][who]["pid"]
        started = patch.object(claims, "age", age)
        started.start()
        self.addCleanup(started.stop)
        for who in cfg["members"]:
            self.until(lambda: self.seen(who).get("state") == "idle")

    def seen(self, who="one"):
        cfg = eng.team()
        return loop.look(cfg["members"][who], window.seats(cfg)) or {}

    def cleared(self, who="one"):
        """A used session and a real clear, recorded as the loop's rotation records a verified one."""
        pane = eng.team()["members"][who]["pane"]
        self.tmux("send-keys", "-t", pane, "example", "Enter")
        self.until(lambda: self.seen(who)["state"] == "idle" and self.seen(who)["used"])
        before = self.seen(who)["session"]
        self.tmux("send-keys", "-t", pane, "/clear", "Enter")
        self.until(lambda: self.seen(who).get("session") not in (None, before))
        session = self.seen(who)["session"]
        rows = ({"type": "user", "message": {"content": "<command-name>/clear</command-name>\n"
                                                        "<command-message>clear</command-message>\n<command-args></command-args>"}},
                {"type": "system", "subtype": "local_command"})
        at = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        file = self.root / ".claude/projects/x" / f"{session}.jsonl"
        file.write_text("".join(json.dumps({**row, "sessionId": session, "timestamp": at}) + "\n" for row in rows))
        file.chmod(0o600)
        now = time.time()
        with eng.data() as db:
            idle_rotation.remember(db, who, dict(phase="cleared", at=now, epoch=now, key=f"idle-clear {who} 1 x", session=session, before=before, pane=pane))
        if who == "one":
            self.session, self.file_of_session = session, file
            self.record = team_launch.records()["panes"]["one"]
        return session

    def step(self):
        eng.loop._source.refresh_member()

    def held(self):
        with eng.data() as db:
            return claims.holder(db)

    def stage(self): return team_launch.records().get("relaunch", {}).get("one", {}).get("stage")
    def alive(self): return process_started(self.record["pid"]) == self.record["birth"]
    def runs(self, who="one"): return [argv[1:] for _, member, _, argv in self.calls() if member == who]

    def notices(self):
        with eng.data() as db:
            return eng.col(db, "SELECT text FROM notice WHERE key LIKE 'refresh %' ORDER BY id")

    def claim(self):
        self.step()
        self.assertEqual(self.held()["who"], "one")
        self.assertTrue(self.alive())

    def finish(self):
        """From a claimed or half restarted member to a free one, with the same shell and session."""
        self.until(lambda: self.step() or not self.held())
        after = team_launch.records()["panes"]["one"]
        self.assertEqual((after["pane"], after["shell"]), (self.record["pane"], self.record["shell"]))
        self.assertNotEqual(after["pid"], self.record["pid"])
        self.assertTrue(team_launch.owned(eng.team(), "one", self.pane))
        self.assertEqual(self.runs()[1:], [["--name", "unknown-1", "--model", "large", "--resume", self.session]])
        self.assertEqual((self.seen()["session"], self.notices(), self.stage()), (self.session, [], None))
        with eng.data() as db:
            self.assertFalse(read(db, "lead_send_active"))

    def put_off(self, why):
        """Refused before any signal: the claim is given back, and nothing is final."""
        with self.no_signal():
            self.step()
        self.assertTrue(self.alive())
        self.assertEqual((self.held(), self.stage(), self.notices(), len(self.runs())), (None, None, [], 1))
        self.assertRegex(Path(self.team, "loop.log").read_text().splitlines()[-1], f"put off: .*{why}")

    def failed(self, why):
        """Final for this process: one notice, no claim, nothing open, and no other start."""
        self.assertEqual((self.held(), self.stage(), len(self.notices())), (None, None, 1))
        self.assertRegex(self.notices()[0], why)
        runs = len(self.runs())
        for _ in range(2):
            self.step()
        self.assertEqual((self.held(), len(self.notices()), len(self.runs())), (None, 1, runs))

    def no_signal(self): return self.signals(AssertionError("signalled"))

    def signals(self, effect):
        """Only TERM is replaced. Signal 0 still asks whether a process runs."""
        real = os.kill
        def kill(pid, sig):
            if not sig:
                return real(pid, sig)
            if isinstance(effect, Exception):
                raise effect
            effect.append((pid, sig))
        return patch.object(member_refresh.os, "kill", kill)

    def later(self):
        """The time to settle is over."""
        return patch.object(member_refresh, "SETTLE", 0)

    # --- the way through
    def test_real_rounds_refresh_the_member_and_then_give_it_work(self):
        self.cleared()
        task = self.add("next job", only=["one"])
        loop.one_round()
        # The round hands out the task first. Its member is not cleared and unused any more, so no refresh begins.
        self.until(lambda: self.held() or self.got()[2:])
        self.assertIsNone(self.held())
        self.assertEqual(len(self.runs()), 1)
        self.edit(task, state="DROPPED")

    def test_rounds_do_one_phase_each_and_hold_what_comes_meanwhile(self):
        self.cleared()
        loop.one_round()
        self.assertEqual((self.held()["who"], self.alive(), self.runs()[1:]), ("one", True, []))
        task = self.add("next job", only=["one"])
        self.refused("one", task, "being refreshed")
        loop.one_round()
        self.assertEqual((self.held()["who"], self.alive(), len(self.runs())), ("one", False, 2))
        self.assertEqual(self.got(), ["example", "/clear"])
        self.finish()
        self.until(lambda: loop.one_round() or len(self.got()) > 2)
        self.assertIn(" next --dir ", self.got()[2])
        self.gets("one", task)
        self.assertEqual(self.runs("two"), [["--name", "unknown-2", "--model", "large"]])

    def got(self): return (self.root / "one.got").read_text().splitlines()

    def test_young_or_uncleared_members_are_left_alone(self):
        self.age = {}
        self.cleared()
        self.step()
        self.assertIsNone(self.held())
        self.age = {"one": claims.MAX_AGE}
        with eng.data() as db:
            cleared = read(db, "idle_rotation")
        self.write("idle_rotation", {})
        self.step()
        self.assertIsNone(self.held())
        self.write("idle_rotation", cleared)
        self.write("mode", "dry")
        self.step()
        self.assertEqual((self.held(), self.alive(), len(self.runs())), (None, True, 1))
        self.write("mode", "live")
        self.claim()                    # nothing else kept it back

    def test_two_old_members_go_one_after_the_other(self):
        self.age = {"one": claims.MAX_AGE, "two": claims.MAX_AGE}
        self.cleared("two")
        self.cleared()
        self.claim()
        self.finish()
        self.assertEqual(len(self.runs("two")), 1)
        self.step()
        self.assertEqual(self.held()["who"], "two")
        self.until(lambda: self.step() or not self.held())
        self.assertEqual(len(self.runs("two")), 2)

    # --- before the signal
    def test_what_puts_a_claimed_member_off(self):
        self.cleared()
        with eng.data() as db:
            rotation = read(db, "idle_rotation")["one"]

        def state(key, new):
            def do():
                with eng.data() as db:
                    old = read(db, key) or {}
                    value(db, key, new(old))
                return lambda: self.write(key, old)
            return do

        def out():
            cfg = eng.team()
            new = deepcopy(cfg)
            new["members"]["one"]["out"] = "away"
            eng.write(new)
            return lambda: eng.write(cfg)

        def task():
            no = self.add("held", only=["one"])
            with eng.data() as db:
                eng.put(db, no, member="one", state="WAITS", hold="pause")
            return lambda: self.edit(no, state="DROPPED")

        def schedule():
            with eng.data() as db:
                no = TimedRepo(db).add("schedule", "x", "one", time.time() + 900, {})
            def back():
                with eng.data() as db:
                    db.execute("DELETE FROM timed WHERE id=?", (no,))
            return back

        for name, change, why in (
                ("reservation", state("reservations", lambda old: {"7": dict(member="one", not_before=1.0, at=1.0)}), "reserved"),
                ("ready assignment", state("ready_assignments", lambda old: {"one": dict(task=1, at=1.0)}), "pending work"),
                ("timed wake", state("timed_wakes", lambda old: {"one": "x"}), "pending work"),
                ("new handoff", state("saved", lambda old: {"one": dict(at=time.time() + 5, file="x")}), "activity after"),
                ("work after the clear", state("busy_after_idle", lambda old: {"one": time.time() + 5}), "activity after"),
                ("another clear", state("idle_rotation", lambda old: {"one": dict(rotation, session="x")}), "waiting for clear"),
                ("clear under way", state("idle_rotation", lambda old: {"one": dict(rotation, phase="saving")}), "pending work"),
                ("lead delivery", state("lead_send_active", lambda old: dict(who="lead", kind="notice", pid=os.getpid())), "delivery"),
                ("held task", task, "held|open"), ("out", out, "pane"), ("schedule", schedule, "schedule")):
            with self.subTest(name=name):
                self.claim()
                back = change()
                self.put_off(why)
                back()
        self.claim()
        self.finish()

    def write(self, key, new):
        with eng.data() as db:
            value(db, key, new)

    def test_text_dialog_and_prompt_put_it_off(self):
        self.cleared()
        real = loop.look
        for change, why in ((dict(state="busy"), "idle"), (dict(state="waiting"), "idle"), (dict(draft="x"), "idle"), (dict(dialog=True), "idle"),
                            (dict(user_prompt=True), "prompt"), (dict(session="other"), "waiting for clear")):
            with self.subTest(change=change):
                self.claim()
                with patch("loop.look", lambda *a: {**(real(*a) or {}), **change}):
                    self.put_off(why)
        self.claim()
        self.tmux("send-keys", "-t", self.pane, "-l", "unsent")
        self.until(lambda: window.input_line(eng.team(), self.pane) == "unsent")
        self.put_off("empty input")

    def test_a_change_between_the_two_looks(self):
        self.cleared()

        def draft(db):
            self.tmux("send-keys", "-t", self.pane, "-l", "late")
            self.until(lambda: window.input_line(eng.team(), self.pane) == "late")

        def evidence(db):
            idle_rotation.remember(db, "one", dict(idle_rotation.entry(db, "one"), before=str(uuid.uuid4())))

        for change, why in ((evidence, "member changed before the stop"), (draft, "empty input")):
            with self.subTest(change=change.__name__):
                self.claim()
                self.at_second(claims, "probe", change, why)

    def test_a_change_right_before_the_signal(self):
        self.cleared()
        state, cfg = team_launch.records(), eng.team()

        def records(db): team_launch.save(dict(state, panes={**state["panes"], "two": {**state["panes"]["two"], "prompt": "other % "}}))
        def settings(db): eng.write(dict(cfg, meta=dict(cfg["meta"], project="other")))

        for change, back in ((records, lambda: team_launch.save(state)), (settings, lambda: eng.write(cfg))):
            with self.subTest(change=change.__name__):
                self.claim()
                self.at_second(member_refresh, "_plan", change, "settings, launch records or process changed")
                back()

    def at_second(self, module, name, change, why):
        """This changes when the second look calls the named function."""
        real, looks = getattr(module, name), []
        def call(*args):
            looks.append(1)
            if len(looks) == 2:
                change(next((a for a in args if hasattr(a, "execute")), None))
            return real(*args)
        with patch.object(module, name, call):
            self.put_off(why)
        self.assertEqual(len(looks), 2)

    def unresumable(self, why):
        with self.no_signal():
            self.step()
        self.assertTrue(self.alive())
        self.failed(why)
        self.assertEqual(len(self.runs()), 1)

    def test_a_clear_that_is_not_on_disk_is_final_without_a_signal(self):
        self.cleared()
        self.claim()
        was = self.file_of_session.stat()
        self.file_of_session.write_text("")
        os.utime(self.file_of_session, ns=(was.st_atime_ns, was.st_mtime_ns))
        self.unresumable("records of the clear are not on disk")

    def before(self, **changes):
        """Change the record of the clear. An older version wrote none of the session before it."""
        with eng.data() as db:
            item = {k: v for k, v in idle_rotation.entry(db, "one").items() if k != "before"}
            idle_rotation.remember(db, "one", {**item, **changes})

    def test_an_older_clear_record_waits_for_the_next_clear(self):
        self.cleared()
        self.before()
        with self.no_signal():
            for _ in range(3):
                self.step()
                self.assertIsNone(self.held())
        with eng.data() as db:
            self.assertFalse(read(db, claims.FAILED))
        self.assertIn("no record of the session before it", eng.status()["refresh"]["one"])
        self.assertEqual((self.notices(), len(self.runs()), self.alive()), ([], 1, True))
        old = self.record, self.session
        self.cleared()
        self.assertEqual(self.record, old[0])
        self.assertNotEqual(self.session, old[1])
        self.claim()
        self.finish()

    def test_a_record_that_loses_the_session_before_it_only_puts_it_off(self):
        self.cleared()
        with eng.data() as db:
            known = idle_rotation.entry(db, "one")["before"]
        self.claim()
        self.before()
        self.put_off("no record of the session before it")
        self.before(before=known)
        self.claim()
        self.finish()

    def test_a_wrong_session_before_the_clear_is_final_without_a_signal(self):
        self.cleared()
        self.before(before="x")
        self.claim()
        self.unresumable("needs the session before and after")

    # --- a member that did not start again
    def not_started(self):
        self.cleared(); self.claim()
        good = (self.root / "claude").read_text()
        (self.root / "claude").write_text("#!/missing\n")
        self.step()
        with self.later():
            self.step()
        self.failed("not typed again")
        self.assertFalse(self.alive())
        (self.root / "claude").write_text(good)

    def aem(self, *args):
        return subprocess.run([sys.executable, str(Path(eng.__file__)), *args, "--dir", self.team], capture_output=True, text=True, timeout=40)

    def recovered(self):
        """In the original shell, once, and ready for work. The failed refresh does not count for the new process."""
        after = team_launch.records()["panes"]["one"]
        self.assertEqual((after["pane"], after["shell"]), (self.record["pane"], self.record["shell"]))
        self.assertTrue(team_launch.owned(eng.team(), "one", self.pane))
        self.until(lambda: self.seen().get("state") == "idle")
        self.assertEqual(self.runs()[1:], [["--name", "unknown-1", "--model", "large"]])
        with eng.data() as db:
            self.assertIsNone(claims.failure(db, "one", [after["pid"], after["birth"]]))
            self.assertFalse(claims.blocks_assignment(db, "one"))
        self.assertNotIn("one", eng.status()["refresh"])

    def test_team_recover_after_a_failed_start(self):
        self.not_started()
        plan = self.aem("team", "recover", "one", "--from", "lead")
        self.assertIn("PLAN", plan.stdout, plan.stderr)
        self.assertEqual(len(self.runs()), 1)
        done = self.aem("team", "recover", "one", "--from", "lead", "--apply")
        self.assertIn("recovered one", done.stdout, done.stderr)
        self.recovered()
        self.assertEqual(len(self.runs("two")), 1)

    def test_aem_start_after_a_failed_start(self):
        self.not_started()
        supervision = PrivateSupervisor(self.team)
        self.addCleanup(supervision.close)
        (self.root / "tmux").unlink()
        supervision.wrap_tmux(self.root / "tmux", self.real_tmux)
        self.addCleanup(supervisor.request_stop, self.team)
        done = self.aem("start")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.recovered()
        self.assertEqual(len(self.runs("two")), 1)

    # --- the loop ends around each side effect
    def crash(self, target, *, before, fenced=True):
        """The loop is lost right before or after this call. Then its fence is that of a dead process."""
        name, attribute = target
        real = getattr(name, attribute)
        def call(*args, **kw):
            if name is os and not args[1]:
                return real(*args)      # it only asks whether a process runs
            if not before:
                real(*args, **kw)
            raise KeyboardInterrupt
        with patch.object(name, attribute, call), self.assertRaises(KeyboardInterrupt):
            self.step()
        if not fenced:
            return
        gone = subprocess.Popen(["true"])
        gone.wait()
        self.write("lead_send_active", dict(who="one", kind=member_refresh.FENCE, pid=gone.pid))

    def test_lost_before_the_signal(self):
        self.cleared(); self.claim()
        self.crash((member_refresh.os, "kill"), before=True)
        self.assertEqual((self.stage(), self.alive()), ("stopping", True))
        with self.no_signal():
            self.step()
            self.assertEqual((self.stage(), self.held()["who"]), ("stopping", "one"))
            with self.later():
                self.step()
        self.assertTrue(self.alive())
        self.failed("did not end after the stop signal")

    def test_lost_after_the_signal(self):
        self.cleared(); self.claim()
        self.crash((member_refresh.os, "kill"), before=False)
        self.assertEqual(self.stage(), "stopping")
        self.until(lambda: not self.alive())
        self.finish()

    def test_lost_before_and_after_the_line(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_run"), before=True)      # the first call only checks the shell
        self.assertEqual((self.stage(), self.alive(), len(self.runs())), ("stopped", False, 1))
        self.finish()

    def test_lost_while_typing_is_never_typed_again(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_type"), before=True)
        self.assertEqual(self.stage(), "typed")
        self.step()
        self.assertEqual((self.held()["who"], len(self.runs())), ("one", 1))
        with self.later():
            self.step()
        self.failed("may have been submitted")
        self.assertEqual(len(self.runs()), 1)

    def test_lost_after_submission_takes_its_own_process_back(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_record"), before=True)
        self.assertEqual(self.stage(), "typed")
        self.until(lambda: len(self.runs()) == 2)
        self.finish()

    def test_lost_after_the_start_and_after_the_failure(self):
        self.cleared(); self.claim()
        self.step()
        self.assertIsNone(self.stage())
        self.crash((claims, "release"), before=True, fenced=False)
        self.assertEqual(self.held()["who"], "one")
        self.finish()

    def test_a_failure_that_was_saved_but_not_cleaned_up(self):
        self.cleared(); self.claim()
        self.crash((member_refresh.os, "kill"), before=True)
        with self.later():
            self.crash((member_refresh, "_mark"), before=True)
        self.assertEqual((self.held(), self.stage()), (None, "stopping"))
        self.step()
        self.failed("did not end")

    # --- after the signal
    def test_a_member_that_ends_late(self):
        self.cleared(); self.claim()
        sent = []
        with self.signals(sent):
            for _ in range(2):
                self.step()
        self.assertEqual((sent, self.stage()), ([(self.record["pid"], signal.SIGTERM)], "signalled"))
        os.kill(self.record["pid"], signal.SIGTERM)
        self.until(lambda: not self.alive())
        self.finish()

    def test_a_program_that_does_not_start(self):
        self.cleared(); self.claim()
        (self.root / "claude").write_text("#!/missing\n")
        self.step()
        self.assertEqual((self.stage(), self.held()["who"]), ("typed", "one"))
        with self.later():
            self.step()
        self.failed("not typed again")

    def test_a_new_process_with_another_session_is_not_given_back(self):
        self.cleared(); self.claim()
        self.step()
        real = loop.look
        with patch("loop.look", lambda *a: {**(real(*a) or {}), "session": "other"}):
            self.until(lambda: self.seen()["state"] == "idle")
            self.step()
            self.assertEqual(self.held()["who"], "one")
            with self.later():
                self.step()
        self.failed("does not show its cleared session")

    def test_another_program_in_the_shell_is_not_taken_for_the_member(self):
        self.cleared(); self.claim()
        self.crash((team_launch, "_type"), before=True)
        self.tmux("send-keys", "-t", self.pane, "sleep 300", "Enter")
        self.until(lambda: self.tmux("display-message", "-p", "-t", self.pane, "#{pane_current_command}").strip() == "sleep")
        self.step()
        self.assertEqual((self.stage(), self.held()["who"]), ("typed", "one"))
        with self.later():
            self.step()
        self.failed("not typed again")
        self.assertIn("cannot verify", self.aem("team", "recover", "one", "--from", "lead", "--apply").stderr)
        self.assertEqual(len(self.runs()), 1)

    def test_a_claim_lost_during_the_wait_for_the_prompt(self):
        self.cleared(); self.claim()
        real = team_launch._run
        def run(*args, preview=False, **kw):
            self.assertTrue(preview, "typed without the claim")
            real(*args, preview=True, **kw)
            self.write(claims.CLAIM, {})
        with patch.object(team_launch, "_run", run):
            self.step()
        self.assertEqual((self.stage(), len(self.runs())), ("stopped", 1))

    def test_no_wake_is_allowed_during_a_refresh(self):
        self.cleared()
        seen, cfg = self.seen(), eng.team()
        def allowed():
            with eng.data() as db:
                return bool(idle_rotation.permits(db, cfg, "one", seen, time.time(), "next", "next 1 x"))
        self.assertTrue(allowed())
        self.claim()
        self.assertFalse(allowed())
        self.finish()

    def test_other_commands_wait_for_the_fence(self):
        """While the process is replaced, aem start and team changes are refused."""
        self.cleared(); self.claim()
        real, tried = member_refresh._type, []
        def between(*args):
            import team_start
            self.no("delivery is in progress", team_start.start, None, eng.team, eng.data, eng.write)
            with self.assertRaisesRegex(eng.No, "another aem team set"), team_resize._alone():
                pass
            tried.append(1)
            return real(*args)
        with patch.object(member_refresh, "_type", between):
            self.step()
        self.assertEqual(tried, [1])
        self.finish()

    def test_the_rotation_keeps_the_session_before_the_clear(self):
        file = Path(self.dir, "handoff.md")
        file.write_text("x")
        item = dict(phase="clearing", at=1.0, session="old", pane="%1", key="idle-clear one 1 x", info=["handoff", str(file)],
                    file_identity=idle_rotation.file_identity(str(file)))
        with eng.data() as db, patch("engine.idle_rotation.loop_notices.mark_typed"), patch("engine.idle_rotation.retire_checkpoint"):
            from unittest.mock import Mock
            got = idle_rotation.verified(db, "one", item, dict(session="new"), 2.0, dict(id=1), Mock(), None)
        self.assertEqual((got["before"], got["session"]), ("old", "new"))


class CodexRefresh(MemberRefresh):
    """The stand-in shows no session of its own, so the observed one is simulated. The rest is real."""
    AGENT = {"agent": "codex", "send": ["true", "{text}"], "answer_send": ["true", "{text}"]}

    def cleared(self):
        self.record, self.session = team_launch.records()["panes"]["one"], str(uuid.uuid4())
        now = time.time()
        with eng.data() as db:
            idle_rotation.remember(db, "one", dict(phase="cleared", at=now, epoch=now, key="idle-clear one 1 x", session=self.session,
                                                   before=str(uuid.uuid4()), pane=self.pane))
        look = patch("engine.integration_restart._observe", lambda io, source, db, cfg, who, record: dict(
            state="idle", since=now, used=0, session=self.session, _model_identity=[record["pid"], record["birth"], None, self.pane, None]))
        look.start()
        self.addCleanup(look.stop)

    def test_a_saved_thread_is_resumed_exactly(self):
        self.cleared()
        file = self.root / ".codex/sessions/2030/01/01" / f"rollout-2030-01-01T00-00-00-{self.session}.jsonl"
        file.parent.mkdir(parents=True)
        file.write_text("{}\n")
        self.claim()
        self.until(lambda: self.step() or not self.held())
        after = team_launch.records()["panes"]["one"]
        self.assertEqual((after["shell"], self.notices()), (self.record["shell"], []))
        self.assertNotEqual(after["pid"], self.record["pid"])
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual((self.runs()[1][-1], self.runs()[1].count("resume")), (self.session, 1))

    UNSAVED = "codex: the cleared thread is not saved"

    def save(self):
        file = self.root / ".codex/sessions/2030/01/01" / f"rollout-2030-01-01T00-00-00-{self.session}.jsonl"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("{}\n")
        return file

    def failures(self):
        with eng.data() as db:
            return read(db, claims.FAILED) or {}

    def waits(self):
        """Nothing is claimed, signalled, told or logged in any round. Status says why, and the member can work."""
        log = Path(self.team, "loop.log")
        lines = log.read_text() if log.exists() else ""
        with self.no_signal():
            for _ in range(3):
                self.step()
                self.assertIsNone(self.held())
        self.assertEqual(log.read_text() if log.exists() else "", lines)
        self.assertEqual((self.alive(), self.stage(), self.notices(), len(self.runs()), self.failures()), (True, None, [], 1, {}))
        status = eng.status()
        self.assertRegex(status["refresh"]["one"], f"due for refresh .*, waiting: {self.UNSAVED}")
        self.assertIn(status["refresh"]["one"], eng.screen(status))
        self.assertEqual(eng.dash.snapshot()["refresh_failed"], {})
        with eng.data() as db:
            self.assertTrue(eng.member_free(db, eng.team(), "one", {"id": 1, "side": False}, None, {}))

    def test_an_unsaved_thread_waits_and_is_refreshed_once_it_is_saved(self):
        self.cleared()
        self.waits()
        self.save()
        self.claim()
        self.until(lambda: self.step() or not self.held())
        self.assertEqual((self.runs()[1][-1], len(self.runs()), self.failures(), self.notices()), (self.session, 2, {}, []))

    def test_a_thread_lost_after_the_claim_only_puts_it_off(self):
        self.cleared()
        file = self.save()
        self.claim()
        file.unlink()
        self.put_off(self.UNSAVED)
        self.waits()

    def test_a_thread_lost_between_the_look_and_the_plan_only_puts_it_off(self):
        self.cleared()
        file = self.save()
        self.claim()
        real = member_refresh._plan
        def plan(*args):
            file.unlink()
            return real(*args)
        with patch.object(member_refresh, "_plan", plan):
            self.put_off(self.UNSAVED)
        self.waits()

    def old_failure(self, **changes):
        """As the version before saved it."""
        process = [self.record["pid"], self.record["birth"]]
        self.write(claims.FAILED, {"one": dict(dict(process=process, reason=self.UNSAVED, at=1), **changes)})

    def test_an_outdated_failure_is_dropped_and_then_waits(self):
        self.cleared()
        self.old_failure()
        self.assertIn("one", eng.dash.snapshot()["refresh_failed"])
        self.step()
        self.assertRegex(Path(self.team, "loop.log").read_text(), "REFRESH one: dropped an outdated failure")
        self.waits()

    def test_an_outdated_failure_of_a_saved_thread_is_refreshed(self):
        self.cleared()
        self.save()
        self.old_failure()
        self.claim()
        self.assertEqual(self.failures(), {})
        self.until(lambda: self.step() or not self.held())
        self.assertEqual((self.runs()[1][-1], self.notices()), (self.session, []))

    def kept(self):
        before = self.failures()
        with self.no_signal():
            for _ in range(2):
                self.step()
        self.assertEqual((self.failures(), self.held(), len(self.runs())), (before, None, 1))

    def test_every_other_failure_stays(self):
        self.cleared()
        pid, birth = self.record["pid"], self.record["birth"]
        for changes in (dict(reason="it did not end after the stop signal"), dict(reason=self.UNSAVED + " x"),
                        dict(reason="claude: the records of the clear are not on disk"),
                        dict(process=[pid + 1, birth]), dict(process=[pid, [birth[0] - 1, birth[1]]])):
            with self.subTest(changes=changes):
                self.old_failure(**changes)
                if "reason" in changes:
                    self.kept()
                    self.assertIn(changes["reason"], eng.dash.snapshot()["refresh_failed"]["one"])
                else:                   # another process: it was never shown for this one
                    with eng.data() as db:
                        self.assertEqual(claims.outdated(db, team_resize.restart_io(), eng.team(), team_launch.records()), {})

    def test_an_unverified_member_or_an_open_restart_keeps_it(self):
        self.cleared()
        self.old_failure()
        io, cfg = team_resize.restart_io(), eng.team()
        state = team_launch.records()
        def found(cfg=cfg):
            with eng.data() as db:
                return list(claims.outdated(db, io, cfg, team_launch.records()))
        self.assertEqual(found(), ["one"])
        with patch.object(team_launch, "verified", return_value=False):
            self.assertEqual(found(), [])
        with patch.object(claims, "process_started", return_value=None):
            self.assertEqual(found(), [])
        with patch.object(team_launch, "records", return_value=dict(state, relaunch={"one": dict(record=self.record)})):
            self.assertEqual(found(), [])
        other = deepcopy(cfg)
        other["members"]["one"].pop("agent")        # this reason is not a deferral for another assistant
        self.assertEqual(found(other), [])

    def test_a_file_or_process_error_is_never_eligible(self):
        self.cleared()
        self.save()
        for name in ("agents.usage_files.locate", "agents.shell.left_behind"):
            with self.subTest(name=name), patch(name, side_effect=OSError("example")), self.no_signal():
                for _ in range(2):
                    self.step()
                    self.assertIsNone(self.held())
                self.assertIn("cannot verify the member", eng.status()["refresh"]["one"])
                self.assertEqual((self.failures(), self.notices(), len(self.runs())), ({}, [], 1))
                with eng.data() as db:
                    self.assertTrue(eng.member_free(db, eng.team(), "one", {"id": 1, "side": False}, None, {}))
        self.claim()

    def test_others_can_write_while_an_outdated_failure_is_checked(self):
        self.cleared()
        self.old_failure()
        free = []
        def watched(real):
            def call(*args):
                db = sqlite3.connect(Path(self.team, "eng.db"), timeout=0, isolation_level=None)
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("ROLLBACK")
                    free.append(True)
                except sqlite3.OperationalError:
                    free.append(False)
                finally:
                    db.close()
                return real(*args)
            return call
        with patch.object(team_launch, "verified", watched(team_launch.verified)), patch.object(team_launch, "panes", watched(team_launch.panes)):
            self.step()
        self.assertEqual(self.failures(), {})
        self.assertGreaterEqual(len(free), 2)
        self.assertTrue(all(free), free)

    def test_what_changed_since_the_check_is_not_dropped(self):
        self.cleared()
        io, source, cfg, launch = team_resize.restart_io(), shuffle._configured(), eng.team(), team_launch.records()
        process = [self.record["pid"], self.record["birth"]]
        def dropped(change):
            self.old_failure()
            with eng.data() as db:
                found = claims.outdated(db, io, cfg, launch)
            self.assertEqual(list(found), ["one"])
            change()
            before = self.failures()
            with eng.data() as db:
                gone = claims.drop_outdated(db, io, source, cfg, launch, found)
            self.assertEqual(self.failures(), {} if gone else before)
            return gone
        def configured():
            new = deepcopy(cfg)
            new["members"]["one"]["model"] = "small"
            eng.write(new)
        claim = dict(who="two", role="member", process=process, at=1)
        for change, back in ((lambda: self.old_failure(at=2), lambda: None),
                             (lambda: self.old_failure(reason="it did not end after the stop signal"), lambda: None),
                             (lambda: self.write(claims.CLAIM, claim), lambda: self.write(claims.CLAIM, {})),
                             (lambda: self.write("mode", "paused"), lambda: self.write("mode", "live")),
                             (configured, lambda: eng.write(cfg)),
                             (lambda: member_refresh._mark(io, "one", dict(record=self.record)), lambda: member_refresh._mark(io, "one", None))):
            self.assertEqual(dropped(change), [])
            back()
        launch = team_launch.records()
        self.assertEqual(dropped(lambda: None), ["one"])

    def test_an_unrelated_failure_opens_no_write_for_the_cleanup(self):
        self.cleared()
        self.old_failure(reason="it did not end after the stop signal")
        with patch.object(claims, "drop_outdated", side_effect=AssertionError("a write")):
            self.kept()

    def test_dropping_one_keeps_the_failures_of_others(self):
        self.cleared()
        two = team_launch.records()["panes"]["two"]
        others = {"two": dict(process=[two["pid"], two["birth"]], reason="it did not end after the stop signal", at=1),
                  "lead": dict(process=[1, [1, 1]], reason=self.UNSAVED, at=1)}
        self.old_failure()
        self.write(claims.FAILED, {**self.failures(), **others})
        self.step()
        self.assertEqual(self.failures(), others)
        self.assertEqual(list(eng.dash.snapshot()["refresh_failed"]), ["two"])


# Only its own tests run for Codex.
for _name in dir(MemberRefresh):
    if _name.startswith("test_") and _name not in vars(CodexRefresh):
        setattr(CodexRefresh, _name, None)


if __name__ == "__main__":
    import unittest
    unittest.main()
