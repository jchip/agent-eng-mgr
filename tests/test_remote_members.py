"""Private pipe connector, real CLI, real observation and receipt checks, no assistant login."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_eng import Case, eng
import loop
from agents import claude_socket, remote_session, shell
from domain.values import FixedLine
from engine import chat, member_inbox, remote_hub, remote_members, task_activity
from store.state import value


class Members(Case):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"] = {w: cfg["members"][w] for w in ("ada", "ben")}
        cfg["members"]["ada"].pop("pane")
        cfg["remotes"] = {"box": {"host": "second", "members": {"ada": ["next", "inbox"]}}}
        eng.config("lead", json.dumps(cfg))
        self.cfg = cfg
        with eng.data() as db:
            value(db, "mode", "live")

    def test_requires_opt_in_and_an_exclusive_member(self):
        for agent in ("claude", "codex", "agy"):
            members = dict(self.cfg["members"], ada=dict(self.cfg["members"]["ada"], agent=agent))
            self.assertEqual(eng.faults(dict(self.cfg, members=members)), [])
        self.no("prestarted", shell.command, self.cfg, "ada", self.team)
        self.no("prestarted", eng.do, "start", "lead", {})
        for who in ("other", "lead"):
            bad = {"box": dict(host="second", members={who: ["next"]})}
            self.assertTrue(eng.faults(dict(self.cfg, remotes=bad)))
        for extra in (dict(pane="%4"), dict(send=["sample"]), dict(agent="other"), dict(manage_context=True)):
            members = dict(self.cfg["members"], ada=dict(self.cfg["members"]["ada"], **extra))
            self.assertTrue(eng.faults(dict(self.cfg, members=members)))
        for actions in ([], ["stop"], ["next", "next"], ["next", "custom"]):
            bad = {"box": dict(host="second", members={"ada": actions})}
            self.assertTrue(eng.faults(dict(self.cfg, remotes=bad)))
        self.no("only lead", eng.do, "remote", "ada", dict(name="box", settings=self.dir))
        self.no("unknown connector", eng.do, "remote", "lead", dict(name="other", settings=self.dir))

    def test_lost_notice_once_and_running_task_stays_assigned(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        with eng.data() as db:
            value(db, "remote", {"members": {"ada": dict(at=time.time() - 130, conn=None, state="idle")}})
        loop.one_round()
        loop.one_round()
        with eng.data() as db:
            rows = db.execute("SELECT text FROM notice WHERE text LIKE '%lost on second%' AND mark='NOW'").fetchall()
            self.assertEqual(len(rows), 1, [r[0] for r in rows])
            self.assertIn("Check connector box", rows[0][0])
            self.assertFalse(eng.member_free(db, self.cfg, "ada", eng.get(db, task), None, {}))
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.assertIn("second lost", eng.screen(eng.status()))

    def start(self, *, timeout=8):
        home = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.worker = self.root / "ada"
        sock = self.root / "member.sock"
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(str(sock))
        sock.chmod(0o600)
        self.listener.listen()
        self.listener.settimeout(8)
        pid = os.getpid()
        (self.root / "members.json").write_text(json.dumps({"ada": dict(pid=pid, session="first")}))
        registration = self.root / f".claude/sessions/{pid}.json"
        registration.parent.mkdir(parents=True)
        self.registration = registration
        registration.write_text(json.dumps(dict(pid=pid, procStart="now", status="idle", sessionId="first",
                                                peerProtocol=1, messagingSocketPath=str(sock))))
        self.transcript = self.root / ".claude/projects/sample/first.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text(json.dumps(dict(type="assistant", timestamp="2025-01-01T12:00:00Z",
                                                  message=dict(model="sample", usage=dict(input_tokens=1234)))) + "\n")
        self.central = self.launch()
        self.addCleanup(self.stop)
        end = time.monotonic() + timeout
        while not (self.worker / remote_session.CLAIM).exists() or self.status()["state"] != "idle":
            if self.central.poll() is not None:
                self.fail(self.central.communicate())
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)

    def launch(self):
        return subprocess.Popen([sys.executable, eng.__file__, "remote", "box", str(self.root), "--from", "lead", "--dir", self.team],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def status(self):
        with eng.data() as db:
            return remote_hub.status(db, self.cfg["remotes"], time.time())["ada"]

    def stop(self):
        if self.central.poll() is None:
            self.central.send_signal(signal.SIGINT)
        try:
            self.central.communicate(timeout=7)
        except subprocess.TimeoutExpired:
            self.central.kill()
            self.central.communicate(timeout=2)
            self.fail("connector did not stop")

    def cli(self, *args, refused=False):
        result = subprocess.run([sys.executable, eng.__file__, *args, "--dir", str(self.worker)],
                                capture_output=True, text=True, timeout=23, env=dict(PATH=os.defpath, HOME=str(self.root)))
        self.assertNotIn(self.team, result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, not refused, result.stderr)
        if not refused:
            return json.loads(result.stdout)

    def receive(self, action):
        got = []

        def receipt():
            with self.listener.accept()[0] as peer:
                peer.settimeout(3)
                with peer.makefile() as stream:
                    text = json.loads(stream.readline())["message"]["content"]
                got.append(claude_socket.unnamed(text))
                with self.transcript.open("a") as file:
                    file.write(json.dumps(dict(type="queue-operation", operation="enqueue", content=text)) + "\n")

        thread = threading.Thread(target=receipt, daemon=True)
        thread.start()
        try:
            loop.one_round()
        finally:
            thread.join(timeout=10)
        self.assertEqual(len(got), 1)
        self.assertTrue(FixedLine.is_fixed(got[0]))
        self.assertIn(f" {action} --dir {self.worker} --from ada", got[0])

    def test_mixed_team_uses_adapter_and_portable_scoped_cli(self):
        self.start()
        job = self.add("central attachment", only=["ada"], job=self.file)
        task = self.add("read example", only=["ada"], done_when="summarize findings")
        local = self.add("local", only=["ben"])
        with patch.object(loop, "signs", return_value=({"%1": dict(name="ada", pid=1), "%2": dict(name="ben", pid=2)}, {})), \
                patch.object(loop, "claude", return_value=dict(state="busy", since=time.time(), used=12, session="local")) as probe:
            self.receive("next")
            self.assertEqual({c.args[0] for c in probe.call_args_list}, {"%2"})
        status = eng.status()
        self.assertIn("second online", eng.screen(status))
        self.assertEqual(status["states"]["ada"]["used"], 1234)
        self.assertEqual(status["states"]["ada"]["model"], "sample")
        self.assertEqual(status["states"]["ben"]["session"], "local")
        self.assertNotIn("first", json.dumps(status["remote"]))
        self.gets("ben", local)
        self.cli("next", "--from", "ben", refused=True)
        self.cli("next", "--task", str(job), refused=True)
        self.cli("next", "--task", str(local), refused=True)
        self.cli("mode", "off", refused=True)
        reply = self.cli("next", "--from", "ada")
        self.assertEqual([t["id"] for t in reply["tasks"]], [task])
        self.assertEqual(reply["tasks"][0]["done_when"], "summarize findings")
        self.cli("report", str(local), "DONE", "bad", "--file", self.file, refused=True)
        reply = self.cli("report", str(task), "DONE", "done", "--file", self.file)
        self.assertEqual(reply, dict(stored=dict(task=task, state="DONE"), tasks=[]))
        self.assertEqual(self.task(task)["state"], "DONE")
        self.assertEqual(self.task(local)["state"], "RUNNING")
        self.assertEqual(self.task(job)["state"], "READY")
        self.assertFalse(list(self.root.rglob("*.db")))
        self.assertNotIn(self.team, (self.root / "journal.json").read_text())

    def test_chat_and_inbox_are_member_scoped(self):
        self.start()
        with eng.data() as db:
            dm = chat.run(db, self.cfg, "lead", "dm", target="ada", body="hello")
            other = chat.run(db, self.cfg, "lead", "dm", target="ben", body="private")
        self.receive("inbox")
        self.assertEqual(self.cli("inbox")["conversations"][0]["id"], dm["id"])
        self.cli("chat", "read", other["id"], refused=True)
        self.cli("chat", "send", dm["id"], "spoof", "--from", "ben", refused=True)
        read = self.cli("chat", "read", dm["id"])
        self.assertEqual(read["messages"][0]["body"], "hello")
        self.cli("chat", "ack", dm["id"], "--through", str(dm["message_id"]))
        self.cli("chat", "send", dm["id"], "received")
        with eng.data() as db:
            last = chat.run(db, self.cfg, "lead", "read", ref=dm["id"])["messages"][-1]
        self.assertEqual((last["sender"], last["body"]), ("ada", "received"))

    def test_command_warning_is_scoped_and_rechecked_before_remote_queueing(self):
        bindings = self.cfg["remotes"]
        handoff = SimpleNamespace(team=eng.team)
        inbox = remote_members.operations(bindings, handoff, None)["inbox"]
        alert = {"key": "private session details", "text": "Still waiting", "task": 5}
        with patch.object(task_activity, "shell_alert", return_value=alert, create=True), \
                patch.object(remote_members, "readings", return_value={"ada": {"state": "idle", "session": "first", "epoch": 1}}), \
                patch.object(remote_members, "submit", return_value=14) as submit, \
                patch.object(remote_members, "outcome", return_value=("delivered", "confirmed")):
            with eng.data() as db:
                result = json.loads(inbox(db, "ada", {}, "request"))
                self.assertEqual(result, {"conversations": [], "invites": [],
                                          "command_warning": {"task": 5, "text": "Still waiting"}})
                self.no("remote binding changed", inbox, db, "ben", {}, "request")
                stale = member_inbox.token(db, "ada", time.time())
            alert["key"] = "other command"
            self.assertEqual(remote_members.deliver(eng.data, eng.team, bindings, "ada", "inbox", "first", stale, epoch=1),
                             (False, "inbox changed"))
            submit.assert_not_called()
            with eng.data() as db:
                token = member_inbox.token(db, "ada", time.time())
            self.assertTrue(remote_members.deliver(eng.data, eng.team, bindings, "ada", "inbox", "first", token, epoch=1)[0])
            self.assertEqual(submit.call_args.args[2:5], ("ada", "inbox", {}))

    def test_stale_binding_claim_and_permissions_cannot_queue_a_wake(self):
        self.start()
        bindings = self.cfg["remotes"]
        session = self.status()["session"]
        self.assertFalse(remote_members.deliver(eng.data, eng.team, bindings, "ada", "next", "changed")[0])
        self.assertFalse(remote_members.deliver(eng.data, eng.team, bindings, "ada", "clear", session)[0])
        with eng.data() as db:
            self.assertFalse(remote_hub.load(db)["actions"])
            no = remote_hub.submit(db, bindings, "ada", "next", {}, time.time())
            value(db, "mode", "dry")
            remote_members.cancel_withdrawn(db, self.cfg)
            self.assertEqual(remote_hub.outcome(db, "ada", no, time.time()), ("refused", "permission withdrawn"))
        self.assertFalse(remote_members.deliver(eng.data, eng.team, bindings, "ada", "next", session)[0])
        with eng.data() as db:
            changed = eng.team()
            changed["remotes"]["box"]["host"] = "changed"
            eng.write(changed)
        self.assertNotEqual(self.central.wait(timeout=5), 0)
        self.assertEqual(self.status()["presence"], "offline")

    def test_replaced_session_has_no_claim_or_delivery(self):
        self.start()
        old = json.loads(self.registration.read_text())
        self.registration.write_text(json.dumps(dict(old, sessionId="other")))
        self.cli("next", refused=True)
        with patch.dict(os.environ, HOME=str(self.root)):
            driver = remote_session.Session(self.worker, "ada", os.getpid(), "first")
            self.no("unavailable", driver.look)
            self.assertEqual(driver.act("next", {"text": "sample"}), "unsupported action")
            self.registration.write_text(json.dumps(old))
            self.assertEqual(driver.look()["state"], "idle")
            self.registration.write_text(json.dumps(dict(old, procStart="later")))
            self.no("changed", driver.look)
            self.registration.write_text(json.dumps(dict(old, status="busy")))
            self.assertEqual(driver.look()["state"], "busy")
            self.assertEqual(driver.act("next", {}), "session changed before delivery")

    def test_validated_report_text_and_answers_never_use_a_central_path(self):
        self.start()
        task = self.add("example", only=["ada"])
        self.cli("next")
        self.cli("report", str(task), "INVALID", "bad", "--file", self.file, refused=True)
        self.assertFalse(list(Path(self.team).glob("report-*.md")))
        self.cli("report", str(task), "QUESTION", "which one?")
        eng.answer("lead", task, "use sample")
        self.assertEqual(self.cli("next")["tasks"][0]["answers"], ["use sample"])
        self.cli("report", str(task), "DONE", "ok", "--file", self.file)
        report, = Path(self.team).glob("report-*.md")
        self.assertEqual(report.read_text(), Path(self.file).read_text())
        self.assertNotIn(str(report), (self.worker / "answer.json").read_text())
