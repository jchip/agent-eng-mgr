"""Open decisions and receipts for the specific reports the lead saw."""
from store import dashboard, loop_notices, reports, tasks
from store.state import read, value
from .task_answer import pending_red_keep


def open_items(db, rows=None):
    """Shared by the dashboard and lead inbox. Reading a report leaves it open."""
    looks = dashboard.look_tasks(db)
    receipts = read(db, "lead_reads") or {}
    items = []
    for t in tasks.open_tasks(db) if rows is None else rows:
        if t["hold"] or t["state"] not in ("WAITS", "RED", "RUNNING"):
            continue
        if t["state"] == "RED" and t["id"] in looks:
            continue
        latest = reports.latest(db, t["id"])
        if t["state"] == "RUNNING" and (not latest or not pending_red_keep(db, t, latest)):
            continue
        key = f"report {latest['id']}" if latest else None
        receipt = receipts.get(key, {})
        at = receipt.get("at")
        if key and not receipt:
            direct = loop_notices.by_key(db, key)
            at = direct["told"] if direct else None
        items.append(dict(t, report_key=key, read_at=at, read_count=receipt.get("count", int(at is not None))))
    return sorted(items, key=lambda t: (t["priority"], t["changed"], t["id"]))


def link_checkin(db, key, shown):
    """A refreshed check-in can gain or lose lines at the truncation boundary."""
    receipts = read(db, "lead_reads") or {}
    updated = {k: r for k, r in receipts.items() if r.get("checkin") != key}
    updated.update({b["key"]: {"checkin": key} for b in shown if b["key"].startswith("report ")})
    if receipts != updated:
        value(db, "lead_reads", updated)


def record_reads(db, shown, now):
    """Count each displayed report once, after successful output."""
    keys = {n["key"] for n in shown if n.get("key")}
    if not keys:
        return
    receipts = read(db, "lead_reads") or {}
    updated = {}
    for item in open_items(db):
        key = item["report_key"]
        if not key:
            continue
        receipt = receipts.get(key, {})
        if key in keys or receipt.get("checkin") in keys:
            updated[key] = dict(at=now, count=item["read_count"] + 1)
        elif receipt:
            updated[key] = receipt
    if receipts != updated:
        value(db, "lead_reads", updated)
