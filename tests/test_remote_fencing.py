"""What a new connection, a new process or a lost file can and can't prove about an action or a request."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import remote_fixture as fixture
from test_eng import eng
from agents import remote_session
from agents.remote_connector import Connector
from domain import remote
from engine import remote_hub
from store.db import note
from store.state import value
import test_remote


class Actions(test_remote.Ends):
    def on_the_way(self):
        """An action that central sent and that sits in the old connection."""
        no = self.submit()
        self.hub.poll()
        return no, self.down.pop(0)

    def copy(self):
        """A copied folder, as a cloned machine has it. No lock can see that."""
        far = Path(self.dir, "copy")
        shutil.copytree(self.far, far)
        other = Connector(far / "journal.json", self.drivers)
        self.addCleanup(other.close)
        return other

    def test_a_refused_action_can_not_be_typed_when_it_arrives_late(self):
        no, late = self.on_the_way()
        self.join()
        self.assertEqual(self.result(no), ("refused", "it never arrived"))
        self.connector.receive(late)
        self.start()                                        # also not after a restart
        self.connector.receive(late)
        self.pump()
        self.assertEqual((self.result(no)[0], self.got()), ("refused", []))

    def test_the_mark_is_on_disk_before_the_answer(self):
        no, late = self.on_the_way()
        self.down, self.up = [], []
        self.hub = self.link(send=self.down.append)
        self.connector.connect(self.up.append)
        while self.up:
            self.hub.receive(self.up.pop(0))
        with patch.object(self.connector, "_save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            while self.down:
                self.connector.receive(self.down.pop(0))
        self.assertEqual((self.up, self.result(no)), ([], None))

    def test_another_process_does_not_know_what_the_first_one_may_still_type(self):
        no, late = self.on_the_way()
        old, old.send = self.connector, lambda message: None
        self.connector = self.copy()
        self.join()
        self.assertEqual(self.result(no), ("uncertain", "an earlier start of the connector may have got it"))
        old.receive(late)
        self.addCleanup(old.close)
        self.assertEqual((self.result(no)[0], self.got()), ("uncertain", ["next"]))

    def test_after_a_restart_the_journal_still_counts_but_a_gap_does_not(self):
        done, late = self.on_the_way()
        self.connector.receive(late)
        self.up.clear()
        self.start()
        self.assertEqual(self.result(done)[0], "delivered")
        lost, _ = self.on_the_way()
        self.start()
        self.assertEqual((self.result(lost)[0], self.got()), ("uncertain", ["next"]))

    def test_old_actions_are_not_typed_again_however_many_came_since(self):
        _, first = self.on_the_way()
        self.connector.receive(first)
        self.pump()
        for _ in range(remote_hub.KEEP + 5):
            self.submit()
            self.round()
        count = len(self.got())
        self.assertEqual(count, remote_hub.KEEP + 6)
        self.connector.receive(first)
        self.assertEqual(self.up[-1]["result"], "uncertain")
        self.start()
        self.connector.receive(first)
        self.pump()
        self.assertEqual(len(self.got()), count)

    def test_a_query_that_is_too_old_for_the_journal_is_uncertain(self):
        no, late = self.on_the_way()
        self.connector.receive(late)
        self.connector.journal["members"]["ada"]["actions"].clear()
        self.up.clear()
        self.join()
        self.assertEqual(self.result(no), ("uncertain", "too old for the journal"))

    def test_nothing_is_typed_if_the_journal_can_not_be_written(self):
        _, action = self.on_the_way()
        with patch("agents.remote_connector.os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.connector.receive(action)
        self.assertEqual(self.got(), [])

    def test_a_journal_that_vanished_or_was_replaced_stops_its_connector(self):
        for name, change in (("journal.json", Path.unlink), ("journal.lock", Path.unlink),
                             ("journal.json", lambda file: file.with_suffix(".tmp").write_text("{}") and file.with_suffix(".tmp").replace(file))):
            with self.subTest(name=name):
                no, action = self.on_the_way()
                change(self.far / name)
                self.no("moved, replaced or closed", self.connector.receive, action)
                self.assertEqual(self.got(), [])
                (self.far / "journal.json").unlink(missing_ok=True)
                self.start()
                self.assertEqual(self.result(no)[0], "uncertain")

    def test_a_damaged_journal_is_no_reason_to_start_a_new_one(self):
        self.connector.close()
        (self.far / "journal.json").write_text("{")
        for _ in range(2):
            self.no("cannot read the journal", Connector, self.far / "journal.json", self.drivers)
        self.assertEqual((self.far / "journal.json").read_text(), "{")

    def test_second_connector_cannot_bind_or_change_local_team_files(self):
        self.far.chmod(0o700)
        with patch.object(Path, "home", return_value=self.far), patch.object(remote_session, "bound", Mock()) as bind:
            self.no("another connector uses this journal", remote_session.connect, None)
        bind.assert_not_called()

    def test_one_live_connector_per_journal(self):
        self.no("another connector uses this journal", Connector, self.far / "journal.json", self.drivers)
        code = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom agents.remote_connector import Connector\n"
                "held = Connector(sys.argv[2], {}); print('mine', flush=True); sys.stdin.read()")
        command = [sys.executable, "-c", code, str(Path(eng.__file__).parent), str(self.far / "journal.json")]
        self.assertIn("another connector uses", subprocess.run(command, input="", capture_output=True, text=True, timeout=20).stderr)
        self.connector.close()
        other = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(other.stdin.close)
        self.addCleanup(other.stdout.close)
        self.assertEqual(other.stdout.readline(), "mine\n")
        self.no("another connector uses this journal", Connector, self.far / "journal.json", self.drivers)
        other.kill()                                        # the lock ends with the process, however it ended
        other.wait(timeout=5)
        self.start()

    def hello(self, connector):
        up = []
        connector.connect(up.append)
        return up[0]

    def test_an_older_connection_or_connector_never_comes_back(self):
        early = self.hello(self.connector)                  # it hung on its way
        self.join()
        self.no("a newer connector used this journal", self.link().receive, early)
        first, second = self.copy(), self.connector
        self.no("a newer connector used this journal", self.link().receive, self.hello(self.connector) | dict(run="1" * 32))
        self.link().receive(self.hello(first))
        self.no("a newer connector used this journal", self.link().receive, self.hello(second))
        fresh = Connector(Path(self.dir, "fresh.json"), self.drivers)
        self.addCleanup(fresh.close)
        self.link().receive(self.hello(fresh))
        self.no("journal was replaced", self.link().receive, self.hello(first))
        self.link().receive(self.hello(fresh))
        with eng.data() as db:
            self.assertEqual(remote_hub.load(db)["links"]["box-b"]["journal"], fresh.journal["id"])

    def test_a_member_that_moved_is_closed_to_its_old_connector(self):
        no, late = self.on_the_way()
        moved = deepcopy(test_remote.BOUND)
        moved["box-c"]["members"]["ada"] = moved["box-b"]["members"].pop("ada")
        other = Connector(Path(self.dir, "other.json"), {"ada": self.drivers["ada"]})
        self.addCleanup(other.close)
        link = self.link("box-c", bindings=moved)
        link.receive(self.hello(other))
        self.assertEqual(self.result(no)[0], "uncertain")
        for message in (dict(type="status", who="ada", state="idle", session="x"), dict(type="outcome", id=no, who="ada", result="delivered"),
                        dict(type="request", id="1" * 32, who="ada", n=1, op="next", args={})):
            self.no("not on this connection", self.hub.receive, message)
        self.assertEqual((self.result(no)[0], self.calls), ("uncertain", []))

    def test_central_from_an_older_copy_still_reaches_its_members(self):
        for _ in range(3):
            self.submit()
            self.round()
        with eng.data() as db:
            value(db, remote_hub.KEY, {})
        self.join()
        no = self.submit()
        self.round()
        self.assertEqual((self.result(no)[0], len(self.got())), ("delivered", 4))


class Requests(test_remote.Ends):
    """The operation writes into the real store, so that only a commit counts."""

    def ask(self, db, who, args, no):
        note(db, who, None, "done " + args.get("body", ""))
        return "answer"

    def done(self):
        with eng.data() as db:
            return eng.col(db, "SELECT act FROM log WHERE act LIKE 'done %' ORDER BY id")

    def say(self, text):
        return self.connector.ask(self.token(), "chat-send", dict(chat="d1", body=text))

    def replies(self):
        return [json.loads(line) for line in self.drivers["ada"].text("replies").splitlines()]

    def test_a_request_survives_both_ends(self):
        self.say("before central got it")
        self.up.clear()
        self.start()
        self.say("before the answer arrived")
        self.hub.receive(self.up.pop(0))
        self.down.clear()
        self.start()
        self.assertEqual(self.done(), ["done before central got it", "done before the answer arrived"])
        self.assertEqual(self.replies(), [[True, "answer"]] * 2)
        self.start()
        self.assertEqual((len(self.done()), len(self.replies())), (2, 2))

    def test_central_dies_before_or_after_its_commit(self):
        self.say("x")
        with patch.dict(self.hub.operations, {"chat-send": lambda *a: (self.ask(*a), sys.exit())}), self.assertRaises(SystemExit):
            self.hub.receive(self.up.pop(0))
        self.assertEqual(self.done(), [])                   # nothing is half done
        self.join()
        self.say("y")
        with patch.object(self.hub, "send", side_effect=BrokenPipeError), self.assertRaises(BrokenPipeError):
            self.hub.receive(self.up.pop(0))
        self.join()
        self.assertEqual((self.done(), self.replies()), (["done x", "done y"], [[True, "answer"]] * 2))

    def test_an_old_request_never_runs_again_and_says_that_nobody_knows(self):
        self.say("first")
        first = self.up[0]
        self.pump()
        self.hub.receive(first)
        self.assertEqual((self.down.pop()["text"], len(self.done())), ("answer", 1))
        for i in range(remote_hub.KEEP + 5):
            self.say(str(i))
            self.pump()
        self.hub.receive(first)
        self.assertEqual((len(self.done()), self.down[-1]["ok"], self.down[-1]["unknown"]), (remote_hub.KEEP + 6, False, True))
        self.connector._of("ada")["open"].append(first)
        self.pump()
        self.assertIsNone(self.replies()[-1][0])            # not a failure

    def test_a_replaced_connection_can_not_run_a_request(self):
        self.say("x")
        late, old = self.up.pop(0), self.hub
        self.join()
        self.no("took over", old.receive, late)
        self.assertEqual(self.done(), ["done x"])

    def test_a_refused_or_failed_request_leaves_nothing_and_blocks_nothing(self):
        for error, told in ((eng.No("not yours"), "not yours"), (KeyError("task"), "failed: KeyError")):
            def refuse(*a):
                self.ask(*a)
                raise error
            with patch.dict(self.hub.operations, {"chat-send": refuse}):
                self.say("x")
                self.pump()
            self.assertEqual((self.done(), self.replies()[-1]), ([], [False, told]))
        self.say("y")
        self.pump()
        self.assertEqual(self.done(), ["done y"])

    def test_an_operation_that_commits_by_itself_is_not_called_failed(self):
        def commits(db, *a):
            self.ask(db, *a)
            db.execute("COMMIT")
        self.say("x")
        with patch.dict(self.hub.operations, {"chat-send": commits}), self.assertRaises(Exception) as raised:
            self.hub.receive(self.up.pop(0))
        self.assertIn("savepoint", str(raised.exception))
        self.assertEqual(self.down, [])

    def test_a_long_answer_or_request_does_not_block_the_connection(self):
        with patch.dict(self.hub.operations, {"chat-send": lambda *a: "x" * remote.LIMIT}):
            self.say("x")
            self.pump()
        self.assertEqual(self.replies()[-1], [True, "done, but the answer is too long for one message"])
        self.no("too long", self.say, "x" * remote.LIMIT)
        self.assertEqual(self.connector._of("ada")["open"], [])

    def test_a_request_without_a_connection_waits_for_the_next_one(self):
        def gone(message):
            raise BrokenPipeError
        self.connector.send = gone
        self.say("x")
        self.join()
        self.assertEqual(self.done(), ["done x"])


class RealStore(test_remote.Ends):
    def test_a_report_and_a_chat_message_are_stored_once_across_restarts(self):
        no, other = self.add(only=["ada"]), self.add(only=["ada"])
        self.gets("ada", no)
        from engine import remote_members
        cfg = eng.team()
        cfg["members"]["ada"].pop("pane")
        cfg["remotes"] = {"box-b": dict(host="second", members={"ada": ["next"]})}
        eng.write(cfg)
        operations = remote_members.operations(cfg["remotes"], eng._handoff, eng._work_reports)
        for op, args in (("report", dict(task=no, state="DONE", line="x", text="remote")), ("chat-send", dict(chat="ben", body="hello"))):
            if op == "chat-send":
                with eng.data() as db:
                    from engine import chat
                    chat.run(db, eng.team(), "ada", "dm", target="ben", body="first")
                    args["chat"] = eng.col(db, "SELECT 'd' || id FROM chat")[0]
            self.connector.ask(self.token(), op, args)
            for lose in (True, True, False):
                self.hub.operations = operations
                if lose:
                    while self.up:
                        self.hub.receive(self.up.pop(0))
                    self.start_with(operations)
            self.pump()
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT count(*) FROM report WHERE task=?", no), [1])
            self.assertEqual(eng.col(db, "SELECT count(*) FROM chat_message"), [2])
        self.assertEqual((self.task(no)["state"], self.task(other)["state"]), ("DONE", "RUNNING"))
        self.assertTrue(all(json.loads(line)[0] for line in self.drivers["ada"].text("replies").splitlines()))

    def start_with(self, operations):
        """A new connector process whose messages only wait."""
        self.connector.close()
        self.connector = Connector(self.far / "journal.json", self.drivers)
        self.down, self.up = [], []
        self.hub = self.link(send=self.down.append)
        self.hub.operations = operations
        self.connector.connect(self.up.append)


class Processes(test_remote.Processes):
    def test_a_second_connector_process_stops_and_the_first_goes_on(self):
        env = dict(PATH="/usr/bin:/bin", HOME=str(self.far))
        second = subprocess.run([sys.executable, fixture.__file__, "connect", str(self.central), str(self.far), "ada", "ben"],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("another connector uses this journal", second.stderr)
        sending, line = self.send()
        self.assertEqual((sending.communicate(line, timeout=12)[0].strip(), self.got()), ("delivered", ["next"]))


for name in dir(test_remote.Processes):
    if name.startswith("test_"):
        setattr(Processes, name, None)

if __name__ == "__main__":
    unittest.main()
