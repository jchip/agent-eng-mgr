"""Keep gRPC out of the process that starts terminal probes: a fork beside its threads can crash on macOS.

The connector starts this module once per connection. The child only carries JSON lines between its pipes and the gRPC
stream, and starts nothing itself. The gateway's messages are objects, so the child's own lines are lists:
["ready"] when the stream is open, and ["end", fatal, why] as the last one."""
from functools import partial
from importlib.util import find_spec
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

from agents import gateway_rpc, remote_grpc, remote_ssh, remote_transport
from agents.remote_connector import Stream
from domain import remote
from domain.errors import No, ValidationError

START = 60          # seconds for the packages, the discovery and the TLS check
SEND = 2            # seconds without room in the pipe
SIZE = struct.Struct("!I")


class _Wire(Stream):
    """The connector's end. No write can block for ever, and a message after the end is lost as on any connection."""

    def __init__(self, source, sink):
        super().__init__(source, sink)
        os.set_blocking(sink, False)
        self.ready, self.end = False, None

    def write(self, data):
        end = time.monotonic() + SEND
        while data:
            remote_transport.check()
            if not select.select([], [self.sink], [], max(0, end - time.monotonic()))[1]:
                raise remote_grpc.Unavailable("the gRPC connection stopped accepting messages")
            try:
                data = data[os.write(self.sink, data):]
            except BlockingIOError:
                time.sleep(.01)
            except BrokenPipeError:
                return

    def send(self, message):
        data = json.dumps(message).encode() + b"\n"
        if len(data) > remote.LIMIT:
            raise ValidationError("the message is too long")
        self.write(data)

    def read(self, wait):
        if self.end:
            return None
        found = super().read(wait)
        for line in found or ():
            if line == ["ready"]:
                self.ready = True
            elif isinstance(line, list):
                self.end = line
        return found and [line for line in found if isinstance(line, dict)]


def _once(secret, talk):
    """One connection in one child. Returns (whether central welcomed us, why it ended)."""
    welcomed, why, began = [], None, time.monotonic()

    def deadline():
        if not welcomed and time.monotonic() - began > remote_grpc.WELCOME:
            raise remote_grpc.Unavailable("no answer from the central team")

    with subprocess.Popen([sys.executable, "-m", "agents.remote_grpc_pipe"], cwd=Path(__file__).resolve().parents[1],
                          stderr=subprocess.DEVNULL if remote_transport.current.get() else None,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True) as child:
        wire = _Wire(child.stdout.fileno(), child.stdin.fileno())
        try:
            wire.write(SIZE.pack(len(secret)) + secret)
            while not wire.ready and wire.read(.1) is not None:
                remote_transport.check()
                if time.monotonic() - began > START:
                    raise remote_grpc.Unavailable("the gateway did not answer in time")
            if wire.ready:
                began = time.monotonic()
                talk(wire, lambda: welcomed.append(True), deadline)
        except remote_grpc.Unavailable as error:
            why = str(error)
        finally:
            remote_ssh._end(child)
    if wire.end:
        _, fatal, told = wire.end
        if fatal:
            raise No(told)
        why = why or told
    elif child.returncode:
        why = why or f"the gRPC process ended with {child.returncode}"
    return bool(welcomed), why or "the connection ended"


def dialer(root, cfg):
    """Everything that can be checked here is checked before the first child. The credential goes through its pipe."""
    try:
        found = find_spec("grpc") and find_spec("google.protobuf")
    except (ImportError, ValueError):
        found = None
    if not found:
        raise No("gRPC needs grpcio and protobuf from requirements-grpc.txt in this Python environment")
    ca = remote_grpc._ca(cfg)
    remote_grpc._tls(ca)
    secret = json.dumps(dict(url=cfg["url"], ca=ca.decode("ascii"), token=remote_grpc._bearer(root / remote_grpc.TOKEN))).encode()

    def dial(talk, wait):
        remote_transport.retry(cfg["connector"], partial(_once, secret, talk), wait)

    return dial


class _Pump:
    """The child's talk. The gateway's messages have their own thread, so a slow reader never stops the other way."""

    def __init__(self, out):
        self.out, self.lock, self.over, self.failure, self.orphan = out, Lock(), Event(), None, False

    def tell(self, line):
        data = json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode(errors="surrogatepass") + b"\n"
        with self.lock:
            while data:
                data = data[os.write(self.out, data):]

    def receive(self, stream):
        try:
            while not self.over.is_set() and (messages := stream.read(.5)) is not None:
                for message in messages:
                    self.tell(message)
        except Exception as error:      # talk() raises it again on the main thread
            self.failure = error
        self.over.set()

    def talk(self, stream, _welcomed, _deadline):
        self.tell(["ready"])
        receiver = Thread(target=self.receive, args=(stream,), daemon=True)
        receiver.start()
        wire = Stream(0, None)
        try:
            while not self.over.is_set():
                messages = wire.read(.1)
                if messages is None:
                    self.orphan = True
                    return
                for message in messages:
                    stream.send(message)
        except remote_grpc.Unavailable:
            if not self.failure:        # the gateway's own answer says more
                raise
        finally:
            self.over.set()
        if self.failure:
            raise self.failure


def _exactly(size):
    data = b""
    while len(data) < size:
        more = os.read(0, size - len(data))
        if not more:
            raise SystemExit(0)         # the connector is gone
        data += more
    return data


def _child():
    out = os.dup(1)
    os.dup2(2, 1)                       # nothing that a library prints can get between the messages
    secret = json.loads(_exactly(*SIZE.unpack(_exactly(SIZE.size))))
    pump = _Pump(out)
    try:
        grpc, message, _ = gateway_rpc._load()
        _, why = remote_grpc._once(grpc, gateway_rpc, message.DecodeError, urlsplit(secret["url"]), secret["ca"].encode("ascii"),
                                   secret["token"], pump.talk)
        end = ["end", False, why]
    except No as error:
        end = ["end", True, str(error)]
    except BrokenPipeError:
        return
    if not pump.orphan:
        pump.tell(end)


if __name__ == "__main__":
    _child()
