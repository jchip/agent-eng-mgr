"""Task queue, active assignments and work history."""
from .db import col
from .tasks import LOOK


def ready(db):
    return db.execute("SELECT * FROM task WHERE state = 'READY' ORDER BY id").fetchall()


def ready_task(db, no):
    return db.execute("SELECT * FROM task WHERE id = ? AND state = 'READY'", (no,)).fetchone()


def running_count(db, priority):
    return col(db, "SELECT count(*) FROM task WHERE state = 'RUNNING' AND priority = ?", priority)[0]


def running(db, who):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND member = ? AND NOT side", (who,)).fetchone()


def side_running(db, who):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND member = ? AND side", (who,)).fetchone()


def last_task(db, who, *, include_side=False):
    """The id of the last task this member worked on, excluding side work by default."""
    row = db.execute(
        "SELECT log.task FROM log JOIN task ON task.id = log.task "
        "WHERE log.who = ? AND (? OR NOT task.side) "
        "AND (log.act IN ('started', 'answer started') "
        "     OR log.act LIKE 'DONE:%' OR log.act LIKE 'GO:%' OR log.act LIKE 'GREEN:%' "
        "     OR log.act LIKE 'RED:%' OR log.act LIKE 'RED (%' OR log.act LIKE 'NOGO:%' "
        "     OR log.act LIKE 'QUESTION:%' OR log.act LIKE 'WAIT:%' OR log.act LIKE 'handed back:%') "
        "ORDER BY log.id DESC LIMIT 1", (who, include_side)).fetchone()
    return row[0] if row else None


def side_tasks(db, who):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND side AND member = ? ORDER BY id", (who,))


def held_tasks(db, who):
    return db.execute("SELECT * FROM task WHERE hold <> '' AND member = ?", (who,))


def blocked_by_wait(db, who, typed_next):
    return db.execute(
        "SELECT 1 FROM task WHERE member = ? AND state IN ('WAITS','RED') "
        f"AND NOT (state = 'RED' AND {LOOK}) "
        "AND NOT (? AND state = 'WAITS' AND hold = '') LIMIT 1",
        (who, typed_next),
    ).fetchone() is not None


def waiting(db, who):
    waits = ("SELECT id FROM task WHERE state IN ('WAITS','RED') AND hold = '' AND member = ? "
             f"AND NOT (state = 'RED' AND {LOOK}) ORDER BY id")
    return col(db, waits, who)


def record_work(db, no, who):
    db.execute("INSERT OR IGNORE INTO worked_on VALUES (?,?)", (no, who))


def worked_on_source(db, no, who):
    return bool(col(db, "SELECT 1 FROM worked_on JOIN task_looks_at ON other = worked_on.task "
                    "WHERE task_looks_at.task = ? AND member = ?", no, who))


def reviewed_task(db, no, who):
    return bool(col(db, "SELECT 1 FROM worked_on JOIN task_looks_at ON task_looks_at.task = worked_on.task "
                    "WHERE other = ? AND member = ?", no, who))
