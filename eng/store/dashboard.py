"""Read-only task history for a dashboard snapshot."""
from .db import col


def done_since(db, since):
    return [dict(t) for t in db.execute(
        "SELECT * FROM task WHERE state = 'DONE' AND changed >= ? ORDER BY changed DESC", (since,))]


def look_tasks(db):
    return set(col(db, "SELECT id FROM task WHERE kind = 'look' OR id IN (SELECT task FROM task_looks_at)"))
