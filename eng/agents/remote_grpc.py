"""Enroll over HTTPS and connect the local journal over a TLS gRPC stream."""
from contextlib import closing
import fcntl
from functools import partial
import http.client
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import socket
import ssl
import stat
import tempfile
from threading import Event, Thread
import time
from urllib.parse import urlsplit

from agents import gateway_rpc, remote_transport
from domain import remote
from domain.errors import No
from domain.values import PLAIN

FILE = "grpc.json"
INVITE = "grpc.invite"
TOKEN = "grpc.token"
SPEC = {"url": str, "ca": str, "team": str, "connector": str}
DISCOVERY = {"version": 1, "rpc": gateway_rpc.RPC_PATH, "register": "/v1/register"}
ORIGIN = re.compile(r"https://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?/?")
BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")
LIMIT = 8192
TIMEOUT = 10
WELCOME = 30
BUFFER = 32
WIRE_LIMIT = remote.LIMIT + 8


class Unavailable(No):
    """A network failure that can clear before the next attempt."""


def _read(path, *, private=False, limit=LIMIT):
    flags = os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW if private else 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (private and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
            raise ValueError
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
    return raw


def settings(root):
    try:
        cfg = remote.fields(json.loads(_read(root / FILE)), SPEC, FILE)
    except (OSError, ValueError, RecursionError):
        raise No(f"{FILE}: expected url, ca, team and connector") from None
    try:
        origin = urlsplit(cfg["url"])
        if not ORIGIN.fullmatch(cfg["url"]) or not origin.hostname or origin.port == 0:
            raise ValueError
    except ValueError:
        raise No(f"{FILE}: expected an HTTPS origin") from None
    if (not cfg["team"].strip() or not cfg["team"].isprintable() or not PLAIN.fullmatch(cfg["connector"])):
        raise No(f"{FILE}: expected a team and a plain connector name")
    if not Path(cfg["ca"]).is_absolute() or not Path(cfg["ca"]).is_file():
        raise No(f"{FILE}: ca must be an absolute path to a certificate file")
    return dict(cfg, host=origin.hostname)


def _request(connection, method, path, *, headers=None, body=None):
    try:
        connection.request(method, path, body=body, headers=headers or {})
        with connection.getresponse() as response:
            if response.status >= 500:
                raise Unavailable(f"gateway {path} returned HTTP {response.status}")
            if not 200 <= response.status < 300:
                raise No(f"gateway {path} returned HTTP {response.status}")
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise No("gateway response is too large")
            return json.loads(raw)
    except ssl.SSLEOFError:
        raise Unavailable(f"gateway {path} failed: check the configured origin") from None
    except ssl.SSLError:
        raise No(f"gateway {path} failed TLS verification") from None
    except OSError:
        raise Unavailable(f"gateway {path} failed: check the configured origin") from None
    except (http.client.HTTPException, ValueError, RecursionError):
        raise No(f"gateway {path} failed: check HTTPS, the CA and the configured origin") from None


def _discover(connection, admin_port):
    discovery = _request(connection, "GET", "/v1/discovery")
    if (not isinstance(discovery, dict) or discovery.keys() != DISCOVERY.keys() | {"grpc_port"}
            or any(discovery[key] != expected for key, expected in DISCOVERY.items())
            or type(discovery["version"]) is not int):
        raise No("unsupported gateway discovery response")
    port = discovery["grpc_port"]
    if type(port) is not int or not 0 < port < 65536 or port == admin_port:
        raise No("gateway discovery requires a distinct gRPC port")
    return port


def _bearer(path):
    try:
        token = _read(path, private=True).decode("ascii").strip()
        if len(token) < 32 or not BEARER.fullmatch(token):
            raise ValueError
    except (OSError, ValueError):
        raise No(f"expected a private bearer in {path.name}") from None
    return token


def _ca(cfg):
    try:
        return _read(Path(cfg["ca"]), limit=1 << 20)
    except (OSError, ValueError):
        raise No("cannot load the CA for the gateway") from None


def _tls(ca):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cadata=ca.decode("ascii"))
    except (OSError, ValueError):
        raise No("cannot load the CA for the gateway") from None
    return context


def _save(new, target, token):
    with new.open("wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(token.encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(new, target)


def register(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise No("another registration is in progress") from None
        with tempfile.TemporaryDirectory(dir=root) as temp:
            _register(root, Path(temp) / TOKEN)
    finally:
        os.close(fd)
    return "connector registered"


def _register(root, new):
    cfg = settings(root)
    invite = _bearer(root / INVITE)
    origin = urlsplit(cfg["url"])
    with _https(origin, _tls(_ca(cfg))) as connection:
        _discover(connection, origin.port or 443)
        body = json.dumps({key: cfg[key] for key in ("team", "connector")}).encode()
        result = _request(connection, "POST", DISCOVERY["register"], body=body,
                          headers={"Authorization": f"Bearer {invite}", "Content-Type": "application/json"})
    token = result.get("token") if isinstance(result, dict) and result.keys() == {"token"} else None
    if not isinstance(token, str) or len(token) < 32 or not BEARER.fullmatch(token):
        raise No("invalid gateway registration response")
    _save(new, root / TOKEN, token)


def _https(origin, context):
    return closing(http.client.HTTPSConnection(origin.hostname, origin.port, context=context, timeout=TIMEOUT))


class Stream:
    """The existing connector polls decoded messages while grpcio handles both directions."""

    def __init__(self, grpc, rpc, bad_frame, channel, token):
        self.grpc, self.rpc = grpc, rpc
        self.bad_frame = (bad_frame, No, ValueError, RecursionError)
        self.incoming, self.outgoing, self.closed = Queue(BUFFER), Queue(BUFFER), Event()
        self.call = channel.stream_stream(rpc.RPC_PATH)(self._requests(), metadata=(("authorization", f"Bearer {token}"),))
        self.receiver = Thread(target=self._receive, daemon=True)
        self.receiver.start()

    def _requests(self):
        while not self.closed.is_set():
            try:
                frame = self.outgoing.get(timeout=.1)
            except Empty:
                continue
            yield frame

    def _put(self, item):
        while not self.closed.is_set():
            try:
                self.incoming.put(item, timeout=.1)
                return True
            except Full:
                pass
        return False

    def _receive(self):
        try:
            for frame in self.call:
                if not self._put(frame):
                    return
        except self.grpc.RpcError as error:
            self._put(error)
        else:
            self._put(None)

    def send(self, message):
        try:
            frame = self.rpc.encode(json.dumps(message).encode())
        except (TypeError, ValueError, RecursionError):
            raise No("connector cannot send this gRPC message") from None
        try:
            self.outgoing.put(frame, timeout=1)
        except Full:
            raise Unavailable("the gRPC connection stopped accepting messages") from None

    def read(self, wait):
        try:
            frame = self.incoming.get(timeout=wait)
        except Empty:
            return []
        if frame is None:
            return None
        if isinstance(frame, self.grpc.RpcError):
            raise frame
        try:
            return [json.loads(self.rpc.decode(frame))]
        except self.bad_frame:
            raise No("gateway sent an invalid gRPC message") from None

    def close(self):
        self.closed.set()
        self.call.cancel()
        self.receiver.join(timeout=2)


def _endpoint(origin, ca):
    context = _tls(ca)
    with _https(origin, context) as connection:
        port = _discover(connection, origin.port or 443)
    host = origin.hostname
    context.set_alpn_protocols(["h2"])
    try:
        # grpcio may report a TLS rejection as UNAVAILABLE. Verify independently before retrying.
        with socket.create_connection((host, port), timeout=TIMEOUT) as raw:
            with context.wrap_socket(raw, server_hostname=host) as secured:
                if secured.selected_alpn_protocol() != "h2":
                    raise No("gateway port did not negotiate HTTP/2")
    except ssl.SSLEOFError:
        raise Unavailable("gateway gRPC port is unavailable") from None
    except ssl.SSLError:
        raise No("gateway gRPC TLS verification failed") from None
    except OSError:
        raise Unavailable("gateway gRPC port is unavailable") from None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _once(grpc, rpc, bad_frame, origin, ca, token, talk):
    welcomed, why = [], "the connection ended"

    def deadline():
        if not welcomed and time.monotonic() - began > WELCOME:
            raise Unavailable("no answer from the central team")

    try:
        target = _endpoint(origin, ca)
        credentials = grpc.ssl_channel_credentials(root_certificates=ca)
        options = (("grpc.enable_http_proxy", 0), ("grpc.enable_retries", 0),
                   ("grpc.max_send_message_length", WIRE_LIMIT), ("grpc.max_receive_message_length", WIRE_LIMIT))
        began = time.monotonic()
        with grpc.secure_channel(target, credentials, options=options) as channel:
            with closing(Stream(grpc, rpc, bad_frame, channel, token)) as stream:
                talk(stream, lambda: welcomed.append(True), deadline)
    except Unavailable as error:
        why = str(error)
    except grpc.RpcError as error:
        if error.code() in (grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED,
                            grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.INVALID_ARGUMENT,
                            grpc.StatusCode.FAILED_PRECONDITION, grpc.StatusCode.RESOURCE_EXHAUSTED):
            raise No("gateway refused the gRPC connection: check its credential and settings") from None
    return bool(welcomed), why


def dialer(root, cfg):
    try:
        grpc, message, _ = gateway_rpc._load()      # with its defaults for a process whose children only exec
    except No:
        raise No("gRPC needs grpcio and protobuf from requirements-grpc.txt in this Python environment") from None
    origin, ca, token = urlsplit(cfg["url"]), _ca(cfg), _bearer(root / TOKEN)
    attempt = partial(_once, grpc, gateway_rpc, message.DecodeError, origin, ca, token)

    def dial(talk, wait):
        remote_transport.retry(cfg["connector"], partial(attempt, talk), wait)

    return dial
