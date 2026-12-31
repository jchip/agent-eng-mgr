"""Who is blocked by a command, and which long commands run outside AEM. It only tells; it signals nothing."""
import subprocess

from agents import process_tree
from agents.adapters import adapter
from domain.assistants import member as assistant
from domain.job_gate import job_enforcement_enabled, jobs_enabled
from domain.notice import notice
from domain.team import called
from store.state import value


KEY = "job_process"
LONG = 600          # an unmanaged command this old is reported to its owner
ANSWER = 300        # and to the lead this much later
SLACK = 5           # clocks of the session file and the kernel


def age(seconds):
    return f"{int(seconds // 60)}m" if seconds >= 60 else f"{int(seconds)}s"


def _panes(cfg):
    out = {who: (m["pane"], assistant(m).name) for who, m in cfg["members"].items()
           if m.get("pane") and assistant(m).name in process_tree.ASSISTANTS}
    agents = cfg["meta"].get("lead_agents", {})
    out.update({name: (pane, agents.get(name)) for name, pane in cfg["meta"].get("lead_panes", {}).items()})
    return out


def observe(cfg, seat, states, now, read=process_tree.table, born=process_tree.born):
    """Read outside the lock. Sets job_blocker in states. None means nothing could be observed."""
    if not jobs_enabled(cfg):
        return None
    try:
        processes = read()
        # A member that is gone may still have a pane number, which can now be somebody else's.
        panes = {who: at for who, at in _panes(cfg).items()
                 if who not in cfg["members"] or states.get(who, {}).get("state", "gone") != "gone"}
        found = process_tree.commands(processes, seat, panes, born)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for who, commands in found.items():
        state = states.get(who)
        if who not in cfg["members"] or not commands or not state or state.get("state") != "busy":
            continue
        pending = adapter(cfg["members"][who].get("agent")).pending_call
        since = pending and state.get("session") and pending(state["session"])
        if not since:
            continue
        blocking = [c for c in commands if c["started"] >= since - SLACK]
        if blocking:
            first = min(blocking, key=lambda c: c["started"])
            first["blocks"] = True
            state["job_blocker"] = f"{first['program']} {age(now - first['started'])}"
    return found


def apply(tell_owner, db, cfg, found, now, born=process_tree.born):
    """Returns the lead's notices. An entry stays until its process is gone or the team opts out."""
    if not job_enforcement_enabled(cfg):
        if value(db, KEY):
            value(db, KEY, {})
        return []
    if found is None:
        return []
    saved = value(db, KEY) or {}
    seen = {c["key"]: (who, c) for who, commands in found.items() for c in commands}
    out, keep = [], {}
    for key, item in saved.items():
        # Still alive but no longer below a session, such as after its pane closed.
        still = born(int(key.partition(":")[0]))
        if key not in seen and still and still[0] == key:
            keep[key] = item
    for key, (who, command) in seen.items():
        if now - command["started"] < LONG:
            continue
        item = saved.get(key)
        if not item or item["owner"] != who:
            item = dict(owner=who, name=called(cfg, who), program=command["program"], started=command["started"],
                        told=None, lead=None)
        keep[key] = dict(item, blocked=bool(command.get("blocks")))
    for key, item in keep.items():
        who = item["owner"]
        member = cfg["members"].get(who)
        direct = item["blocked"] or not member or member.get("out")
        what = f"{item['program']} {age(now - item['started'])} (process {key.partition(':')[0]})"
        if not direct and not item["told"]:
            item["told"] = now
            tell_owner(db, who, f"A command runs outside AEM: {what}. End it, or run it again with aem job run "
                                "--eta DURATION. The lead hears of it if it still runs in 5 minutes.", key)
        elif not item["lead"] and (direct or now - item["told"] >= ANSWER):
            item["lead"] = now
            why = (f"{item['name']} is blocked by {what}" if item["blocked"]
                   else f"{item['name']} has a command outside AEM: {what}")
            out.append(notice("NOW", f"process {key} {who}", who if member else None, None, why, "lead"))
    if keep != saved:
        value(db, KEY, keep)
    return out
