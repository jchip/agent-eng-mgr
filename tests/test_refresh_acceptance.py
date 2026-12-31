"""The refresh of old members and leads, from end to end: helpers, held messages, each assistant, and what a failure shows.
Private teams, private tmux and stand-ins."""
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import unittest
from unittest.mock import patch
import uuid

from test_eng import eng
from agents.claude_probe import process_started
from domain.errors import No
from engine import chat, lead_relaunch, lead_reset_state, member_refresh
from store.state import value
import dash
import lead_wake
import loop
import team_launch
import test_lead_refresh as lead_driver
import test_lead_relaunch as lead
import test_member_refresh as member
import test_team_launch as fixtures

GIT = dict(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
# The name of an MCP server, so that the pane does not count as busy. A daemon's parent ends at once.
HELPER = """import os, sys, time
kind = sys.argv[1]
if kind != "stdio" and os.fork():
    os._exit(0)
if kind == "session":
    os.setsid()
with open("helpers/" + kind + ".new", "w") as f:
    f.write(str(os.getpid()))
os.rename("helpers/" + kind + ".new", "helpers/" + kind)
sys.stdin.read() if kind == "stdio" else time.sleep(60)
"""
# The first process of this assistant starts them. "terminal" stays in its process group and on its terminal,
# as git fsmonitor--daemon does. "session" leaves both.
START = """
if (os.environ.get("ENG_MEMBER") or None) == WHO and not os.path.exists("helpers"):
    import subprocess
    os.mkdir("helpers")
    helper = subprocess.Popen([sys.executable, "example-mcp.py", "stdio"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    for kind in KINDS:
        subprocess.run([sys.executable, "example-mcp.py", kind], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if os.path.isdir("repo"):
        subprocess.run(["git", "-C", "repo", "-c", "core.fsmonitor=true", "status"], stdout=subprocess.DEVNULL)
"""


def only_own(cls):
    """A fixture brings its own tests. They run in their own module."""
    for name in dir(cls):
        if name.startswith("test_") and name not in vars(cls):
            setattr(cls, name, None)
    return cls


class Helpers:
    """With the stand-in of `module`, whose first process as `WHO` starts helpers."""
    def start_with_helpers(self, module, who, start):
        kinds = ("session", "terminal") if "terminal_helper" in self._testMethodName else ("session",)
        first = "import json, os, signal, sys\n"
        self.assertEqual(module.SESSION.count(first), 1)
        with patch.object(module, "SESSION", module.SESSION.replace(first, first + START.replace("WHO", repr(who)).replace("KINDS", repr(kinds)))):
            start()

    def helper(self, kind):
        file = self.root / "helpers" / kind
        self.until(file.exists)
        pid = int(file.read_text())
        birth = process_started(pid)
        self.assertTrue(birth)
        self.addCleanup(self.end, pid, birth)
        return pid, birth

    def end(self, pid, birth):
        if process_started(pid) == birth:
            os.kill(pid, signal.SIGKILL)

    def running(self, helper): return process_started(helper[0]) == helper[1]

    def helpers(self):
        """What this assistant started, and one that it did not."""
        unrelated = subprocess.Popen(["sleep", "60"])
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.kill)
        got = {kind: self.helper(kind) for kind in ("stdio", "session")}
        return dict(got, unrelated=(unrelated.pid, process_started(unrelated.pid)))

    def only_the_assistant_was_signalled(self, module, do):
        real, sent = os.kill, []

        def kill(pid, sig):
            if sig:
                sent.append((pid, sig))
            return real(pid, sig)
        with patch.object(module.os, "kill", kill), patch.object(module.os, "killpg", side_effect=AssertionError("a group was signalled")):
            do()
        self.assertEqual(sent, [(self.record["pid"], signal.SIGTERM)])

    def outcome(self, helpers):
        self.until(lambda: not self.running(helpers["stdio"]))
        self.assertEqual({kind for kind in helpers if self.running(helpers[kind])}, {"session", "unrelated"})


@only_own
class MemberAcceptance(Helpers, member.MemberRefresh):
    def setUp(self):
        super_setup = super().setUp
        real = team_launch._spawn

        def spawn(*args, **kw):         # the folder exists only after the fixture made it
            (Path(self.dir) / "example-mcp.py").write_text(HELPER)
            if "git" in self._testMethodName and not (Path(self.dir) / "repo").exists():
                subprocess.run(["git", "init", "-q", str(Path(self.dir) / "repo")], check=True, env={**os.environ, **GIT})
            return real(*args, **kw)
        git = patch.dict(os.environ, GIT)
        git.start()
        self.addCleanup(git.stop)
        with patch.object(team_launch, "_spawn", spawn):
            self.start_with_helpers(member, "one", super_setup)

    def refresh(self):
        self.claim()
        self.finish()

    def test_the_old_process_and_its_stdio_helper_end_and_no_other(self):
        self.cleared()
        helpers = self.helpers()
        self.only_the_assistant_was_signalled(member_refresh, self.refresh)
        self.assertFalse(self.alive())
        self.outcome(helpers)

    @unittest.skipUnless(subprocess.run(["git", "fsmonitor--daemon", "status"], capture_output=True, text=True).stderr.find("not supported") < 0,
                         "this git has no file monitor")
    def test_a_git_file_monitor_puts_it_off_before_the_signal(self):
        def monitor(what):
            return subprocess.run(["git", "-C", str(self.root / "repo"), "fsmonitor--daemon", what], capture_output=True, text=True,
                                  env={**os.environ, **GIT}).stdout
        self.addCleanup(monitor, "stop")
        self.assertIn("is watching", monitor("status"))
        self.cleared()
        self.waits()
        self.assertIn("is watching", monitor("status"))
        monitor("stop")                 # the test's own monitor, in its own folder
        self.refresh()

    def waits(self):
        """Not claimed, and status names the process."""
        with self.no_signal():
            for _ in range(2):
                self.step()
                self.assertIsNone(self.held())
        self.assertTrue(self.alive())
        self.assertRegex(eng.status()["refresh"]["one"], r"process \d+ would outlive the member and keep its terminal busy")
        self.assertEqual((self.notices(), len(self.runs())), ([], 1))

    def test_a_terminal_helper_puts_it_off_before_the_signal(self):
        self.cleared()
        helper = self.helper("terminal")
        self.assertEqual(os.getpgid(helper[0]), os.getpgid(self.record["pid"]))
        self.waits()
        self.assertIn(f"process {helper[0]} ", eng.status()["refresh"]["one"])
        self.end(*helper)
        self.until(lambda: not self.running(helper))
        self.refresh()

    def test_a_terminal_helper_that_starts_after_the_claim(self):
        helper = self.helper("terminal")
        self.cleared()
        with patch("agents.shell.left_behind", return_value=[]):
            self.claim()
        self.put_off("keep its terminal busy")
        self.assertTrue(self.running(helper))

    def test_same_pane_identity_and_settings(self):
        self.cleared()
        self.refresh()
        first, second = [call for call in self.calls() if call[1] == "one"]
        self.assertEqual(second[:3], first[:3])             # pane, ENG_MEMBER and ENG_DIR
        self.assertEqual(second[3], first[3] + ["--resume", self.session])

    def test_a_chat_waits_and_comes_once_afterwards(self):
        self.cleared()
        loop.one_round()
        self.assertEqual(self.held()["who"], "one")
        with eng.data() as db:
            chat.run(db, eng.team(), "two", "dm", target="one", body="example chat")
        loop.one_round()
        self.assertTrue(self.held())
        self.assertEqual(self.got(), ["example", "/clear"])
        self.finish()
        self.until(lambda: loop.one_round() or len(self.got()) > 2)
        for _ in range(3):
            loop.one_round()
        self.assertEqual(len(self.got()), 3)
        self.assertIn(" inbox --dir ", self.got()[2])

    def test_background_work_puts_it_off(self):
        self.cleared()
        real = loop.look
        with patch("loop.look", lambda *a: {**(real(*a) or {}), "state": "shell"}):
            self.step()
            self.assertIsNone(self.held())
        self.claim()
        with patch("loop.look", lambda *a: {**(real(*a) or {}), "state": "shell"}):
            self.put_off("idle")
        self.refresh()

    def test_a_failed_start_shows_until_it_is_recovered(self):
        def texts():
            shown = " ".join(dash.plain(dash.picture(dash.snapshot(), 200, 50, time.time())).split())
            return " ".join(eng.screen(eng.status()).split()), shown

        for text in texts():
            self.assertNotIn("refresh failed", text)
        self.not_started()
        with eng.data() as db:
            db.execute("DELETE FROM notice")            # it does not depend on the notice
            value(db, "states", {"one": {"state": "gone"}})
        for text in texts():
            self.assertIn("refresh failed: the start line may have been submitted", text)
        self.assertIn("aem team recover one --apply", texts()[0])
        details = [row.details for row in dash.members_part(dash.snapshot(), time.time(), 200)[4] if row.key == "one"]
        self.assertIn("aem team recover one --apply", str(details))
        done = self.aem("team", "recover", "one", "--from", "lead", "--apply")
        self.assertIn("recovered one", done.stdout, done.stderr)
        for text in texts():
            self.assertNotIn("refresh failed", text)


@only_own
class AgyMember(member.CodexRefresh):
    """The status line names the conversation of this process. The observed screen is simulated, the rest is real."""
    AGENT = {"agent": "agy", "send": ["true", "{text}"], "answer_send": ["true", "{text}"]}

    def setUp(self):
        real = team_launch._spawn

        def spawn(cfg, who, session, args, **kw):
            exe = Path(self.dir, "agy")
            exe.write_text(f"#!{fixtures.PYTHON}\n" + fixtures.FAKE)
            exe.chmod(0o700)            # from here on PATH finds only the stand-in
            return real(cfg, who, session, team_launch.command(cfg, who), **kw)
        look = lambda _, who="one": {"state": "idle"}       # agy shows its state only in a real status line
        with patch.object(team_launch, "_spawn", spawn), patch.object(type(self), "seen", look):
            super().setUp()

    def test_a_verified_conversation_is_resumed_exactly(self):
        self.cleared()
        named(self.team, self.record, self.session)
        self.claim()
        self.until(lambda: self.step() or not self.held())
        after = team_launch.records()["panes"]["one"]
        self.assertEqual((after["pane"], after["shell"], self.notices()), (self.record["pane"], self.record["shell"], []))
        first, second = self.runs()
        self.assertEqual(second[-2:], ["--conversation", self.session])
        self.assertEqual(second[:2], first[:2])

    def test_an_unverified_conversation_is_final_without_a_signal(self):
        self.cleared()
        named(self.team, self.record, str(uuid.uuid4()))
        self.claim()
        self.unresumable("agy: the cleared conversation is not verified")


def named(team, record, session):
    """What the status line of this agy process saved."""
    folder = Path(team, "status")
    folder.mkdir(mode=0o700, exist_ok=True)
    file = folder / f"agy-{record['pid']}.owner.json"
    file.write_text(json.dumps(dict(conversation_id=session, birth=record["birth"])))
    file.chmod(0o600)


@only_own
class LeadAcceptance(Helpers, lead.LeadRelaunch):
    def setUp(self):
        real = team_launch._spawn

        def spawn(*args, **kw):
            (Path(self.dir) / "example-mcp.py").write_text(HELPER)
            return real(*args, **kw)
        with patch.object(team_launch, "_spawn", spawn):
            self.start_with_helpers(lead, None, super().setUp)

    def test_the_old_lead_and_its_stdio_helper_end_and_no_other(self):
        self.cleared()
        helpers = self.helpers()

        def relaunch():
            lead_relaunch.stop(self.io, "lead")
            lead_relaunch.start(self.io, "lead")
        self.only_the_assistant_was_signalled(lead_relaunch, relaunch)
        self.assertFalse(self.alive())
        self.outcome(helpers)
        self.kept()

    def test_a_terminal_helper_refuses_the_stop(self):
        self.cleared()
        helper = self.helper("terminal")
        self.refused(f"process {helper[0]} would outlive the lead")
        self.end(*helper)
        self.until(lambda: not self.running(helper))
        self.assertEqual(lead_relaunch.stop(self.io, "lead"), self.session)


class OtherLead(lead.LeadRelaunch):
    """A Codex or agy lead. Its observation is simulated. The plan, process, shell and line are real."""
    def setUp(self):
        real = team_launch._spawn

        def spawn(cfg, who, *args, **kw):
            if who == "lead":
                cfg["meta"]["lead_agents"] = {"lead": self.AGENT}
                exe = Path(self.dir, self.AGENT)
                exe.write_text(f"#!{fixtures.PYTHON}\n" + fixtures.FAKE)
                exe.chmod(0o700)
                args = args[0], team_launch.command(cfg, who, notice=False), *args[2:]
            return real(cfg, who, *args, **kw)
        with patch.object(team_launch, "_spawn", spawn), patch.object(type(self), "observed", lambda _: {"state": "idle"}):
            super().setUp()
        self.record, self.session = team_launch.records()["panes"]["lead"], str(uuid.uuid4())
        file = Path(self.dir, "handoff.md")
        file.write_text("Example handoff\n")
        seen = dict(agent=self.AGENT, pane=self.pane, state="idle", session=self.session, reset_blank=True, used=0,
                    _model_identity=[self.record["pid"], self.record["birth"], None, self.pane, None], pin=["example"])
        self.io = replace(self.io, observe=lambda *args: seen)
        with eng.data() as db:
            value(db, lead_reset_state.STATE, {"lead": dict(phase="clearing", at=time.time(), clear_at=time.time(), file=str(file))})
        self.fence()
        held = patch.multiple("engine.lead_reset_state", valid_file=lambda record: True, new_session=lambda *args: True, blank=lambda seen: True)
        held.start()
        self.addCleanup(held.stop)
        with eng.data() as db:
            item = dict(lead_reset_state.item(db, "lead"), identity=["example", str(uuid.uuid4())])
            value(db, lead_reset_state.STATE, {"lead": item})

    def resumed(self, tail):
        self.assertEqual(lead_relaunch.stop(self.io, "lead"), self.session)
        lead_relaunch.start(self.io, "lead")
        after = team_launch.records()["panes"]["lead"]
        self.assertEqual((after["pane"], after["shell"]), (self.record["pane"], self.record["shell"]))
        self.until(lambda: len(self.leads()) == 2)
        self.assertEqual(self.leads()[1][-len(tail):], tail)
        self.assertFalse([word for word in self.leads()[1] if " notices " in word])


@only_own
class CodexLead(OtherLead):
    AGENT = "codex"

    def test_a_saved_thread_is_resumed_exactly(self):
        file = self.root / ".codex/sessions/2030/01/01" / f"rollout-2030-01-01T00-00-00-{self.session}.jsonl"
        file.parent.mkdir(parents=True)
        file.write_text("{}\n")
        self.resumed([self.session])
        self.assertEqual(self.leads()[1].count("resume"), 1)

    def test_an_unsaved_thread_is_refused_without_a_signal(self):
        self.refused("codex: the cleared thread is not saved")
        self.assertEqual(len(self.leads()), 1)


@only_own
class AgyLead(OtherLead):
    AGENT = "agy"

    def test_a_verified_conversation_is_resumed_exactly(self):
        named(self.team, self.record, self.session)
        self.resumed(["--conversation", self.session])

    def test_an_unverified_conversation_is_refused_without_a_signal(self):
        named(self.team, self.record, str(uuid.uuid4()))
        self.refused("agy: the cleared conversation is not verified")


@only_own
class LeadDisplay(lead_driver.LeadRefresh):
    def shown(self):
        now = self.now
        with patch("time.time", lambda: now):
            data = eng.status()
            with eng.data() as db:
                data["lead_wake"] = lead_wake.LeadWake.status(db, now)
            snap = dict(dash.snapshot(), lead_wake=data["lead_wake"])
        return " ".join(eng.screen(data).split()), " ".join(row.text if hasattr(row, "text") else str(row) for row in dash.lead_part(snap, now)[4])

    def test_a_failed_lead_restart_shows_and_keeps_the_handoff(self):
        path = self.cleared()
        with patch.object(lead_relaunch, "stop", return_value="clear"), \
             patch.object(lead_relaunch, "start", side_effect=No("example failure")) as start:
            for _ in range(3):
                self.step()
        start.assert_called_once()
        for text in self.shown():
            self.assertIn("example failure", text)
        self.assertEqual((self.item()["file"], path.read_text()), (str(path), "Example handoff\n"))
        with eng.data() as db:
            self.assertTrue(lead_reset_state.blocks_wakes(db, "lead", self.now))
        self.assertIn(str(path), self.refresh.reset.command("lead-restore", "lead", None, self.now))

    def test_a_due_lead_shows_why_it_waits_only_while_it_is_due(self):
        self.refresh.io.window.client_activity = lambda cfg: (self.now - 5,)
        self.assertFalse(self.step())
        screen, board = self.shown()
        self.assertIn("lead refresh or clear waits: waiting to verify 15 minutes of terminal inactivity", screen)
        self.assertNotIn("stalled", screen + board)
        self.refresh.io.window.client_activity = lambda cfg: ()
        with patch("agents.shell.left_behind", return_value=[44]):
            self.assertFalse(self.step())
        self.assertIn("process 44 would outlive the lead and keep its terminal busy", " ".join(self.shown()))
        self.assertEqual(self.actions, [])
        young = [33, [self.now - 60, 0]]
        self.launches = {"panes": {"lead": self.launch_record(young)}}
        self.seen["_model_identity"] = young
        self.assertFalse(self.step())
        self.assertNotIn("outlive", " ".join(self.shown()))


OtherLead = only_own(OtherLead)

if __name__ == "__main__":
    unittest.main()
