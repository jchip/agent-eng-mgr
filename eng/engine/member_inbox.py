"""Member inbox warnings and the exact items checked before a wake is sent."""
from store import chat_eligible
from . import task_activity


def fields(db, who, now):
    alert = task_activity.shell_alert(db, who, now)
    return {"command_warning": {"text": alert["text"], "task": alert["task"]}} if alert else {}


def token(db, who, now):
    items = chat_eligible.items(db, who)
    alert = task_activity.shell_alert(db, who, now)
    if alert:
        items.append(["shell", alert["key"]])
    return items


def covered(entry, items):
    """Items this member may already have been prompted to read."""
    if entry.get("status") not in ("sent", "uncertain"):
        return entry.get("covered", [])
    previous = entry.get("token")
    if isinstance(previous, str):  # A wake persisted before command warnings.
        chat = [item for item in items if item[0] != "shell"]
        return chat if chat_eligible.digest(chat) == previous else []
    return previous or []
