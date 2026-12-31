"""Task, dependency, and assignment lookups used by the loop."""
from .db import col


OPEN = "state NOT IN ('DONE','DROPPED')"
LOOK = "(kind = 'look' OR id IN (SELECT task FROM task_looks_at))"
WAITING = f"state IN ('WAITS','RED') AND NOT (state = 'RED' AND {LOOK})"


def find(db, task):
    return db.execute("SELECT * FROM task WHERE id = ?", (task,)).fetchone()


def due(db, task):
    row = db.execute("SELECT due FROM task WHERE id = ?", (task,)).fetchone()
    return row[0] if row else None


def owner(db, task):
    row = db.execute("SELECT member FROM task WHERE id = ?", (task,)).fetchone()
    return row[0] if row else None


def dispatch_target(db, task):
    return db.execute("SELECT state, member, side FROM task WHERE id = ?", (task,)).fetchone()


def ready_tasks(db, *, ordered=False):
    order = " ORDER BY id" if ordered else ""
    return db.execute("SELECT * FROM task WHERE state = 'READY'" + order).fetchall()


def ready_at_priority(db, priority):
    return db.execute("SELECT * FROM task WHERE state = 'READY' AND priority = ? ORDER BY id", (priority,)).fetchall()


def ready_through_priority(db, priority):
    return db.execute("SELECT * FROM task WHERE state = 'READY' AND priority <= ? ORDER BY id", (priority,)).fetchall()


def running_tasks(db):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' ORDER BY id").fetchall()


def overdue_tasks(db, now):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND due < ?", (now,)).fetchall()


def timed_ready(db, before, *, main_only=False):
    side = " AND NOT side" if main_only else ""
    return db.execute(f"SELECT * FROM task WHERE state = 'READY'{side} AND not_before IS NOT NULL AND not_before <= ? "
                      "ORDER BY priority, not_before, id", (before,)).fetchall()


def machines(db, task, *, ordered=False):
    order = " ORDER BY machine" if ordered else ""
    return col(db, "SELECT machine FROM task_machine WHERE task = ?" + order, task)


def ready_for_machine(db, machine):
    return col(db, "SELECT id FROM task JOIN task_machine ON task = id WHERE state = 'READY' AND machine = ?", machine)


def needs(db, task):
    return col(db, "SELECT after FROM needs WHERE task = ?", task)


def looks_at(db, task):
    return col(db, "SELECT other FROM task_looks_at WHERE task = ?", task)


def has_open_review(db, task):
    return db.execute(f"SELECT 1 FROM task JOIN task_looks_at ON task = id WHERE other = ? AND {OPEN} LIMIT 1",
                      (task,)).fetchone() is not None


def timed_dependent_due(db, tasks, before):
    marks = ",".join("?" for _ in tasks)
    return db.execute(f"SELECT id FROM task JOIN needs ON task = id WHERE after IN ({marks}) "
                      f"AND {OPEN} AND not_before IS NOT NULL AND not_before <= ? LIMIT 1",
                      (*tasks, before)).fetchone() is not None


def running_at_priority(db, priority):
    return db.execute("SELECT count(*) FROM task WHERE state = 'RUNNING' AND priority = ?", (priority,)).fetchone()[0]


def follow_ups(db, task):
    return db.execute("SELECT * FROM task WHERE continues = ? AND state IN ('READY', 'WAITS')", (task,)).fetchall()


def context_reviews(db, task):
    return col(db, "SELECT id FROM task JOIN task_looks_at ON task = id "
                   "WHERE other = ? AND state IN ('READY', 'RUNNING', 'WAITS') LIMIT 1", task)


def waiting_for_member(db, who, *, skip_questions=False):
    return db.execute(f"SELECT * FROM task WHERE member = ? AND {WAITING} "
                      "AND NOT (? AND state = 'WAITS' AND hold = '') ORDER BY hold = '', id",
                      (who, skip_questions)).fetchone()


def waits_with(db, task, who):
    """Whether this task waits for an answer with this member."""
    return db.execute(f"SELECT 1 FROM task WHERE id = ? AND member = ? AND {WAITING}",
                      (task, who)).fetchone() is not None


def member_has_waiting_work(db, who):
    return db.execute(f"SELECT 1 FROM task WHERE member = ? AND {WAITING} LIMIT 1", (who,)).fetchone() is not None


def has_open_question(db, who):
    return db.execute("SELECT 1 FROM task WHERE member = ? AND state = 'WAITS' AND hold = '' LIMIT 1",
                      (who,)).fetchone() is not None


def member_question(db, who):
    return db.execute(f"SELECT * FROM task WHERE member = ? AND hold = '' AND {WAITING} ORDER BY id", (who,)).fetchone()


def member_stopped(db, who):
    return db.execute("SELECT * FROM task WHERE member = ? AND hold <> '' ORDER BY id", (who,)).fetchone()


def pending_work(db, *, ordered=False):
    order = " ORDER BY priority, id" if ordered else ""
    return db.execute("SELECT * FROM task WHERE state IN ('WAITS', 'READY')" + order).fetchall()


def open_decisions(db):
    return db.execute(f"SELECT * FROM task WHERE hold = '' AND {WAITING} ORDER BY priority, id").fetchall()


def needs_review_soon(db, now, before):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND needs_look = 1 AND due > ? AND due <= ? ORDER BY due",
                      (now, before)).fetchall()


def worked_on(db, task, who):
    return db.execute("SELECT 1 FROM worked_on WHERE task = ? AND member = ?", (task, who)).fetchone() is not None


def is_review_conflict(db, task, who, *, reviewing):
    linked, target = ("other", "task_looks_at.task") if reviewing else ("task_looks_at.task", "other")
    return db.execute(f"SELECT 1 FROM worked_on JOIN task_looks_at ON {linked} = worked_on.task "
                      f"WHERE {target} = ? AND member = ?", (task, who)).fetchone() is not None


def dependent_counts(db):
    return db.execute(f"SELECT after, count(*) AS c FROM needs JOIN task ON task = id "
                      f"WHERE {OPEN} GROUP BY after ORDER BY c DESC, after").fetchall()


def priority_dependents(db, task):
    return col(db, "SELECT id FROM task JOIN task_after ON task = id WHERE after = ? AND priority = 1 "
                   "AND state IN ('READY','WAITS','RED')", task)


def ids_in_state(db, state):
    return col(db, "SELECT id FROM task WHERE state = ? ORDER BY id", state)


def next_running_deadline(db, now, before):
    return db.execute("SELECT id, due FROM task WHERE state = 'RUNNING' AND due > ? AND due <= ? ORDER BY due",
                      (now, before)).fetchone()
