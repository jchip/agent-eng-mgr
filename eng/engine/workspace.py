"""Workspace settings and member availability operations."""
import json
import os
import sys

from engine import chat, lead_cache, remote_hub, task_activity
from domain.clock import ClockTime
from domain.errors import No
from domain.idle_cache import compact_notes
from domain.machine import holder_label
from domain.model_roles import assign_roles
from domain.team import called, lead_only, names_in
from store import tasks as task_store
from store.machines import MachineRepo


def warn_free_ok(b, cfg, key=None):
    """Warns once when an old config still contains the removed free_ok key."""
    who = [i for i, m in cfg.get("members", {}).items() if isinstance(m, dict) and "free_ok" in m]
    if not who:
        return ""
    msg = f"WARNING: free_ok ({', '.join(who)}) is removed and has no effect; use aem idle-ok"
    if key is None or key not in b.warned_free_ok:
        if key is not None:
            b.warned_free_ok.add(key)
        print(msg, file=sys.stderr)
    return msg


def team(b, *, raw=False):
    file = os.path.join(b.folder(), "team.json")
    try:
        with open(file, encoding="utf-8") as f:
            cfg = json.load(f)
    except ValueError as e:
        raise No(f"{file} is broken, repair it by hand: {e}") from None
    except FileNotFoundError:
        raise No(f"no team: {file} is missing. The lead makes it: aem init, then aem config FILE") from None
    wrong = b.faults(cfg)
    if wrong:
        raise No("\n  ".join([f"{file} is broken, repair it by hand", *wrong]))
    try:
        mtime = os.path.getmtime(file)
    except OSError:
        mtime = None
    b.warn_free_ok(cfg, (file, mtime))
    return assign_roles(cfg) if not raw and any("model" in m or "model_seniority" in m for m in cfg["members"].values()) else cfg


def missed(b, db, old, cfg):
    """What open work needs and new settings don't have."""
    lost = []

    def need(part, name, known, why):
        text = f"{part}.{name}: can't go, {why}"
        if name not in known and text not in lost:
            lost.append(text)

    for t in task_store.open_tasks(db):
        need("kinds", t["kind"], cfg["kinds"], f"task {t['id']} is of this kind")
        need("levels", t["level"], cfg["levels"], f"task {t['id']} has it")
        if t["member"]:
            need("members", t["member"], cfg["members"],
                 f"task {t['id']} is its task. aem team apply hands it on. To give it away: aem edit --only")
        for m in task_store.linked(db, t["id"], "machines"):
            need("machines", m, cfg.get("machines", {}), f"task {t['id']} uses it")
        for who in task_store.named_members(db, t["id"]):
            need("members", who, names_in(cfg), f"task {t['id']} names it")
    mine = [lease.machine for lease in MachineRepo(db).mine()]
    for m in mine:
        need("machines", m, cfg.get("machines", {}), "it is in use")
    for m in b.machine_holds_state(db, old)[0]:
        need("machines", m, cfg.get("machines", {}), "it is held")
    if mine and cfg.get("machines_db") != old.get("machines_db"):
        lost.append(f"machines_db: can't change, {', '.join(mine)} is in use")
    return lost


def whose(b, given, here=None):
    """The id behind a name: whose it is today, else who had it. Only members of today count.
    The window a command comes from decides first: a session may still use the old name of its member."""
    cfg = b.team()
    if given in cfg["members"] or given in names_in(cfg) or given in cfg["meta"]["lead"]:
        return given
    owner = [i for i, m in cfg["members"].items() if m["name"] == given]
    with b.data() as db:
        ids = {*owner, *cfg["members"].keys() & task_store.old_members(db, given)}
    if len(ids) > 1 and here and (who := here()) in ids:
        return who
    if owner or len(ids) < 2:
        return [*owner, *ids, given][0]
    which = " or --from ".join(sorted(ids))
    raise No(f"{given} is a name that {len(ids)} members had. Who is it: --from {which}?")


def init(b):
    d = b.folder()
    new = not os.path.isdir(d)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".gitignore"), "w") as f:
        f.write("*\n")
    return f"{'made' if new else 'it was there already:'} {d}\n" \
           "Next: write a team.json (start from team.example.json) and give it: aem config FILE"


def config(b, who, text):
    """Takes a whole team.json. One fault, and nothing changes."""
    d = b.folder()
    if not os.path.isdir(d):
        raise No(f"no folder {d}: aem init")
    try:
        cfg = json.loads(text)
    except ValueError as e:
        raise No(f"this is not JSON: {e}") from None
    wrong = b.faults(cfg)
    file = os.path.join(d, "team.json")
    if wrong:
        raise No("nothing was changed\n  " + "\n  ".join(wrong))
    if os.path.exists(file):
        with b.data() as db:
            lead_cache.require_unfenced(db)
            current = b.team()
            lead_only(current, who, "change the settings")
            cfg = assign_roles(cfg, previous=current["members"])
            wrong = [f"members.{i}.{k}: changes only with aem team apply" for i, m in current["members"].items()
                     for k in ("name", "window") if i in cfg["members"] and m.get(k) != cfg["members"][i].get(k)]
            wrong += b.missed(db, current, cfg)
            if wrong:
                raise No("nothing was changed\n  " + "\n  ".join(wrong))
            b.invalidate_models(db, current, cfg)
            chat.remove_dropped(db, current, cfg)
            remote_hub.rebind(db, current, cfg)
            b.write(cfg)
    else:
        cfg = assign_roles(cfg)
        b.write(cfg)
    with b.data() as db:
        b.remember_server(db, cfg)
        b.note(db, who or "lead", None, "new settings")
    summary = f"{cfg['meta']['project']}: {len(cfg['members'])} members, {len(cfg.get('machines', {}))} machines"
    warn = b.warn_free_ok(cfg, (file, os.path.getmtime(file)))
    return "\n".join([*([warn] if warn else []), summary, *compact_notes(cfg)])


def write(b, cfg, file="team.json"):
    file = os.path.join(b.folder(), file)
    with open(file + ".new", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1, ensure_ascii=False)
    os.replace(file + ".new", file)


def out(b, who, member, why, keep_context=False):
    """The quick stop for one member. The loop types only with the same lock, so nothing comes after this returns."""
    lead_only(b.team(), who, "take a member out")
    if keep_context and not why:
        raise No("--keep-context only applies when taking a member out (give a reason)")
    ids = {m["name"]: i for i, m in b.team()["members"].items()}
    member = ids.get(member) or b.whose(member)
    with b.data() as db:
        lead_cache.require_unfenced(db)
        cfg = b.team()
        if member not in cfg["members"]:
            raise No(f"{member} is not a member in team.json")
        cfg["members"][member].pop("out", None)
        out_clear = dict(b.value(db, "out_clear") or {})
        out_keep = set(b.value(db, "out_keep") or [])
        if why:
            cfg["members"][member]["out"] = why
            if keep_context:
                out_clear.pop(member, None)
                out_keep.add(member)
            else:
                out_keep.discard(member)
                out_clear[member] = {"at": b.now(), "done": False}
        else:
            out_clear.pop(member, None)
            out_keep.discard(member)
        b.value(db, "out_clear", out_clear)
        b.value(db, "out_keep", sorted(out_keep))
        b.write(cfg)
        member = called(cfg, member)
        b.note(db, who, None, f"{member} is {'out: ' + why if why else 'back'}")
    return f"{member} is out: it gets no task and no typed line. Back: aem out {member}" if why else f"{member} is back"


def idle_ok(b, who, target, until=None, why="", off=False):
    """Marks one member idle on purpose until HH:MM (at most 45 min ahead), with a required reason."""
    cfg = b.team()
    lead_only(cfg, who, "mark a member idle-ok")
    ids = {m["name"]: i for i, m in cfg["members"].items()}
    member = ids.get(target) or b.whose(target)
    if member not in cfg["members"]:
        raise No(f"{target} is not a member in team.json")
    name = called(cfg, member)
    why = why.strip()
    if off:
        if until or why:
            raise No('use either --off or --until HH:MM "WHY"')
        with b.data() as db:
            b.clear_idle_ok(db, member)
            b.note(db, who, None, f"{name} is no longer idle-ok")
        return f"{name} is no longer idle-ok"
    if not until:
        raise No('aem idle-ok needs --until HH:MM "WHY"')
    if not why or len(why) > 300:
        raise No("aem idle-ok needs a reason (1 to 300 characters)")
    now = b.now()
    at = b.clock(until)
    latest = now + b.max_idle_ok()
    if at > latest:
        raise No(f"idle-ok is at most 45 minutes ahead (latest {b.strftime('%H:%M', b.localtime(latest))})")
    with b.data() as db:
        active, _ = b.idle_ok_state(db, cfg, now)
        active[member] = {"since": now, "until": at, "why": why}
        b.value(db, "idle_ok", active)
        task_activity.pause(db, member)
        pending = [w for w in (b.value(db, "idle_ok_expired") or []) if w != member]
        b.value(db, "idle_ok_expired", pending)
        b.note(db, who, None, f"{name} is idle-ok until {b.hm(at)}: {why}")
    return f"{name} is idle-ok until {b.hm(at)}: {why}"


def hold_machine(b, who, machine, until=None, why="", off=False):
    """Holds a machine for the lead until HH:MM with a required reason, or --off to release it."""
    cfg = b.team()
    lead_only(cfg, who, "hold a machine")
    if machine not in cfg.get("machines", {}):
        raise No(f"unknown machine: {machine}. Known: {', '.join(sorted(cfg.get('machines', {})))}")
    why = " ".join(why.split())
    if off:
        if until or why:
            raise No('use either --off or "WHY" --until HH:MM')
        with b.data() as db:
            b.clear_machine_hold(db, machine)
            b.note(db, who, None, f"released {machine}")
        return f"{machine} is no longer held"
    if not until:
        raise No('aem hold-machine needs "WHY" --until HH:MM')
    if not why or len(why) > 300:
        raise No("aem hold-machine needs a reason (1 to 300 characters)")
    now = b.now()
    at = b.clock(until)
    with b.data() as db:
        use = b.in_use(db)
        if machine in use:
            raise No(f"{machine} belongs to {holder_label(use[machine])}: first aem free {machine}")
        active, _ = b.machine_holds_state(db, cfg, now)
        active[machine] = {"since": now, "until": at, "why": why, "by": who}
        b.value(db, "machine_holds", active)
        expired = dict(b.value(db, "machine_holds_expired") or {})
        if expired.pop(machine, None) is not None:
            b.value(db, "machine_holds_expired", expired)
        b.drop_busy_notices(db, machine)
        b.note(db, who, None, f"held {machine} until {b.hm(at)}: {why}")
    return f"{machine} is held until {b.hm(at)}: {why}"


def data(b):
    return b.transaction(b.folder(), b.team().get("machines_db"), b.patience())


def hm(b, at):
    """HH:MM, with the day when it isn't today."""
    today = at and b.localtime(at)[:3] == b.localtime()[:3]
    return b.strftime("%H:%M" if today else "%m-%d %H:%M", b.localtime(at)) if at else ""


def clock(b, text):
    """The next time it is HH:MM."""
    return ClockTime.parse(text).next_after(b.now())
