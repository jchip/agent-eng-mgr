"""Age, eligibility and the one-at-a-time claim for refreshing a member or lead. Nothing here acts on a process.
A member is due by its age and eligible only when its current session is verified clear."""
import subprocess
import time

from agents import resume, shell
from agents.claude_probe import process_started, process_started_at
from agents.member_lifecycle import local
from domain.errors import No
from domain.model_roles import configured_model
from store.db import DatabaseError, folder, snapshot_db
from store import loop_notices, shuffle as roster_store
from store.state import REFRESH_CLAIM as CLAIM, SERVER_PIN, read, value
from . import idle_rotation, integration_restart, lead_cache, lead_reset_state, session_activity

MAX_AGE = 12 * 3600
PROBE_AGE = 10                # a claim uses evidence no older than this
# CLAIM holds {who, role: member|lead, process: [pid, birth], at} until its owner releases or fails it.
# A member that starts without its old session also has fresh: {item: its recorded clear, shows: its model and effort}.
FAILED = "refresh_failed"     # {who: {process, reason, at}}


def age(process, now):
    """Seconds since the process started. A clear or a loop restart does not change it."""
    return now - process_started_at(process[1])


def holder(db):
    return read(db, CLAIM) or None


def blocks_assignment(db, who):
    held = holder(db)
    return bool(held and held["who"] == who and held["role"] == "member")


def _same(process):
    """As it comes back from the database."""
    return [process[0], list(process[1])]


def failure(db, who, process):
    record = (read(db, FAILED) or {}).get(who, {})
    return record.get("reason") if record.get("process") == _same(process) else None


def failures(db, io, cfg):
    """{member: why its refresh failed}, from saved records alone. It ends when AEM records another process for it."""
    try:
        panes = io.launch.records().get("panes", {})
    except No:
        return {}
    found = {who: failure(db, who, [r["pid"], r["birth"]]) for who, r in panes.items() if who in cfg["members"] and "birth" in r}
    return {who: f"refresh failed: {reason}. If its window shows only a shell: aem team recover {who} --apply"
            for who, reason in found.items() if reason}


def refusal(db, who, role, process, now, launch):
    """Why this process can't be claimed now, for members and leads."""
    held = holder(db)
    if held and held["who"] != who:
        return f"a refresh of {held['who']} is running"
    if held and (held["role"], held["process"]) != (role, _same(process)):
        return "a refresh of another process is running"
    if held:
        return None             # its own restart or clear must not stop it
    if reason := failure(db, who, process):
        return f"refresh failed: {reason}"
    if launch.get("relaunch"):
        return "a member restart is open"
    if role == "member" and lead_reset_state.held_owners(db, now):
        return "a lead clear is in progress"
    if role == "lead":
        for other, item in (read(db, "idle_rotation") or {}).items():
            if item.get("phase") in ("saving", "clearing", "blocked"):
                return f"the clear of {other} is {item['phase']}"
    try:
        lead_cache.require_unfenced(db)
    except No as e:
        return str(e)


def claim(db, who, role, process, now, launch, alone):
    """The caller checked eligibility in this same transaction. The same claim again succeeds.
    alone is the lock of team set and back, so a new claim can't start in the middle of one.
    It does not nest: claim first, then take it for a stop and start."""
    if reason := refusal(db, who, role, process, now, launch):
        raise No(reason)
    if not holder(db):
        with alone():
            value(db, CLAIM, dict(who=who, role=role, process=_same(process), at=now))


def release(db, who, process):
    held = holder(db)
    if held and (held["who"], held["process"]) == (who, _same(process)):
        value(db, CLAIM, {})
        return True
    return False


def fail(db, who, process, reason, now):
    """Final for this process. Frees its claim. True only the first time, for one notice."""
    release(db, who, process)
    if failure(db, who, process):
        return False
    value(db, FAILED, {**(read(db, FAILED) or {}), who: dict(process=_same(process), reason=reason, at=now)})
    return True


def outdated(db, io, cfg, launch):
    """{member: saved failure} where it is only a deferral, as an older version saved it, always before any signal.
    Each must still run as the same verified process with no restart open. Every other failure counts.
    It looks at panes and processes, so use a copy of the database."""
    out = {}
    for who, item in (read(db, FAILED) or {}).items():
        try:
            if not local(cfg, who) or not item.get("reason") or item["reason"] != resume.deferral(cfg, who):
                continue
            record, pane = launch.get("panes", {}).get(who, {}), cfg["members"][who].get("pane")
            if ("birth" in record and item.get("process") == _same([record["pid"], record["birth"]])
                    and who not in launch.get("relaunch", {}) and process_started(record["pid"]) == record["birth"]
                    and pane and io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg))):
                out[who] = item
        except (No, OSError, subprocess.SubprocessError, ValueError):
            continue
    return out


def drop_outdated(db, io, source, cfg, launch, found):
    """Forget what outdated() found, if nothing changed since. Only saved records are compared under the write lock."""
    saved = read(db, FAILED) or {}
    if read(db, "mode") != "live" or holder(db) or source.team() != cfg or io.launch.records() != launch:
        return []                       # the next round looks again
    gone = [who for who, item in found.items() if saved.get(who) == item]
    if gone:
        value(db, FAILED, {who: item for who, item in saved.items() if who not in gone})
    return gone


def probe(io, source, db, cfg, who, now, proven=None):
    """The live terminal and process evidence about a due member. None when not due or age is unknown.
    It only reads db, so a copy will do. Under the write lock, pass what resume.absent() proved before it."""
    try:
        launch = io.launch.records()
    except No:
        launch = {}
    record = launch.get("panes", {}).get(who)
    if record and not ("birth" in record and process_started(record["pid"]) == record["birth"]):
        record = None               # no process recorded, or it is gone
    seen = (read(db, "states") or {}).get(who, {}).get("_model_identity")
    known = [[record["pid"], record["birth"]]] if record else []
    known += [seen[:2]] if seen else []
    if not any(age(p, now) >= MAX_AGE for p in known):
        return None
    pane = cfg["members"][who].get("pane")
    try:
        owned = record and pane and io.launch.verified(cfg, launch, who, pane, io.launch.panes(cfg))
    except (No, OSError, subprocess.SubprocessError, ValueError):
        owned = False
    process = known[0] if owned else known[-1]
    if age(process, now) < MAX_AGE:
        return None                 # it was replaced
    found = dict(process=process, at=now, cfg=cfg, launch=launch, seen=None, blocked=None, deferred="", absent=False)
    if not owned:
        return dict(found, blocked="AEM did not start this process, or can't verify it")
    try:
        integration_restart._target(io, db, cfg, read(db, SERVER_PIN), who)
        seen = integration_restart._observe(io, source, db, cfg, who, record)
        found["deferred"] = resume.deferred(cfg, who, io.launch.folder(), seen.get("session"), tuple((seen.get("_model_identity") or process)[:2]))
        if found["deferred"]:
            found["absent"] = resume.absent(cfg, who, seen.get("session"), idle_rotation.entry(db, who).get("before"), proven)
        if record.get("shell") and (left := shell.left_behind(record["shell"]["pid"], record["pid"])):
            raise No(f"process {left[0]} would outlive the member and keep its terminal busy")
        found["seen"] = seen            # only after every check
    except No as e:
        found["blocked"] = str(e)
    except (OSError, subprocess.SubprocessError, DatabaseError, ValueError, LookupError, TypeError, AttributeError):
        found["blocked"] = "cannot verify the member"
    return found


def _not_anew(db, cfg, who, item, old, found):
    """Why a session that can't be resumed may not be replaced by a new one. "" if it may."""
    s, process = found["seen"], found["process"]
    identity = (s.get("_model_identity") or process)[:2]
    if not found["absent"]:
        return ", and it is not certain that it never was"
    if not idle_rotation.refresh_handoff(db, who, item):
        return ", and its handoff is not verified"
    asked = loop_notices.by_key(db, item["key"])["at"]
    if (process_started_at(process[1]) >= asked
            or item.get("process") and _same(item["process"]) != _same(identity)):
        return ", and the clear may be that of another process"
    if not unused(db, cfg, who, s, asked) or not idle_rotation.screen_idle(old) or old.get("background"):
        return ", and it is not certain that it is unused"
    model, shown = configured_model(cfg, who), s.get("model")
    if model and shown and model.lower() != shown.lower():
        return f", and a new one would start with {model} instead of {shown}"
    return ""


def unused(db, cfg, who, s, since):
    """Only positive evidence counts, never the size of the context. Older shell output can hide that nobody prompted.
    Then the assistant's own startup view counts, if its session began after `since`."""
    start = resume.begun(cfg, who, s)
    if s.get("user_prompt") is None and start is not None and since < start <= time.time():
        s = dict(s, user_prompt=False, session_started_at=start)
    return not s.get("background") and s.get("hook_state") != "busy" and session_activity.fresh(db, who, s) is True


def judge(db, cfg, who, found, now):
    """Why the probed member is not eligible, or None. Every committed fence is read here."""
    s = found["seen"]
    if reason := refusal(db, who, "member", found["process"], now, found["launch"]):
        return reason
    if s is None:
        return found["blocked"]
    try:
        if wrong := [t["id"] for t in roster_store.open_tasks(db, who)]:
            return f"task {wrong[0]} is open"
        old = (read(db, "states") or {}).get(who, s)
        item = integration_restart._require_clear(db, who, old)
        if item.get("phase") != "cleared" or not item.get("session") or item["session"] != s.get("session"):
            return "waiting for clear"
        if s.get("user_prompt") or old.get("user_prompt"):
            return "waiting for clear: a prompt came after it"
        integration_restart._require_current_clear(db, who, cfg["members"][who], item, old, s)
        if not item.get("before"):      # a record of an older version. The next clear has it
            return "waiting for the next clear: the last one has no record of the session before it"
        if found["deferred"] and (reason := _not_anew(db, cfg, who, item, old, found)):
            return f"waiting: {found['deferred']}{reason}"      # nothing was signalled, and the member stays free for work
    except No as e:
        return str(e)
    except (DatabaseError, ValueError, LookupError, TypeError, AttributeError):
        return "cannot verify the member"


def member(io, source, db, cfg, who, now):
    """None when not due. Else the process, whether it is eligible, and why not."""
    if found := probe(io, source, db, cfg, who, now):
        blocked = judge(db, cfg, who, found, now)
        return dict(process=found["process"], eligible=not blocked, blocked=blocked)


def _copy(cfg):
    return snapshot_db(folder(), cfg.get("machines_db"))


def claim_member(io, source, who):
    """Probe without the write lock, then recheck identity and fences in the transaction that claims."""
    cfg = source.team()
    with _copy(cfg) as db:
        found = probe(io, source, db, cfg, who, time.time())
    if not found:
        raise No("not due for refresh")
    with source.data() as db:
        now, (pid, birth) = time.time(), found["process"]
        if (now - found["at"] > PROBE_AGE or source.team() != cfg or io.launch.records() != found["launch"]
                or process_started(pid) != birth or io.window.server(cfg) != read(db, SERVER_PIN)):
            raise No("the member changed since it was checked")
        if reason := judge(db, cfg, who, found, now):
            raise No(reason)
        claim(db, who, "member", found["process"], now, found["launch"], io.alone)


def report(io, source):
    """{member: text} for every due member, for status. It takes no write lock."""
    out, now, cfg = {}, time.time(), source.team()
    with _copy(cfg) as db:
        failed = failures(db, io, cfg)
        for who in cfg["members"].keys() - failed.keys():
            if (holder(db) or {}).get("who") == who:
                out[who] = "being refreshed"
            elif found := member(io, source, db, cfg, who, now):
                state = "eligible" if found["eligible"] else found["blocked"]
                out[who] = f"due for refresh ({int(age(found['process'], now) // 3600)}h old), {state}"
    return {**out, **failed}
