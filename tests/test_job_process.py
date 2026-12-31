"""Real process trees of a disposable fake assistant, and the rounds that judge them."""
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "eng"
sys.path[:0] = [str(ROOT), str(ROOT.parent / "tests")]

from agents import process_tree, tool_calls
from test_eng import Case, eng
from test_ctx import FakeLive
from engine import job_process
from store.reports import messages
from store.state import value

SECRET = "hunter2-secret"
NAMES = ("claude", "codex", "agy")


class Trees(unittest.TestCase):
    """A disposable shell stands in for the assistant and launches its commands immediately."""

    def session(self, agent, *commands, foreground=()):
        script = "\n".join([*(shlex.join(c) + " &" for c in commands), "echo up", shlex.join(foreground), "read done"])
        # Bash keeps the name it was started with, so it stands in for the assistant.
        proc = subprocess.Popen([agent, "-c", script], executable="/bin/bash", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                start_new_session=True, text=True)
        self.addCleanup(self.stop, proc)
        self.assertEqual(proc.stdout.readline(), "up\n")
        time.sleep(0.3)
        return proc

    def stop(self, proc):
        # Only the group this test started.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        proc.stdout.close()
        proc.stdin.close()

    def seat(self, *roots):
        """Every process below a root sits in its pane."""
        table = process_tree.table()

        def seat(pid):
            pid, steps = int(pid), 0
            while pid in table:
                for pane, root in roots:
                    if pid == root:
                        return pane, steps
                pid, steps = table[pid][0], steps + 1
            return None, 0
        return seat

    def found(self, proc, agent="claude"):
        return process_tree.commands(process_tree.table(), self.seat(("%1", proc.pid)), {"ada": ("%1", agent)})["ada"]


class Classification(Trees):
    def test_every_assistant_and_its_command(self):
        for agent in NAMES:
            with self.subTest(agent):
                proc = self.session(agent, ["/bin/sh", "-c", f"sleep 30; : {SECRET}"])
                found = self.found(proc, agent)
                self.assertEqual([c["program"] for c in found], ["sleep"])
                self.assertNotIn(SECRET, json.dumps(found))

    def test_launcher_is_traversed_at_startup(self):
        with tempfile.TemporaryDirectory() as folder:
            launcher = Path(folder, "codex.js")
            launcher.write_text("bash -c \"exec -a codex /bin/bash -c 'sleep 30; :'\"; :")
            proc = self.session("codex", ["/bin/bash", "-c", "exec -a node /bin/bash " + shlex.quote(str(launcher))])
            self.assertEqual([c["program"] for c in self.found(proc, "codex")], ["sleep"])

    def test_ordinary_arguments_are_not_helper_or_aem_invocations(self):
        with tempfile.TemporaryDirectory() as folder:
            ordinary = Path(folder, "sample.py")
            ordinary.write_text("import time; time.sleep(30)")
            proc = self.session("claude", [sys.executable, str(ordinary), "some-mcp-server"],
                                [sys.executable, str(ordinary), str(ROOT.parent / "aem")],
                                [sys.executable, "-c", "import time; time.sleep(30)", str(ROOT / "eng.py")],
                                [sys.executable, str(ordinary), "<defunct>"])
            self.assertEqual(len(self.found(proc)), 4)

    def test_machinery_of_the_session_and_aem_are_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            server = Path(folder, "some-mcp-server")
            server.symlink_to("/bin/sleep")
            helper = Path(folder, "caffeinate")
            helper.symlink_to("/bin/sleep")
            script = Path(folder, "mcp-server.py")
            script.write_text("import time; time.sleep(30)")
            relay = [sys.executable, "-u", str(ROOT / "agents/codex_relay.py"),
                     str(Path(folder, "status")), "/bin/sleep", "30"]
            proc = self.session("claude", [str(server), "30"], [str(helper), "30"],
                                [sys.executable, "-u", str(script)], relay)
            children = [pid for pid, (parent, _) in process_tree.table().items() if parent == proc.pid]
            self.assertEqual(len(children), 4)
            self.assertEqual(self.found(proc), [])

    def test_aem_beside_other_work_is_not_aem_owned(self):
        with tempfile.TemporaryDirectory() as folder:
            # The real CLI waits on a private FIFO before it has any settings to apply.
            pipe = Path(folder, "input")
            os.mkfifo(pipe)
            args = ["config", "--dir", folder, str(pipe)]
            aem = [str(ROOT.parent / "aem"), *args]
            cli = [sys.executable, str(ROOT / "eng.py"), *args]
            proc = self.session("claude", aem, cli, ["/bin/sh", "-c", f"{shlex.join(cli)} & sleep 30; :"])
            table = process_tree.table()
            self.assertEqual(sum(parent == proc.pid for parent, _ in table.values()), 3)
            self.assertEqual([c["program"] for c in self.found(proc)], ["sleep"])

    def test_another_pane_and_an_idle_session_have_no_commands(self):
        proc = self.session("claude")
        self.assertEqual(self.found(proc), [])
        table = process_tree.table()
        self.assertEqual(process_tree.commands(table, self.seat(("%1", proc.pid)), {"bob": ("%2", "claude")}), {})


class Blocking(Trees):
    def transcript(self, *records):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        file = Path(folder.name, "t.jsonl")
        file.write_text("".join(json.dumps(dict(r, timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)))) + "\n"
                                for at, r in records))
        return str(file)

    def pending(self, read, *records):
        with patch.object(tool_calls, "locate", return_value=[self.transcript(*records)]):
            return read("session")

    def test_claude_foreground_background_and_answered(self):
        def call(id_, answer="m1", **more):
            return dict(type="assistant", message=dict(id=answer, content=[
                dict(type="tool_use", id=id_, name="Bash", input=dict(command=SECRET, **more))]))
        result = dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="a")]))
        self.assertEqual(self.pending(tool_calls.claude, (1000, call("a"))), 1000)
        self.assertIsNone(self.pending(tool_calls.claude, (1000, call("a", run_in_background=True))))
        self.assertIsNone(self.pending(tool_calls.claude, (1000, call("a")), (1001, result)))
        later = dict(type="assistant", message=dict(id="m2", content=[]))
        self.assertIsNone(self.pending(tool_calls.claude, (1000, call("a")), (1002, later)))

    def test_codex_pending_and_answered(self):
        def item(**payload):
            return dict(type="response_item", payload=payload)
        call = item(type="function_call", name="exec_command", call_id="a")
        self.assertEqual(self.pending(tool_calls.codex, (1000, call)), 1000)
        self.assertIsNone(self.pending(tool_calls.codex, (1000, call),
                                       (1001, item(type="function_call_output", call_id="a"))))

    def observe(self, agent, state, since):
        proc = self.session(agent, foreground=["/bin/sleep", "30"])
        cfg = dict(meta=dict(shell_gate=["/gate"]), members=dict(ada=dict(name="ada", pane="%1", agent=agent)))
        states = dict(ada=dict(state=state, session="12345678"))
        if agent == "codex":
            call = dict(type="response_item", payload=dict(type="function_call", name="exec_command", call_id="a"))
        else:
            call = dict(type="assistant", message=dict(id="m", content=[
                dict(type="tool_use", id="a", name="Bash", input=dict(command=SECRET))]))
        files = [] if since is None else [self.transcript((time.time() + since, call))]
        with patch.object(tool_calls, "locate", return_value=files):
            found = job_process.observe(cfg, self.seat(("%1", proc.pid)), states, time.time())
        return states["ada"].get("job_blocker"), found

    def test_only_a_proven_foreground_command_blocks(self):
        for agent in ("claude", "codex"):
            blocker, found = self.observe(agent, "busy", -1)
            self.assertRegex(blocker or "", r"^sleep \d+s$")
            self.assertTrue(found["ada"][0]["blocks"])
        self.assertIsNone(self.observe("claude", "busy", None)[0])     # background job or no call
        self.assertIsNone(self.observe("claude", "busy", 60)[0])       # the command is older than the call
        self.assertIsNone(self.observe("claude", "idle", -30)[0])
        self.assertIsNone(self.observe("claude", "shell", -30)[0])     # an idle turn beside a background job
        self.assertEqual(self.observe("claude", "gone", -30)[1], {})
        blocker, found = self.observe("agy", "busy", -30)              # no proof: only the age rule applies
        self.assertIsNone(blocker)
        self.assertEqual(len(found["ada"]), 1)

    def test_a_busy_lead_has_no_member_record(self):
        proc = self.session("claude", ["/bin/sleep", "30"])
        cfg = dict(meta=dict(shell_gate=["/gate"], lead_panes=dict(TLM="%1")), members={})
        states = dict(TLM=dict(state="busy", session="12345678"))
        found = job_process.observe(cfg, self.seat(("%1", proc.pid)), states, time.time())
        self.assertEqual(len(found["TLM"]), 1)
        self.assertNotIn("job_blocker", states["TLM"])

    def test_nothing_is_watched_without_hosted_jobs(self):
        self.assertIsNone(job_process.observe(dict(meta={}, members={}), None, {}, 0, read=self.fail))


class Escalation(Trees, Case):
    def setUp(self):
        Case.setUp(self)
        self.cfg = dict(meta=dict(shell_gate=["/gate"], job_hosting=True), members=dict(ada=dict(name="ada")))
        self.proc = self.session("claude", ["/bin/sleep", "30"])
        self.commands = self.found(self.proc)
        self.start = self.commands[0]["started"]
        self.told = []

    def look(self, after, commands=None, blocks=False):
        found = {"ada": [dict(c, blocks=blocks) for c in (self.commands if commands is None else commands)]}
        with eng.data() as db:
            return job_process.apply(lambda db, who, text, key: self.told.append((who, text)), db, self.cfg,
                                     found, self.start + after)

    def saved(self):
        with eng.data() as db:
            return value(db, job_process.KEY)

    def test_owner_then_lead_once_each(self):
        self.assertEqual(self.look(599), [])
        self.assertEqual(self.told, [])
        self.assertEqual(self.look(601), [])
        self.assertEqual(self.look(700), [])
        self.assertEqual([who for who, _ in self.told], ["ada"])
        lead = self.look(901)
        self.assertEqual(len(lead), 1)
        self.assertIn("sleep", lead[0]["text"])
        self.assertEqual(self.look(2000), [])

    def test_blocked_goes_straight_to_the_lead(self):
        lead = self.look(601, blocks=True)
        self.assertIn("ada is blocked by sleep 10m", lead[0]["text"])
        self.assertEqual(self.told, [])

    def test_alive_but_unseen_stays_and_ended_goes(self):
        self.look(601)
        self.look(602, commands=[])
        self.assertEqual(len(self.saved()), 1)
        self.stop(self.proc)
        deadline = time.time() + 5
        while self.commands[0]["pid"] in process_tree.table() and time.time() < deadline:
            time.sleep(0.05)
        self.look(603, commands=[])
        self.assertEqual(self.saved(), {})

    def test_without_the_opt_in_nothing_is_told_or_kept(self):
        self.look(601)
        del self.cfg["meta"]["job_hosting"]
        self.assertEqual(self.look(2000), [])
        self.assertEqual(self.saved(), {})
        self.assertEqual(len(self.told), 1)

    def test_a_reused_pid_and_a_new_owner_are_new(self):
        self.look(601)
        self.look(602, commands=[dict(self.commands[0], key=self.commands[0]["key"] + "0")])
        self.assertEqual(len(self.told), 2)
        self.cfg["members"]["bob"] = dict(name="bob")
        with eng.data() as db:
            job_process.apply(lambda db, who, text, key: self.told.append((who, text)), db, self.cfg,
                              {"bob": [dict(self.commands[0], key=self.commands[0]["key"] + "0")]}, self.start + 603)
        self.assertEqual(self.told[-1][0], "bob")


class Rounds(Trees, FakeLive):
    """The whole round: a real command below ada's pane becomes a fixed line for ada, then a lead item."""

    def test_unmanaged_command_reaches_owner_then_lead(self):
        cfg = eng.team()
        cfg["meta"].update(shell_gate=["/usr/bin/env"], job_hosting=True)
        eng.config("lead", json.dumps(cfg))
        proc = self.session("claude", ["/bin/sleep", "30"])
        pane = eng.team()["members"]["ada"]["pane"]
        self.set("ada", "idle", 600)
        seats = self.seat((pane, proc.pid))
        with patch("window.seats", lambda cfg: seats), patch.object(job_process, "LONG", 0):
            for _ in range(3):
                self.round(30)      # seen, queued for ada, typed
            self.assertEqual(len([t for t in self.typed_to("ada") if " next " in t]), 1)
            self.assertFalse([t for t in self.typed_to("ada") if "sleep" in t])
            with eng.data() as db:
                self.assertIn("outside AEM: sleep", " ".join(messages(db, "ada")))
            with patch.object(job_process, "ANSWER", 0):
                self.round(30)
                self.round(30)
        self.assertEqual(len([n for n in self.lead_notices() if "outside AEM" in n["text"]]), 1)


if __name__ == "__main__":
    unittest.main()
