"""Automatic reviews and the disposition of each report, committed with its task."""
from domain.errors import No


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS task_chain (
        task INTEGER PRIMARY KEY REFERENCES task, template TEXT NOT NULL, branch TEXT NOT NULL,
        rounds INTEGER NOT NULL, follow INTEGER REFERENCES task, review INTEGER UNIQUE REFERENCES task,
        round INTEGER NOT NULL DEFAULT 0, stopped INTEGER REFERENCES report)""")
    db.execute("""CREATE TABLE IF NOT EXISTS chain_event (
        report INTEGER PRIMARY KEY REFERENCES report, reason TEXT NOT NULL)""")


def create(db, no, template, branch, rounds):
    db.execute("INSERT INTO task_chain(task,template,branch,rounds) VALUES (?,?,?,?)", (no, template, branch, rounds))


def follow(db, no, target):
    db.execute("UPDATE task_chain SET follow=? WHERE task=?", (target, no))
    db.execute("INSERT OR IGNORE INTO task_after VALUES (?,?)", (target, no))


def source(db, no):
    return db.execute("SELECT * FROM task_chain WHERE task=?", (no,)).fetchone()


def reviewing(db, no):
    return db.execute("SELECT * FROM task_chain WHERE review=?", (no,)).fetchone()


def follows(db, no):
    return db.execute("SELECT 1 FROM task_chain WHERE follow=?", (no,)).fetchone()


def started(db, no):
    return db.execute("SELECT 1 FROM worked_on WHERE task=?", (no,)).fetchone()


def advance(db, no, review):
    db.execute("UPDATE task_chain SET review=?, round=round+1 WHERE task=?", (review, no))


def stop(db, no, report):
    db.execute("UPDATE task_chain SET stopped=? WHERE task=?", (report, no))


def resume(db, no):
    db.execute("UPDATE task_chain SET stopped=NULL, round=0 WHERE task=?", (no,))


def event(db, report, reason):
    db.execute("INSERT INTO chain_event VALUES (?,?)", (report, reason))


def check(db):
    """Keep automatic reviews independent and the GO prerequisite intact across edits."""
    if not db.execute("SELECT 1 FROM task_chain").fetchone():
        return
    if db.execute("""SELECT 1 FROM task_chain c JOIN task w ON w.id=c.task
        LEFT JOIN task r ON r.id=c.review
        WHERE w.kind='look' OR NOT w.needs_look OR r.kind<>'look' OR r.needs_look
        OR EXISTS (SELECT 1 FROM task_looks_at l WHERE l.task=c.task
            OR (l.other=c.task AND l.task IS NOT c.review) OR (l.task=c.review AND l.other<>c.task))
        OR (c.review IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM task_looks_at l WHERE l.task=c.review AND l.other=c.task))""").fetchone():
        raise No("an automatic review must look only at its original work")
    if db.execute("""SELECT 1 FROM task_chain c JOIN task f ON f.id=c.follow
        LEFT JOIN task r ON r.id=c.review WHERE f.state<>'DROPPED' AND
        (r.state='DROPPED' OR NOT EXISTS (SELECT 1 FROM task_after WHERE task=c.follow AND after=c.task))""").fetchone():
        raise No("the follow-up needs its automatic review GO")
    # --after also waits for open looks. Include this implicit edge when checking a reverse link.
    if db.execute("""WITH RECURSIVE edges(task, dep) AS (
        SELECT task, after FROM needs UNION SELECT a.task, l.task FROM task_after a
            JOIN task_looks_at l ON l.other=a.after JOIN task t ON t.id=l.task AND t.state<>'DROPPED'),
        waits(first, dep) AS (SELECT c.follow, e.dep FROM task_chain c JOIN edges e ON e.task=c.follow
            UNION SELECT first, edges.dep FROM waits JOIN edges ON edges.task=waits.dep)
        SELECT 1 FROM waits WHERE first=dep""").fetchone():
        raise No("the follow-up would wait for itself")
