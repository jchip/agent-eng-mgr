"""Plan an exact resume of one cleared session. Plans only: nothing is scheduled, stopped or started.

The coordinator still has to see the old process exit before it types the line of a plan."""
from dataclasses import dataclass
import json
import os
from pathlib import Path

from domain.errors import No
from domain.values import SESSION_ID

UNSAVED_THREAD = "codex: the cleared thread is not saved"


@dataclass(frozen=True)
class Plan:
    session: str
    args: list = None           # None: unavailable, and `reason` says why
    reason: str = ""


def plan(cfg, who, folder, before, after, process):
    """`before` and `after` are the sessions around a verified clear, `process` the (pid, birth) that cleared."""
    from .adapters import adapter
    from .shell import command

    if not all(isinstance(value, str) and SESSION_ID.fullmatch(value) for value in (before, after)):
        raise No(f"{who}: resume needs the session before and after the clear")
    if before == after:
        raise No(f"{who}: the clear did not change the session")
    args = command(cfg, who, folder, resume=after)      # also refuses unknown assistants
    agent = (cfg["members"].get(who) or {}).get("agent") or cfg["meta"].get("lead_agents", {}).get(who)
    reason = adapter(agent).unsaved(after, folder, process)
    return Plan(after, None, reason) if reason else Plan(after, args)


def deferral(cfg, who):
    """The reason for which a member's refresh only waits. "" if its assistant has none."""
    from .adapters import adapter

    return adapter(cfg["members"][who].get("agent")).deferral


def deferred(cfg, who, folder, session, process):
    """That reason if it applies to this session now, else ""."""
    from .adapters import adapter

    reason = deferral(cfg, who)
    return reason if reason and adapter(cfg["members"][who].get("agent")).unsaved(session, folder, process) == reason else ""


def claude_args(args, session, repo):
    return [*args, "--resume", session]


def codex_args(args, session, repo):
    """`args` are the launch arguments without a prompt. The launch options stay in front of the subcommand."""
    if not os.path.isabs(repo) or os.path.normpath(repo) != repo:
        raise No("codex resume needs a normalized folder")
    return [*args[:3], "resume", "-C", repo, *args[3:], session]


def agy_args(args, session, repo):
    return [*args, "--conversation", session]


def claude_unsaved(session, folder, process):
    """A transcript file alone cannot be resumed. It needs the records of the /clear itself."""
    from .claude_probe import _private

    clear = local = False
    for file in Path.home().glob(f".claude/projects/*/{session}.jsonl"):
        try:
            with open(file, "rb", opener=_private) as handle:
                lines = handle.read(4 << 20).splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
                if row["sessionId"] != session:
                    continue
                if row["type"] == "user":
                    clear |= "<command-name>/clear</command-name>" in str(row["message"]["content"])
                local |= row["type"] == "system" and row.get("subtype") == "local_command"
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
    return "" if clear and local else "claude: the records of the clear are not on disk"


def codex_unsaved(session, folder, process):
    from .usage_files import locate

    if any(os.path.isfile(file) and os.path.getsize(file) for file in locate("codex", session)):
        return ""
    return UNSAVED_THREAD


def agy_unsaved(session, folder, process):
    """The status line of the process that cleared must have named this conversation, and no other live one."""
    from .agy_snapshot import _BAD, _owner, _shared
    from .statusline import directory

    pid, birth = process
    try:
        with directory(folder, owned=True) as team, directory("status", team, owned=True) as status:
            if _owner(status, pid, birth) == (session, 0) and not _shared(status, pid, session):
                return ""
    except _BAD:
        pass
    return "agy: the cleared conversation is not verified"
