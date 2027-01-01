"""Local gateway credentials and exclusive, cancellable stream claims."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time

from domain.values import PLAIN

LIMIT = 1 << 20
LIFE = 15 * 60
BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


class Refused(Exception):
    """Only fixed messages may be sent back to a peer."""

    def __init__(self, status, message="unauthorized"):
        super().__init__(message)
        self.status = status


def _check(f, private):
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or (private and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        raise ValueError


def read(path, private=False):
    flags = os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW if private else 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        _check(f, private)
        data = f.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError
        return data


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def decode(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _digest(kind, project, name, secret):
    return sha256(json.dumps([kind, project, name, secret]).encode()).hexdigest()


def _load(path):
    try:
        saved = decode(read(path, private=True))
    except FileNotFoundError:
        return {}
    for name, row in saved.items():
        if not PLAIN.fullmatch(name) or not isinstance(row, dict) or set(row) not in (
                {"grant"}, {"invite", "expires"}, {"grant", "invite", "expires"}):
            raise ValueError
        for key in row.keys() - {"expires"}:
            if not isinstance(row[key], str) or not re.fullmatch("[a-f0-9]{64}", row[key]):
                raise ValueError
        expiry = row.get("expires", 0)
        if type(expiry) not in (int, float) or not math.isfinite(expiry):
            raise ValueError
    return saved


def _save(path, rows):
    raw = json.dumps(rows).encode()
    if len(raw) > LIMIT:
        raise OSError
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, path)
    except BaseException:
        Path(f.name).unlink(missing_ok=True)
        raise


@contextmanager
def locked(config):
    """The lock stays on a separate inode across atomic replacements of the state."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(config["state"] + ".lock", flags, 0o600), "rb") as lock:
        _check(lock, True)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        access = Access(config)
        try:
            yield access
        finally:
            access.close()


class Access:
    def __init__(self, config):
        self.path = Path(config["state"])
        self.team = Path(config["team"]) / "team.json"
        self.admin = read(config["admin"], private=True).decode("ascii").strip()
        if not 32 <= len(self.admin) <= 8192 or not BEARER.fullmatch(self.admin):
            raise ValueError
        self.lock = threading.Lock()
        self.active = {}
        self.closed = False
        self.saved = _load(self.path)
        self._acl()

    def _acl(self):
        try:
            if self.closed:
                raise ConnectionError
            cfg = decode(read(self.team))
            project = cfg["meta"]["project"]
            remotes = cfg.get("remotes", {})
            if not isinstance(project, str) or not project.strip() or not isinstance(remotes, dict):
                raise ValueError
            return project, {n for n, remote in remotes.items() if PLAIN.fullmatch(n) and isinstance(remote, dict)}
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise ConnectionError("team settings unavailable") from None

    def _match(self, kind, project, secret):
        if not isinstance(secret, str) or not re.fullmatch("[a-f0-9]{64}", secret):
            return None
        for name, row in self.saved.items():
            if secrets.compare_digest(row.get(kind, ""), _digest(kind, project, name, secret)):
                return name

    @contextmanager
    def claim(self, token, cancel):
        with self.lock:
            project, names = self._acl()
            name = self._match("grant", project, token)
            if name not in names:
                raise PermissionError
            if name in self.active:
                raise ConnectionError
            self.active[name] = cancel
        try:
            yield name
        finally:
            with self.lock:
                del self.active[name]

    def close(self):
        with self.lock:
            self.closed = True
            pending = [cancel for cancel in self.active.values() if cancel is not None]
            for name in self.active:
                self.active[name] = None
        for cancel in pending:
            cancel()

    def _list(self, names):
        result = []
        for name in sorted(names | self.saved.keys() | self.active.keys()):
            row = self.saved.get(name, {})
            result.append(dict(name=name, configured=name in names, registered="grant" in row,
                               invited=row.get("expires", 0) > time.time(), active=name in self.active))
        return {"adapters": result}

    def _replace(self, name, row):
        updated = {k: v for k, v in self.saved.items() if v}
        if row:
            updated[name] = row
        _save(self.path, updated)
        self.saved = updated

    def handle(self, action, name, token, body):
        """Serialize changes. Never hold the lock during cancellation or HTTP delivery."""
        if action != "register" and not secrets.compare_digest(self.admin, token):
            raise Refused(401)
        cancel = None
        try:
            with self.lock:
                project, names = self._acl()
                if action == "list":
                    return self._list(names)
                if action == "invite" and name in names:
                    code = secrets.token_hex(32)
                    row = dict(self.saved.get(name, {}), expires=time.time() + LIFE,
                               invite=_digest("invite", project, name, code))
                    self._replace(name, row)
                    return {"invite": code}
                if action == "register":
                    name = self._match("invite", project, token)
                    if not name or time.time() >= self.saved[name]["expires"]:
                        raise Refused(401)
                    if name not in names or body != {"team": project, "connector": name}:
                        raise Refused(403, "wrong team or connector")
                    grant = secrets.token_hex(32)
                    self._replace(name, {"grant": _digest("grant", project, name, grant)})
                    result = {"token": grant}
                elif action == "revoke" and (name in names or name in self.saved):
                    # Keep an empty row until saved, so even a removed connector can retry a failed revoke.
                    self.saved[name] = {}
                    result = {"revoked": True}
                else:
                    raise Refused(404, "no such connector")
                if name in self.active:
                    cancel, self.active[name] = self.active[name], None
                if action == "revoke":
                    try:
                        self._replace(name, None)
                    except OSError:
                        raise Refused(500, "access ended but state not saved, retry before restarting") from None
                return result
        finally:
            if cancel is not None:
                cancel()
