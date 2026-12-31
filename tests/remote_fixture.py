"""Both ends of a private test connection. The connector starts the central end as its child, as `ssh HOST` would.

serve NAME TEAM | connect CENTRAL FOLDER MEMBER... | state TEAM MEMBER | send TEAM MEMBER"""
import json
import os
from pathlib import Path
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
        if ok and text.startswith("{") and (tasks := json.loads(text).get("tasks")):
            self.todo.append(("report", dict(task=tasks[0]["id"], state="DONE", line=f"done by {self.who}", text="a remote report\n")))


def bindings(team):
    import eng
    return eng.team()["remotes"]


def serve(name, team):
    import eng
    from agents.remote_connector import Stream
    from engine.remote_hub import Link
    from engine.remote_members import operations
    stream = Stream(0, os.dup(1))
    os.dup2(2, 1)           # nothing else may write into the connection
    try:
        link = Link(name, bindings(team), eng.data, operations(bindings(team), eng._handoff, eng._work_reports), stream.send)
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
