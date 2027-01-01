"""Resolve current member panes from sessions, environment markers and saved pins."""

import json

from agents.member_probe import external
from domain.assistants import member
from store.state import value
from . import remote_members


def needs_pane(commands, /, m):
    return any("{pane}" in word for key in commands for word in m.get(key, []))


def numbered(needs_pane, /, m):
    """A pane number in team.json that AEM would type by."""
    return bool(m.get("pane") and member(m).numbered and (member(m).external or not m.get("state") or needs_pane(m)))


def signs(seats, tops, carriers, /, cfg):
    """Who carries which sign now: ({pane: session}, {pane: ids}). It runs ps, so not while the database is locked."""
    seat = seats(cfg)
    outside = any(external(m) or m.get("send") for m in cfg["members"].values())
    return tops(seat), carriers(seat) if outside else {}


def placed(data, signs, pin, needs_pane, commands, /, cfg, db=None, seen=None, *, placement=None):
    """The settings with each member's pane as it is now, and {pane} in its commands filled in. Never written to a file.
    A Claude Code member is found by its session's name, any other by ENG_MEMBER=<id>. The number in team.json counts
    only when nobody carries the name, and for ENG_MEMBER only until the member had it once.
    cfg["lost"]: {member: why AEM doesn't know its pane}. cfg["numbered"]: who was found only by the number."""
    seen = seen or signs(cfg)
    if placement is not None:
        return resolve(cfg, placement, seen, pin, (needs_pane, commands))
    if db is None:
        with data() as db:
            return place_members(cfg, db, seen, pin, needs_pane, commands)
    return place_members(cfg, db, seen, pin, needs_pane, commands)


def pane_claims(members, here, carried, others, pins, pin):
    # after aem team apply a session has its old name, maybe another member's, until /rename came: it is known by its pid
    pins = {i: p for i, p in pins.items() if i in members and i not in others}
    owner = {at: i for at, s in here.items() for i, p in pins.items() if pin(s) == p}
    names = {m["name"]: i for i, m in members.items() if i not in others}
    claims = {}
    for at, s in here.items():
        name = s.get("name") if isinstance(s.get("name"), str) else None
        who = owner.get(at) or names.get(name)
        if who:
            claims.setdefault(who, set()).add(at)
    for at, ids in carried.items():
        for who in ids & others:
            claims.setdefault(who, set()).add(at)
    return claims


def place_members(cfg, db, seen, pin, needs_pane, commands):
    return resolve(cfg, snapshot(db, cfg), seen, pin, (needs_pane, commands))


def snapshot(db, cfg):
    return value(db, "had_env") or [], value(db, "pins") or {}, remote_members.readings(db, cfg)


def same_placement(before, current):
    def sessions(readings):
        return {who: tuple(row.get(k) for k in ("epoch", "session", "state", "presence"))
                for who, row in readings.items()}

    return before[:2] == current[:2] and sessions(before[2]) == sessions(current[2])


def resolve(cfg, placement, seen, pin, rules):
    had, pins, remote = placement
    needs_pane, commands = rules
    cfg = json.loads(json.dumps(cfg))
    members, (here, carried) = cfg["members"], seen
    others = {i for i, m in members.items() if external(m) or m.get("send")}
    local = {w: m for w, m in members.items() if w not in remote}
    claims = pane_claims(local, here, carried, others, pins, pin)
    cfg["lost"], cfg["numbered"], cfg["env"] = {}, [], sorted(i for i in others if i in claims)
    for who, m in members.items():
        if who in remote:
            m["remote"] = remote[who]
            continue
        at, number = sorted(claims.get(who, ())), m.pop("pane", None)
        sign = f"ENG_MEMBER={who}" if who in others else f"the session name {m['name']}"
        taken = [i for i, panes in claims.items() if i != who and number in panes]
        if len(at) > 1 or (at and [i for i, panes in claims.items() if i != who and at[0] in panes]):
            cfg["lost"][who] = f"more than one claim: {sign} is in {', '.join(at)}" if len(at) > 1 else \
                f"pane {at[0]} carries the signs of two members"
        elif at and member(m).external and (carried[at[0]] != {who} or at[0] in cfg["meta"].get("lead_panes", {}).values()):
            cfg["lost"][who] = f"pane {at[0]} has conflicting identities"
        elif at:
            m["pane"] = at[0]
        elif number and not taken and who not in had and member(m).numbered and not (member(m).external and
                (number in carried or number in here or number in cfg["meta"].get("lead_panes", {}).values())):
            m["pane"] = number
            cfg["numbered"].append(who)
        elif member(m).external or who not in others or needs_pane(m):
            cfg["lost"][who] = f"no pane has {sign}" + (f", and {number} is {members[taken[0]]['name']}'s" if taken else "")
        for k in commands:
            if k in m and "pane" in m:
                m[k] = [w.replace("{pane}", m["pane"]) for w in m[k]]
    return cfg


def session_of(placed, seats, claude, look, /, cfg, who):
    """The current session of this member, or {} when its assistant does not name one."""
    outside = external(cfg["members"][who])
    if outside and not member(cfg["members"][who]).external:
        return {}
    cfg = placed(cfg)
    m = cfg["members"][who]
    if outside:
        sid = (look(m, None) or {}).get("session") if m.get("pane") else None
        return {"session": sid} if sid else {}
    return claude(m["pane"], seats(cfg)) if m.get("pane") else {}
