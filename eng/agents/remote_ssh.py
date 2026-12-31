"""Dial in to the central team with the system's ssh. Every option is fixed here, so no user setting can weaken a check."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from agents.remote_connector import Stream
from domain import remote
from domain.errors import No
from domain.values import PLAIN

FILE = "ssh.json"
WELCOME = 30        # seconds from dialing to the welcome
WAITS = (1, 2, 5, 10, 30, 60)       # seconds before the next try, longer after each failure
FATAL = ("Host key verification failed", "Permission denied")       # a repeat can't help. A person must look
SPEC = {"host": str, "user": str, "port?": int, "identity": str, "known_hosts": str, "team": str, "connector": str}
OPTIONS = dict(
    BatchMode="yes", StrictHostKeyChecking="yes", GlobalKnownHostsFile="none", UpdateHostKeys="no", VerifyHostKeyDNS="no",
    IdentitiesOnly="yes", IdentityAgent="none", PreferredAuthentications="publickey", PasswordAuthentication="no",
    KbdInteractiveAuthentication="no", ForwardAgent="no", ForwardX11="no", ClearAllForwardings="yes", Tunnel="no",
    ControlMaster="no", ControlPath="none", PermitLocalCommand="no", ProxyCommand="none", RequestTTY="no", EscapeChar="none",
    ConnectTimeout="10", ServerAliveInterval="15", ServerAliveCountMax="2", LogLevel="ERROR")


def settings(root):
    try:
        cfg = json.loads((root / FILE).read_text())
    except (FileNotFoundError, ValueError):
        raise No(f"expected {FILE} in the connector directory") from None
    remote.fields(cfg, SPEC, FILE)
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]*", cfg["host"]) or not re.fullmatch(r"[A-Za-z_][\w.-]*", cfg["user"], re.A)
            or not 0 < cfg.get("port", 22) < 65536 or not PLAIN.fullmatch(cfg["connector"]) or not cfg["team"]):
        raise No(f"{FILE}: expected a plain host, user, port, team and connector")
    for name in ("identity", "known_hosts"):        # ssh would expand %, ~ and $ and split at spaces
        if not re.fullmatch(r"/[\w./-]+", cfg[name], re.A) or not os.path.isfile(cfg[name]):
            raise No(f"{FILE}: {name} must be the plain absolute path of a file")
    return cfg


def command(cfg):
    program = shutil.which("ssh")
    if not program:
        raise No("cannot find ssh on PATH")
    options = {**OPTIONS, "UserKnownHostsFile": cfg["known_hosts"], "IdentityFile": cfg["identity"]}
    return [program, "-F", "none", "-T", *(word for name, text in options.items() for word in ("-o", f"{name}={text}")),
            "-p", str(cfg.get("port", 22)), "-l", cfg["user"], "--", cfg["host"]]


def once(argv, talk):
    """One connection. Returns (whether central welcomed us, why it ended). A No from central or this side goes through."""
    welcomed, began = [], time.monotonic()

    def deadline():
        if not welcomed and time.monotonic() - began > WELCOME:
            raise TimeoutError("no answer from the central team")

    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
            env={"HOME": str(Path.home()), "PATH": os.environ.get("PATH", os.defpath)}) as child:
        try:
            talk(Stream(child.stdout.fileno(), child.stdin.fileno()), lambda: welcomed.append(True), deadline)
            why = "the connection ended"
        except json.JSONDecodeError:
            raise No("the central side sent something else than messages. Its login may print text, or the key has no fixed command") from None
        except OSError as error:
            why = str(error) if isinstance(error, TimeoutError) else "the connection ended"
        finally:
            _end(child)
        errors.seek(max(0, errors.seek(0, os.SEEK_END) - 2000))
        told = errors.read().decode(errors="replace")
    if not welcomed and (fatal := next((text for text in FATAL if text in told), None)):
        raise No(f"ssh: {fatal}. Check the key and the known_hosts file with their owner")
    if not welcomed and (lines := told.split("\n")[-2:-1]) and lines[0].strip():
        why += ". ssh says: " + "".join(c for c in lines[0] if c.isprintable())[:200]
    return bool(welcomed), why


def _end(child):
    try:
        child.stdin.close()
    except OSError:
        pass
    for stop in (lambda: None, child.terminate, child.kill):
        stop()
        try:
            return child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            continue


def dial(cfg, talk, wait=time.sleep):
    """Connect again after each loss, until central or this side says that it must stop."""
    argv, failures = command(cfg), 0
    while True:
        welcomed, why = once(argv, talk)
        failures = 0 if welcomed else failures + 1
        pause = WAITS[min(failures, len(WAITS) - 1)]
        print(f"{time.strftime('%H:%M:%S')} {cfg['connector']}: {why}. Next try in {pause} s", file=sys.stderr, flush=True)
        wait(pause)
