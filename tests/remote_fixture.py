"""Both ends of a private test connection. The connector starts the central end as its child, as `ssh HOST` would.

serve NAME TEAM | connect CENTRAL FOLDER MEMBER... | state TEAM MEMBER | send TEAM MEMBER"""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from domain import remote
from domain.errors import No

ALL = sorted(remote.ACTIONS)


class StandIn:
    """A prestarted assistant that is only files. It works alone: next, then a report."""

    def __init__(self, folder, who, actions=ALL):
        self.folder, self.who, self.actions, self.todo = Path(folder), who, actions, []

    def file(self, name): return self.folder / f"{self.who}.{name}"
    def text(self, name, default=""): return self.file(name).read_text().strip() if self.file(name).exists() else default

    def add(self, name, line):
        with open(self.file(name), "a") as f:
            f.write(line + "\n")

    def look(self):
        return dict(state=self.text("state", "idle"), session=self.text("session", "/home/sample/first"), used=1000, quota=90.0, model="sample")

    def act(self, action, args):
        how = self.text("how")
        if how == "draft":
            return "it has unsent text"
        self.add("got", action)
        if how == "crash":
            os._exit(9)
        while how == "slow" and not self.file("go").exists():
            time.sleep(.02)
        if how == "unclear":
            return None
        if action == "next":
            self.todo.append(("next", {}))
        return True

    def reply(self, ok, text):
        self.add("replies", json.dumps([ok, text]))
        if ok and (task := re.search(r"YOUR TASK\nTask (\d+) ", text)):
            self.todo.append(("report", dict(task=int(task[1]), state="DONE", line=f"done by {self.who}", text="a remote report\n")))


def bindings(team):
    return json.loads(Path(team, "remote.json").read_text())


def operations(team):
    """What a remote member may ask of the central store. The member comes from the checked request."""
    import eng
    from engine import chat

    def joined(tool, db):
        """The same operation in the open transaction of the request."""
        return replace(tool, data=lambda: nullcontext(db))

    def report(db, who, a, no):
        file = ""
        if a.get("text"):
            file = Path(team, "reports", f"remote-{who}-{a['task']}-{no}.md")
            file.parent.mkdir(exist_ok=True)
            file.write_text(a["text"])
        return joined(eng._work_reports, db).report(who, a["task"], a["state"], a["line"], str(file))

    def talk(op, **names):
        def run(db, who, a, no):
            return json.dumps(chat.run(db, eng.team(), who, op, **{names.get(k, k): v for k, v in a.items()}))
        return run
    return {"next": lambda db, who, a, no: joined(eng._handoff, db).next_task(who, a.get("task")), "report": report, "chat-read": talk("read", chat="ref"),
            "chat-send": talk("send", chat="ref"), "chat-ack": talk("ack", chat="ref")}


def portable(team):
    program = str(Path(__file__).resolve().parents[1] / "eng" / "eng.py")

    def clean(text):
        text = text.replace(f"python3 {program}", "aem")
        for folder in (os.path.realpath(team), str(team)):      # the longer spelling first
            text = text.replace(f" --dir {folder}", "").replace(folder, "(central)")
        return text
    return clean


def serve(name, team):
    import eng
    from agents.remote_connector import Stream
    from engine.remote_hub import Link
    stream = Stream(0, os.dup(1))
    os.dup2(2, 1)           # nothing else may write into the connection
    try:
        link = Link(name, bindings(team), eng.data, operations(team), stream.send, portable(team))
        while (messages := stream.read(.05)) is not None:
            for message in messages:
                link.receive(message)
            link.poll()
        link.close()
    except (No, ValueError) as error:
        stream.send(dict(type="refuse", reason=str(error)))


def connect(central, folder, *members):
    from agents.remote_connector import Connector, Stream
    drivers = {who: StandIn(folder, who) for who in members}
    connector = Connector(Path(folder, "journal.json"), drivers)
    tokens = {who: token for token, who in connector.workers.items()}
    while True:
        end = subprocess.Popen([central], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        stream = Stream(end.stdout.fileno(), end.stdin.fileno())
        try:
            connector.connect(stream.send)
            while (messages := stream.read(.05)) is not None:
                for message in messages:
                    connector.receive(message)
                connector.beat()
                for who, driver in drivers.items():
                    while driver.todo:
                        connector.ask(tokens[who], *driver.todo.pop(0))
        except BrokenPipeError:
            pass
        finally:
            end.kill()
            end.wait()
            end.stdout.close()
            try:
                end.stdin.close()
            except BrokenPipeError:
                pass
        time.sleep(.2)


def state(team, who):
    import eng
    from engine import remote_hub
    with eng.data() as db:
        print(remote_hub.state_line(db, who, time.time()))


def send(team, who):
    """The member's send command. 0: delivered. 2: surely not. 3: unclear, so it must not be sent again."""
    import eng
    from engine import remote_hub
    try:
        name, args = remote.action_of(sys.stdin.read(), who)
        with eng.data() as db:
            no = remote_hub.submit(db, bindings(team), who, name, args, time.time())
        end, result = time.monotonic() + float(os.environ.get("REMOTE_WAIT", remote_hub.WAIT)), None
        while not result:
            late = time.monotonic() > end
            with eng.data() as db:
                result = remote_hub.outcome(db, who, no, time.time(), give_up=late)
            time.sleep(.05)
    except (No, ValueError) as error:
        result = remote.REFUSED, str(error)
    print(" ".join(result))
    sys.exit({remote.DELIVERED: 0, remote.REFUSED: 2}.get(result[0], 3))


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode in ("serve", "state", "send"):
        os.environ["ENG_DIR"] = args[-1] if mode == "serve" else args[0]
    dict(serve=serve, connect=connect, state=state, send=send)[mode](*args)
