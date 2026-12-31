"""Capture a Claude or agy statusline for its project and run the user's provider."""
from contextlib import ExitStack, contextmanager, suppress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid


SESSION_KEYS = {"claude": "session_id", "agy": "conversation_id"}
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def check_owned(info, kind):
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("untrusted statusline path")


@contextmanager
def directory(name, parent=None, owned=False):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if owned:
            check_owned(os.fstat(fd), stat.S_ISDIR)
        yield fd
    finally:
        os.close(fd)


def save_snapshot(folder, name, data):
    with suppress(FileNotFoundError):
        check_owned(os.stat(name, dir_fd=folder, follow_symlinks=False), stat.S_ISREG)
    temporary = f".snapshot-{uuid.uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        temporary = None
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary, dir_fd=folder)


def save_for_team(project, name, data, publish=None):
    with ExitStack() as paths:
        try:
            temp = paths.enter_context(directory(".temp", project, owned=True))
            team = paths.enter_context(directory("eng-mgr", temp, owned=True))
            config = os.stat("team.json", dir_fd=team, follow_symlinks=False)
        except FileNotFoundError:
            return False
        check_owned(os.fstat(project), stat.S_ISDIR)
        check_owned(config, stat.S_ISREG)
        with suppress(FileExistsError):
            os.mkdir("status", mode=0o700, dir_fd=team)
        with directory("status", team, owned=True) as status:
            (publish or save_snapshot)(status, name, data)
        return True


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous statusline JSON")
    return obj


def invalid_constant(_value):
    raise ValueError("invalid statusline JSON")


def decode_payload(data):
    return json.loads(data, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def project_path(value):
    if not isinstance(value, str):
        raise ValueError("invalid project path")
    project = Path(value)
    if not project.is_absolute() or ".." in project.parts:
        raise ValueError("invalid project path")
    return project


def save_for_project(project, name, data, *, publish=None):
    # Keep each directory open and never traverse a symlink during lookup or publication.
    with ExitStack() as paths:
        ancestors = [paths.enter_context(directory(project.anchor))]
        for part in project.parts[1:]:
            ancestors.append(paths.enter_context(directory(part, ancestors[-1])))
        for ancestor in reversed(ancestors):
            if save_for_team(ancestor, name, data, publish):
                return
            try:
                os.stat(".git", dir_fd=ancestor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return


def save_owner(project, session, *, starting=False):
    """Map the agy process that ran this command to its conversation. An empty ID means that it has none."""
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from agents.agy_owner import owner
    if found := owner():
        pid, birth = found
        record = {"conversation_id": session, "birth": birth}
        if starting:
            record["starting"] = True  # Until the next status line, even if a later hook replaces SessionStart.
        data = json.dumps(record).encode()
        save_for_project(project, f"agy-{pid}.owner.json", data)


def capture(assistant, data):
    payload = decode_payload(data)
    project = project_path(payload["workspace"]["project_dir"])
    session = payload.get(SESSION_KEYS[assistant])
    if not isinstance(session, str) or not SAFE_ID.fullmatch(session):
        session = ""
    try:
        if session:
            save_for_project(project, f"{assistant}-{session}.json", data)
    finally:
        if assistant == "agy":
            save_owner(project, session)


def main(args):
    if not 1 <= len(args) <= 2 or args[0] not in SESSION_KEYS:
        return 2
    data = sys.stdin.buffer.read()
    with suppress(OSError, ValueError, TypeError, KeyError, RecursionError, ImportError):
        capture(args[0], data)
    if len(args) == 1:
        return 0
    status = subprocess.run(["/bin/sh", "-c", args[1]], input=data).returncode
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
