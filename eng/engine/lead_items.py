"""Open decisions and receipts for the specific reports the lead saw."""
import time

from views.cells import ago
from store import chains, dashboard, loop_notices, reports, tasks
from store.state import read, value
from . import task_activity
from .job_watch import open_escalations
from .work_reports import RED_KEEP_LABEL


def pending_red_keep(db, t, latest=None):
    if t["state"] != "RUNNING" or t["hold"] or not t["member"]:
        return False
    latest = latest or reports.latest(db, t["id"])
    if not latest or latest["state"] != "RED_KEEP" or latest["member"] != t["member"]:
        return False
    # Log order distinguishes a restart even when its timestamp equals the report's.
    return reports.since_start(db, t["id"], f"{RED_KEEP_LABEL}: {latest['line']}")


def _shell_item(t, shell, receipts):
    receipt = receipts.get(shell["key"], {})
    return dict(t, shell=True, report_key=shell["key"], changed=shell["since"],
                note=task_activity.shell_text(shell, time.time(), t["id"] is not None),
                read_at=receipt.get("at"), read_count=receipt.get("count", 0))


def open_items(db, rows=None):
    """Shared by the dashboard and lead inbox. Reading a report leaves it open. Given rows leave out members without a task."""
    looks = dashboard.look_tasks(db)
    receipts = read(db, "lead_reads") or {}
    activity = read(db, task_activity.KEY) or {}
    waits = read(db, "untils") or {}
    items = []
    for t in tasks.open_tasks(db) if rows is None else rows:
        nogo = t["state"] == "NOGO"
        if t["hold"] or t["state"] not in ("WAITS", "RED", "RUNNING", "NOGO") or (nogo and t["repair"]):
            continue
        if t["state"] == "RED" and t["id"] in looks:
            continue
        if shell := task_activity.task_shell(db, t, activity, waits):
            items.append(_shell_item(t, shell, receipts))
        chain = chains.source(db, t["id"]) if t["state"] == "WAITS" else None
        verdict = t["verdict_report"] if nogo else chain and chain["stopped"]
        latest = reports.by_id(db, verdict) if verdict else reports.latest(db, t["id"])
        if t["state"] == "RUNNING" and (not latest or not pending_red_keep(db, t, latest)):
            continue
        if not verdict and latest and latest["state"] not in ("QUESTION", "RED", "RED_KEEP"):
            continue
        if not verdict and reports.edited_after_report(db, t["id"]):
            continue
        key = f"report {latest['id']}" if latest else f"task {t['id']}"
        receipt = receipts.get(key, {})
        at = receipt.get("at")
        if not receipt:
            direct = loop_notices.by_key(db, key)
            at = direct["told"] if direct else None
        items.append(dict(t, report_key=key, read_at=at, read_count=receipt.get("count", int(at is not None)),
                          changed=latest["at"] if latest else t["changed"]))
    if rows is None:
        items += [_shell_item(dict(id=None, member=who, priority=2, state="RUNNING"), shell, receipts)
                  for who, shell in task_activity.free_shells(db).items()]
    return sorted(items, key=lambda t: (t["priority"], t["changed"], t["id"] or 0))


def inbox(db, unread, now, command, who):
    """Merge direct reports into the open section, retaining their file and notice id."""
    pending = {n["key"]: n for n in unread}
    rows = []
    for t in open_items(db):
        no, key = t["id"], t["report_key"]
        direct = pending.pop(key, {})
        if t.get("shell"):
            rows.append(dict(mark="STILL OPEN", key=key, task=no, member=t["member"], at=t["changed"],
                             text=t["note"], helper="", types=None))
            continue
        line = direct.get("text") or t["note"] or t["title"]
        close = (f'{command("answer", who)} {no} "<answer>"' if t["member"]
                 else f'{command("edit", who)} {no} --state READY')
        if t["state"] == "NOGO":
            line = direct.get("text") or f"NO GO: {line}"
            close = f'{command("resolve", who)} {no} --close "<reason>" or --repair N'
        age = ago(now - t["changed"])
        rows.append(dict(direct, mark="STILL OPEN", key=key, task=no, member=t["member"], at=t["changed"],
                         text=f"{line} (open {age})  {close}", helper="", types=None))
    for e in open_escalations(db):
        direct = pending.pop(e["key"], {})
        rows.append(dict(direct, mark="STILL OPEN", key=e["key"], task=None, member=e["owner"], at=e["at"], helper="",
                         types=None, text=f"{e['text']} (open {ago(now - e['at'])})  {e['close']}".rstrip()))
    return rows + list(pending.values())


def reminders(db, cfg, now):
    gap = cfg.get("limits", {}).get("open_again_minutes", 30) * 60
    if now - read(db, "last_lead_prompt", 0) < gap:
        return 0, None
    due = [t["changed"] for t in open_items(db) if not t.get("shell") and now - (t["read_at"] or t["changed"]) >= gap]
    due += [e["at"] for e in open_escalations(db) if now - e["at"] >= gap]
    return len(due), min(due, default=None)


def follows(db, no):
    lines = [f"follow-up task {i}" for i in tasks.follow_ups(db, no)]
    watch = (read(db, "untils") or {}).get(str(no))
    if watch and not watch["ended"]:
        lines.append(f"watch {watch['file']}")
    return "\n" + (", ".join(lines) or "nothing follows")


def link_checkin(db, key, shown):
    """A refreshed check-in can gain or lose lines at the truncation boundary."""
    receipts = read(db, "lead_reads") or {}
    updated = {k: dict(r) for k, r in receipts.items()}
    for receipt in updated.values():
        if receipt.get("checkin") == key:
            del receipt["checkin"]
    for b in shown:
        if b["key"].startswith(("report ", "shell-over ")):
            updated.setdefault(b["key"], {})["checkin"] = key
    updated = {k: r for k, r in updated.items() if r}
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
        receipt = receipts.get(key, {})
        if key in keys or receipt.get("checkin") in keys:
            updated[key] = dict(receipt, at=now, count=item["read_count"] + 1)
            if receipt.get("checkin") in keys:
                del updated[key]["checkin"]
        elif receipt:
            updated[key] = receipt
    if receipts != updated:
        value(db, "lead_reads", updated)
