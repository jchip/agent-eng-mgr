"""Today's lead wake counts. The window is the local calendar day."""
from datetime import datetime

KINDS = ("notice", "retry", "cache", "chat")


def day(now):
    return datetime.fromtimestamp(now).strftime("%Y-%m-%d")


def day_start(now):
    return datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def counted(saved, now, who, kind):
    """A copy of the saved counts with one more delivered wake."""
    leads = dict(saved.get("leads", {})) if saved and saved.get("day") == day(now) else {}
    leads[who] = {**leads.get(who, {}), kind: leads.get(who, {}).get(kind, 0) + 1}
    return {"day": day(now), "leads": leads}
