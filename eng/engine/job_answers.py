"""What the owner or the lead answered about one run of a job."""
from domain.errors import No
from store.state import value
from store.timed import TimedRepo


def record(db, item, op, now, reason="", eta=None):
    """Keep one answer per run token. `eta` is the time still needed from now. Returns the saved answer."""
    token = item["last"]["token"]
    current = {r["last"].get("token") for r in TimedRepo(db).items("job")}
    answers = {k: v for k, v in (value(db, "job_answers") or {}).items() if k in current}
    answer = {"op": op, "at": now, "reason": reason}
    revised = now + eta if eta else answers.get(token, {}).get("eta_at")
    if revised:
        answer["eta_at"] = revised
    value(db, "job_answers", {**answers, token: answer})
    return answer


def running(item, what):
    if item["status"] != "running":
        raise No(f"cannot {what} while {item['status']}")
    return item
