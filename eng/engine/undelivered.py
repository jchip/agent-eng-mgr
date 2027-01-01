"""Lines that a member should have by now and did not get. Everything comes from saved state, so a restart keeps it."""
import os
from pathlib import Path
import re
import time

from domain.notice import notice
from domain.team import called
from domain.values import ActionKind as Action, NO_ENTER
from store import loop_activity, loop_notices, loop_tasks
from store.notices import retire_key
from store.state import read
from views.status import undelivered_line
from . import idle_rotation, side_wait

REFUSED = "refused "        # a built-in sender stated that it pressed no Enter, so each round tries again
RETRIED = (Action.NEXT, Action.STOP, Action.LATER_CMD, Action.END_WAIT)       # a repeat of these is harmless


SENDERS = [Path(__file__).resolve().parents[1] / name for name in ("type_line.py", "agents/codex_input.py", "cli/codex_input.py")]


class Refusal(str):
    """Why a built-in sender sent nothing."""


def refusal(cmd, code, out, why):
    """The exit alone proves nothing: a team's own command may press Enter and then fail with any number. So the command must
    be this AEM's own sender, run by Python without a wrapper, and its last line must state that no Enter was sent."""
    if (len(cmd) > 1 and re.fullmatch(r"python[0-9.]*", os.path.basename(cmd[0]), re.I) and Path(cmd[1]).resolve() in SENDERS
            and code in (2, 3, 4) and out.splitlines()[-1:] == [NO_ENTER]):
        return Refusal(why)


def retried(n, timed_wake):
    """Timed and side wakes keep their own claims."""
    return n["types"] in RETRIED and not n["key"].startswith((timed_wake, side_wait.PREFIX))


def _current(db, n, state):
    """The line is still wanted. A reminder belongs to one idle time."""
    key, who = n["key"], n["member"]
    if n["why"].startswith(("not typed again, ", "not sent again, ")):
        return False            # an earlier one arrived
    if key.startswith("remind ") and not key.startswith(f"remind {who} {int(state.get('since') or 0)} "):
        return False
    if n["types"] == Action.STOP and key.startswith("hold-stop "):
        return any(stop["key"] == key for stop in (read(db, "hold_stops") or {}).values())
    if key.startswith(idle_rotation.RESUME) or not n["task"]:
        return True
    t = loop_tasks.dispatch_target(db, n["task"])
    if n["types"] == Action.NEXT and key.startswith(("next ", "side ")):
        return bool(t and t["state"] == "READY" and n["id"] > loop_activity.reopened_after(db, n["task"]))
    return bool(t and t["state"] == "RUNNING" and t["member"] == who)


def rows(db, cfg):
    """[{member, task, line, since, why}] of the lines that were refused or not confirmed, and of ended waits without one."""
    if read(db, "mode") != "live":
        return []
    members = {who for who, m in cfg["members"].items() if not m.get("out")}
    states = read(db, "states") or {}
    found = {n["key"]: dict(member=n["member"], task=n["task"], line=n["types"], since=n["at"], why=n["why"])
             for n in loop_notices.undelivered(db, REFUSED) if n["member"] in members and _current(db, n, states.get(n["member"], {}))}
    for u in (read(db, "untils") or {}).values():
        key = f"until {u['member']} {u['task']} {u['id']}"
        if u.get("ended") and u["member"] in members and key not in found and not loop_notices.typed_at(db, key):
            state = states.get(u["member"], {}).get("state", "unknown")
            found[key] = dict(member=u["member"], task=u["task"], line=str(Action.NEXT.value), since=u["ended_at"],
                              why=f"its wait ended, and it is {state}")
    return sorted(found.values(), key=lambda row: row["since"])


def claim(data, n):
    """Mark the line as sent before its command runs. If the loop dies in between, nobody sends it a second time.
    A job from before a final failure may still wait here, so that failure counts too."""
    with data() as db:
        if loop_notices.was_typed(db, n["key"]) or loop_notices.exists(db, f"not typed {n['key']}"):
            return False
        loop_notices.mark_typed(db, n["id"], time.time())
        return True


def refuse(db, n, line, why, keep, now):
    """Tell the lead once per line. The reason stays current for aem status and aem notices."""
    key = REFUSED + n["key"]
    text = f"{why}. Not sent, AEM tries again each round. It should get \"{line}\": {n['text']}"
    keep(db, [notice("NOW", key, n["member"], n["task"], text, "lead")], now)
    loop_notices.reword(db, key, text)


def fail(db, n, line, why, keep, now):
    """Replace an earlier retry notice with the final delivery failure."""
    key = n["key"]
    text = f"{why}. It should get \"{line}\": {n['text']}"
    if key.startswith(idle_rotation.SAVE):
        text += ". Not sent again. Check the member's session and resend manually only if the command never arrived."
    retire_key(db, REFUSED + key, time.time())
    keep(db, [notice("NOW", f"not typed {key}", n["member"], n["task"], text, "lead")], now)


def nothing_new(data, team, hm):
    """What aem notices says without an unread notice."""
    cfg = team()
    with data() as db:
        waiting = rows(db, cfg)
    return "\n".join(["nothing new", *(undelivered_line(row, called(cfg, row["member"]), hm) for row in waiting)] if waiting else ["nothing waiting"])
