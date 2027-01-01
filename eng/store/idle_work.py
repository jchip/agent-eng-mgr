"""What tells work from idleness in the stored records. Reads only. The caller owns the transaction."""
from .timed import TimedRepo


def _last(db, table, where="1", column="id"):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
        return 0
    return db.execute(f"SELECT coalesce(max({column}), 0) FROM {table} WHERE {where}").fetchone()[0]


def marks(db):
    """The last of every record that work leaves. A monitor's own runs leave none, only what it told the lead."""
    return dict(log=_last(db, "log"), task=_last(db, "task"), report=_last(db, "report"), chat=_last(db, "chat_message"),
                timed=_last(db, "timed"), told=_last(db, "notice", "key LIKE 'timed %'"),
                run=_last(db, "job_run", "item NOT IN (SELECT id FROM timed WHERE kind = 'monitor')"))


def open_task(db):
    return db.execute("SELECT id, state FROM task WHERE state NOT IN ('DONE','DROPPED') ORDER BY id LIMIT 1").fetchone()


def any_ended(db):
    return db.execute("SELECT 1 FROM task WHERE state IN ('DONE','DROPPED') LIMIT 1").fetchone() is not None


def open_request(db):
    """A job, a schedule or a monitor with an end. A monitor that polls without one stands for no work."""
    for item in TimedRepo(db).items(active=True):
        trigger = item["spec"].get("trigger") or {}
        if item["kind"] != "monitor" or trigger.get("until") is not None or trigger.get("max_runs") is not None:
            return item


def unread(db, own):
    """An unread lead notice. Not the questions of this check, nor cache warnings."""
    return db.execute("SELECT 1 FROM notice WHERE told IS NULL AND types IS NULL AND key NOT LIKE ? "
                      "AND key NOT LIKE 'lead cache %' LIMIT 1", (own + "%",)).fetchone() is not None


def untyped(db):
    """Actions without a task that were never typed and that no later action of the member replaced. Old ones stay in the history."""
    return db.execute("SELECT member, key, types, at FROM notice a WHERE types IS NOT NULL AND typed IS NULL AND told IS NULL AND task IS NULL "
                      "AND NOT EXISTS (SELECT 1 FROM notice b WHERE b.member = a.member AND b.types IS NOT NULL AND b.typed > a.at)").fetchall()
