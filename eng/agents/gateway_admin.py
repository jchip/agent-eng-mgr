"""Optional foreground HTTPS gateway for discovery, enrollment and access management."""
from contextlib import nullcontext, suppress
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import socket
import ssl
import threading

from agents.gateway_access import BEARER, Refused, decode, locked, read
from domain.errors import No
from domain.values import PLAIN

TIMEOUT = 5
WORKERS = 16
REGISTER = "/v1/register"
ADAPTER = re.compile(rf"/v1/adapters/({PLAIN.pattern})/(invite|revoke)")


def _configuration(path):
    cfg = decode(read(path))
    paths = {"team", "cert", "key", "admin", "state"}
    if cfg.keys() - {"grpc_port"} != paths | {"listen"}:
        raise ValueError
    if not all(isinstance(cfg[k], str) and os.path.isabs(cfg[k]) for k in paths):
        raise ValueError
    listen = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+):([0-9]{1,5})", cfg["listen"])
    if not listen or not 1 <= int(listen[2]) <= 65535:
        raise ValueError
    port = int(listen[2])
    rpc = cfg.get("grpc_port")
    if "grpc_port" in cfg and (type(rpc) is not int or not 1 <= rpc <= 65535 or rpc == port):
        raise ValueError
    read(cfg["key"], private=True)
    read(cfg["cert"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cfg["cert"], cfg["key"], password=lambda: b"")
    return cfg, (listen[1].strip("[]"), port), tls


def _expire(conn):
    with suppress(OSError):
        conn.shutdown(socket.SHUT_RDWR)


class Server(ThreadingHTTPServer):
    daemon_threads = False  # Finish bounded requests before releasing the state file.

    def __init__(self, address, tls, access, port):
        self.tls, self.access = tls, access
        self.discovery = dict(version=1, register=REGISTER, grpc_port=port,
                              rpc="/aem.v1.Adapter/Connect" if port else None)
        self.slots = threading.BoundedSemaphore(WORKERS)
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def finish_request(self, request, client_address):
        """Handshake in the worker. Limit total time even if the peer keeps sending bytes."""
        try:
            with self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as conn:
                conn.settimeout(TIMEOUT)
                deadline = threading.Timer(TIMEOUT, _expire, (conn,))
                deadline.start()
                try:
                    conn.do_handshake()
                    super().finish_request(conn, client_address)
                    conn.shutdown(socket.SHUT_WR)
                finally:
                    deadline.cancel()
                    deadline.join()
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # Never put a peer's request or TLS errors in the log.


class _Headers:
    """Bound aggregate header bytes while using the standard HTTP parser."""
    def __init__(self, source):
        self.source, self.remaining = source, 16384

    def readline(self, size):
        line = self.source.readline(min(size, self.remaining + 1))
        self.remaining -= len(line)
        if self.remaining < 0:
            raise LineTooLong("headers")
        return line


class Handler(BaseHTTPRequestHandler):
    wbufsize = 8192  # Flush small replies in a single TLS write, including early refusals.

    def log_message(self, *args):
        pass

    def parse_request(self):
        source = self.rfile
        self.rfile = _Headers(source)
        try:
            return super().parse_request()
        finally:
            self.rfile = source
            self.close_connection = True

    def _answer(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response_only(code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if code == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        self._answer(code, {"error": "invalid request"})

    def _token(self):
        values = self.headers.get_all("Authorization", [])
        if len(values) == 1:
            scheme, _, token = values[0].partition(" ")
            if scheme.lower() == "bearer" and BEARER.fullmatch(token):
                return token
        raise Refused(401)

    def _request(self):
        if self.raw_requestline.split()[1].startswith(b"//") or self.request_version not in ("HTTP/1.0", "HTTP/1.1"):
            raise Refused(404, "not found")
        lengths = self.headers.get_all("Content-Length", ["0"])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch("[0-9]{1,4}", lengths[0]) or int(lengths[0]) > 4096):
            raise Refused(400, "invalid body length")
        size = int(lengths[0])
        access = self.server.access
        if self.command == "POST" and self.path == REGISTER:
            token = self._token()
            raw = self.rfile.read(size)
            body = decode(raw)
            if (len(raw) != size or body.keys() != {"team", "connector"}
                    or not all(isinstance(v, str) for v in body.values())):
                raise Refused(400, "expected team and connector")
            return access.handle("register", None, token, body)
        if size:
            raise Refused(400, "unexpected body")
        if self.command == "GET":
            if self.path == "/v1/discovery":
                return self.server.discovery
            if self.path == "/v1/adapters":
                return access.handle("list", None, self._token(), None)
        elif match := ADAPTER.fullmatch(self.path):
            return access.handle(match[2], match[1], self._token(), None)
        raise Refused(404, "not found")

    def do_GET(self):
        try:
            payload = self._request()
        except Refused as error:
            self._answer(error.status, {"error": str(error)})
        except (ValueError, RecursionError):
            self.send_error(400)
        except ConnectionError:
            self._answer(503, {"error": "service unavailable"})
        except OSError:
            self._answer(500, {"error": "cannot save state"})
        else:
            self._answer(200, payload)

    do_POST = do_GET


def run(config_path, rpc=None):
    """Serve HTTPS until interrupted. Only a configured RPC listener needs its optional dependencies."""
    try:
        config, address, tls = _configuration(config_path)
        port = config.get("grpc_port")
        if port and rpc is None:
            raise No("a configured grpc_port requires an RPC listener")
        with locked(config) as access, Server(address, tls, access, port) as server:
            with rpc(config, access) if port else nullcontext():
                try:
                    server.serve_forever()
                finally:
                    access.close()
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        raise No("cannot start gateway, check settings, private files, state lock and listening address") from None
