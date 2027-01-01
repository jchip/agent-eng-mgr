"""Carry a connector's JSON lines over one TLS gRPC stream. Loads grpcio and protobuf only when they are used."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from threading import Thread

from domain.errors import No
from domain.remote import LIMIT

RPC_PATH = "/aem.v1.Adapter/Connect"
MAX = LIMIT - 1         # one JSON object without its newline
CALLS = 64
GRACE = 3               # seconds for each step of ending a child
OPTIONS = {"grpc.so_reuseport": 0,      # a second server must not share the port
           "grpc.max_receive_message_length": LIMIT + 16, "grpc.max_send_message_length": LIMIT + 16,
           "grpc.max_metadata_size": 16384, "grpc.server_handshake_timeout_ms": 10000,
           "grpc.keepalive_time_ms": 15000, "grpc.keepalive_timeout_ms": 15000,     # finds a dead peer
           "grpc.http2.max_pings_without_data": 0, "grpc.http2.min_ping_interval_without_data_ms": 10000}


def _load():
    os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "0")      # children only exec, so grpc must not pause for a fork
    os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
    try:
        import grpc
        from google.protobuf import message, wrappers_pb2
    except ImportError:
        raise No("gRPC needs the optional packages grpcio and protobuf") from None
    return grpc, message, wrappers_pb2


def _constant(_name):
    raise ValueError


def _checked(line):
    try:
        if len(line) <= MAX and line[:1] == b"{" and not {10, 13} & set(line):
            json.loads(line.decode(), parse_constant=_constant)
            return line
    except (ValueError, RecursionError):
        pass
    raise ValueError("expected one JSON object on one line")


def encode(line):
    """One JSON object without a newline, as a serialized BytesValue."""
    return _load()[2].BytesValue(value=_checked(line)).SerializeToString()


def decode(frame):
    _, message, wrappers = _load()
    try:
        value = wrappers.BytesValue.FromString(frame)
    except message.DecodeError:
        raise ValueError("expected a BytesValue") from None
    value.DiscardUnknownFields()
    if value.ByteSize() != len(frame):
        raise ValueError("expected only a BytesValue")
    return _checked(value.value)


def _command(name, team):
    return [sys.executable, "-E", "-s", str(Path(__file__).resolve().parents[1] / "eng.py"), "remote-serve", name, "--dir", team]


def _bearer(metadata):
    found = [value.partition(" ") for key, value in metadata or () if key == "authorization"]
    return found[0][2] if len(found) == 1 and found[0][0].lower() == "bearer" else ""


async def _feed(context, stdin, eof):
    """Peer to child. A child that is gone ends the other direction too."""
    try:
        while (frame := await context.read()) is not eof:
            stdin.write(decode(frame) + b"\n")
            await stdin.drain()
        stdin.close()
    except OSError:
        pass


async def _tell(stdout, context):
    while line := await stdout.readline():
        await context.write(encode(line[:-1]))      # a line that was cut off is no object


async def _end(child):
    child.stdin.close()
    for stop in (lambda: None, child.terminate, child.kill):
        if child.returncode is None:
            stop()
        try:
            return await asyncio.wait_for(child.wait(), GRACE)
        except asyncio.TimeoutError:
            continue


async def _relay(grpc, argv, context, stopped):
    """Run one child until either side ends. It is always reaped on return."""
    code = grpc.StatusCode
    try:
        child = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=LIMIT, start_new_session=True, env={"HOME": str(Path.home()), "PATH": os.environ.get("PATH", os.defpath)})
    except OSError:
        return code.UNAVAILABLE
    feed = asyncio.ensure_future(_feed(context, child.stdin, grpc.aio.EOF))
    tell = asyncio.ensure_future(_tell(child.stdout, context))
    try:
        await asyncio.wait({feed, tell, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if feed.done() and not feed.exception():        # no more input, so the child should end
            await asyncio.wait({tell, stopped}, timeout=GRACE, return_when=asyncio.FIRST_COMPLETED)
        if stopped.done():
            return code.CANCELLED
        if feed.done() and feed.exception():
            return code.INVALID_ARGUMENT if isinstance(feed.exception(), ValueError) else code.CANCELLED
        if not tell.done():
            return code.UNAVAILABLE
        if tell.exception():
            return code.INTERNAL if isinstance(tell.exception(), ValueError) else code.CANCELLED
        return code.UNAVAILABLE if await _end(child) else code.OK
    finally:
        feed.cancel()
        tell.cancel()
        await asyncio.gather(feed, tell, return_exceptions=True)
        await _end(child)
        await asyncio.gather(asyncio.wait_for(child.stdin.wait_closed(), GRACE), return_exceptions=True)


async def _session(grpc, access, team, context, stopped):
    loop = asyncio.get_running_loop()
    try:
        token = _bearer(context.invocation_metadata())
        if not token:
            raise PermissionError
        with access.claim(token, lambda: loop.call_soon_threadsafe(_stop, stopped)) as name:
            return await _relay(grpc, _command(name, team), context, stopped)
    except PermissionError:
        return grpc.StatusCode.UNAUTHENTICATED
    except ConnectionError:
        return grpc.StatusCode.UNAVAILABLE
    except Exception:       # details stay here
        return grpc.StatusCode.INTERNAL


def _stop(stopped):
    if not stopped.done():
        stopped.set_result(None)


def _handler(grpc, access, team, jobs):
    async def connect(_requests, context):
        """The job outlives a cancelled call: its claim ends only after its child."""
        if len(jobs) >= CALLS:      # grpc's own limit would tell the connector to stop for good
            await context.abort(grpc.StatusCode.UNAVAILABLE, "busy")
        stopped = asyncio.get_running_loop().create_future()
        job = asyncio.ensure_future(_session(grpc, access, team, context, stopped))
        jobs.add(job)
        job.add_done_callback(jobs.discard)
        try:
            code = await asyncio.shield(job)
        except asyncio.CancelledError:
            _stop(stopped)
            raise
        if code is not grpc.StatusCode.OK:
            await context.abort(code, code.name.lower().replace("_", " "))
    return connect


async def _start(grpc, config, access, jobs):
    service, method = RPC_PATH.strip("/").split("/")
    server = grpc.aio.server(options=list(OPTIONS.items()))
    handler = grpc.stream_stream_rpc_method_handler(_handler(grpc, access, config["team"], jobs))
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(service, {method: handler}),))
    pair = Path(config["key"]).read_bytes(), Path(config["cert"]).read_bytes()
    address = f"{config['listen'].rpartition(':')[0]}:{config['grpc_port']}"
    if not server.add_secure_port(address, grpc.ssl_server_credentials([pair])):
        raise OSError
    await server.start()
    return server


async def _finish(server, jobs):
    await server.stop(None)     # cancels every call
    if jobs:
        await asyncio.wait(set(jobs), timeout=4 * GRACE)


@contextmanager
def serve(config, access):
    """Serve authorized connectors on grpc_port until the block ends. Every child has ended then."""
    grpc = _load()[0]
    import grpc.aio
    loop, jobs = asyncio.new_event_loop(), set()
    thread = Thread(target=loop.run_forever, name="gateway-rpc", daemon=True)
    thread.start()
    def call(work):
        return asyncio.run_coroutine_threadsafe(work, loop).result(6 * GRACE)
    try:
        try:
            server = call(_start(grpc, config, access, jobs))
        except (OSError, RuntimeError, ValueError):
            raise No("cannot serve gRPC: check the listen address, grpc_port, cert and key") from None
        try:
            yield
        finally:
            call(_finish(server, jobs))
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(GRACE)
        if not thread.is_alive():
            loop.close()
