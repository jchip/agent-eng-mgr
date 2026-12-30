"""Track and expire member idle allowances and lead machine holds."""
import time

from store.db import note
from store.state import value


def idle_ok_state(db, cfg, now):
    """Returns (active_dict, expired_set). Drops expired marks from idle_ok and keeps them pending until told or busy."""
    raw = value(db, "idle_ok") or {}
    active = {w: v for w, v in raw.items() if w in cfg["members"] and v.get("until", 0) > now}
    just_expired = {w for w, v in raw.items() if w in cfg["members"] and v.get("until", 0) <= now}
    if active != raw:
        value(db, "idle_ok", active)
    prev = value(db, "idle_ok_expired") or []
    pending = (set(prev) | just_expired) & set(cfg["members"]) - set(active)
    if sorted(pending) != prev:
        value(db, "idle_ok_expired", sorted(pending))
    return active, pending


def clear_idle_ok(db, who):
    """Ends an idle-ok mark (manual --off or member took a task)."""
    raw = dict(value(db, "idle_ok") or {})
    if raw.pop(who, None) is not None:
        value(db, "idle_ok", raw)
    prev = value(db, "idle_ok_expired") or []
    if who in prev:
        value(db, "idle_ok_expired", [w for w in prev if w != who])


def machine_holds_state(db, cfg, now=None):
    """Returns (active_dict, expired_dict) for lead machine holds. Moves expired holds to pending for one know line."""
    now = time.time() if now is None else now
    known = set(cfg.get("machines", {}))
    raw = value(db, "machine_holds") or {}
    active, just_expired = {}, {}
    for m, v in raw.items():
        if m not in known:
            continue
        if v.get("until", 0) > now:
            active[m] = v
        else:
            just_expired[m] = v
    if active != raw:
        value(db, "machine_holds", active)
    prev = value(db, "machine_holds_expired") or {}
    pending = {m: v for m, v in prev.items() if m in known and m not in active}
    pending.update(just_expired)
    if pending != prev:
        value(db, "machine_holds_expired", pending)
    return active, pending


def clear_machine_hold(db, machine):
    """Ends a lead machine hold manually (--off) without emitting an expiry notice."""
    raw = dict(value(db, "machine_holds") or {})
    if raw.pop(machine, None) is not None:
        value(db, "machine_holds", raw)
    expired = dict(value(db, "machine_holds_expired") or {})
    if expired.pop(machine, None) is not None:
        value(db, "machine_holds_expired", expired)


def of_machine_holds(db, cfg, now, tell, hm, holds_state):
    """Emits one LATER (know) line for each lead machine hold that reached its end time."""
    _, expired = holds_state(db, cfg, now)
    if not expired:
        return
    for m, v in sorted(expired.items()):
        tell("LATER", f"hold-ended {m} {int(v['until'])}", None, None,
             f"hold on {m} ended at {hm(v['until'])} ({v['why']})")
        note(db, "eng", None, f"hold on {m} ended ({v['why']})")
    value(db, "machine_holds_expired", {})


def _drop_busy_batch(db, drop_pairs):
    """Drops pending LATER check-busy batch items matching (check_name, machine)."""
    if not drop_pairs:
        return
    batch = list(value(db, "batch") or [])

    def match(b):
        if b.get("mark") == "NOW" or not b.get("key", "").startswith("check-busy "):
            return False
        rest = b["key"][len("check-busy "):]
        for cname, rname in drop_pairs:
            if rest.startswith(f"{cname} ") and rest.endswith(f" {rname}"):
                mid = rest[len(cname) + 1:len(rest) - len(rname) - 1]
                if mid.isdigit():
                    return True
        return False

    trimmed = [b for b in batch if not match(b)]
    if len(trimmed) != len(batch):
        value(db, "batch", trimmed)


def drop_busy_notices(db, machine):
    """Clears remembered busy-notice state and pending LATER busy notices for a held machine."""
    saved = value(db, "checks") or {}
    _drop_busy_batch(db, {(cn, machine) for cn in saved})
    changed = False
    for st in saved.values():
        if isinstance(st, dict) and isinstance(st.get("busy_seen"), dict) and machine in st["busy_seen"]:
            st["busy_seen"].pop(machine, None)
            changed = True
    if changed:
        value(db, "checks", saved)
