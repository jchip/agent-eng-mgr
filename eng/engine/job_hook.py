"""PreToolUse command hook. Only an opted-in, verified AEM launch can receive a refusal."""
from contextlib import ExitStack, suppress
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import agy_owner, codex_input, codex_layout, integration_check, job_policy, lifecycle, statusline
from agents.claude_probe import process_started
from domain.terminal import endpoint
from domain.values import PLAIN


def _parent():
    pid = os.getppid()
    name, parent = agy_owner.process(pid)
    if name in agy_owner.SHELLS:
        agy_owner.process(parent)
        return parent
    return pid


def _scope(pid):
    _, env = codex_layout._invocation(pid)
    scope = {}
    for item in env:
        key, _, value = item.partition(b"=")
        if key in (b"ENG_DIR", b"ENG_MEMBER", b"ENG_LAUNCH"):
            k, v = os.fsdecode(key), os.fsdecode(value)
            if k in scope or os.environ.get(k, v) != v:
                raise ValueError("ambiguous launch")
            scope[k] = v
    if not re.fullmatch("[0-9a-f]{32}", scope["ENG_LAUNCH"]):
        raise ValueError("missing launch marker")
    return statusline.project_path(scope["ENG_DIR"]), scope["ENG_MEMBER"]


def _team(folder):
    with ExitStack() as stack:
        team = integration_check._ancestors(folder, stack)[-1]
        statusline.check_owned(os.fstat(team), stat.S_ISDIR)
        info = os.stat("eng.db", dir_fd=team, follow_symlinks=False)
        statusline.check_owned(info, stat.S_ISREG)
        if info.st_nlink != 1:
            raise ValueError("shared database")
        now = time.time()
        return tuple(integration_check._read(team, name, 0, now)[0] for name in ("team.json", "launch.json"))


def _owner(agent):
    from domain.job_gate import job_enforcement_enabled
    from engine.integration import OPTED, _place
    from store.db import read_state

    pid = _parent()
    birth = process_started(pid)
    folder, marker = _scope(pid)
    cfg, launch = _team(folder)
    meta = cfg["meta"]
    if (not birth or not job_enforcement_enabled(cfg) or launch["folder"] != str(folder)
            or launch["project"] != meta["project"] or launch["server"] != endpoint(cfg)):
        return
    [(who, entry)] = [(key, item) for key, item in launch["panes"].items() if item["pid"] == pid]
    if not PLAIN.fullmatch(who) or entry["birth"] != birth or entry["image"] != codex_input._executable(pid):
        return
    if marker:
        member = cfg["members"][who]
        if marker != who or member.get("agent", "claude") != agent or who in meta["lead"]:
            return
    elif who not in meta["lead"] or meta.get("lead_agents", {}).get(who, "claude") != agent:
        return
    opted = read_state(folder, OPTED, timeout=.25)
    if (opted and opted["place"] == _place(folder) and opted["lead"] in meta["lead"]
            and isinstance(opted["agents"], list) and agent in opted["agents"]
            and _parent() == pid and process_started(pid) == birth):
        return who


def decision(agent, data):
    payload = statusline.decode_payload(data)
    session_key, event_key, _ = lifecycle.HOOKS[agent]
    if payload[event_key] != "PreToolUse":
        return {}
    lifecycle.safe_id(payload[session_key])
    if agent == "agy":
        call = payload["toolCall"]
        name, args = call["name"], call.get("args", {})
    else:
        name, args = payload["tool_name"], payload.get("tool_input", {})
    if not isinstance(args, dict) or not job_policy.background(name, args) or not (who := _owner(agent)):
        return {}
    reason = (f"Use aem job run --eta 12m --from {who} -- COMMAND [ARG ...] with your estimate and foreground command. "
              "Use aem monitor add for monitors or aem schedule add for reminders.")
    if agent == "agy":
        return {"decision": "deny", "reason": reason}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


if __name__ == "__main__":
    result = {}
    # No opinion for unrelated, unsupported or unverifiable calls. Never grant permission.
    with suppress(Exception):
        result = decision(sys.argv[1], sys.stdin.buffer.read())
    print(json.dumps(result))
