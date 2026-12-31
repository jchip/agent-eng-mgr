"""Reports, member messages and activity log queries."""
from .db import col
from .loop_activity import latest_start_entry
from .state import value


def add(db, at, no, state, who, line, file):
    return db.execute("INSERT INTO report (at, task, state, member, line, file) VALUES (?,?,?,?,?,?)",
                      (at, no, state, who, line, file)).lastrowid


def latest(db, no):
    return db.execute("SELECT id, at, state, member, line FROM report WHERE task = ? ORDER BY id DESC LIMIT 1",
                      (no,)).fetchone()


def by_id(db, rid):
    return db.execute("SELECT * FROM report WHERE id=?", (rid,)).fetchone()


def edited_after_report(db, no):
    """Use log order even when an edit and a report have the same timestamp."""
    return col(db, "SELECT act LIKE 'edited:%' FROM log WHERE task = ? AND (act LIKE 'edited:%' "
               "OR act LIKE 'RED:%' OR act LIKE 'RED (going on):%' OR act LIKE 'QUESTION:%') "
               "ORDER BY id DESC LIMIT 1", no) == [1]


def questions_and_answers(db, no):
    return db.execute("SELECT * FROM report WHERE task = ? AND state IN ('QUESTION','ANSWER') ORDER BY id", (no,))


def files(db, no):
    return col(db, "SELECT file FROM report WHERE task = ? AND file <> '' ORDER BY id", no)


def message(db, who, text):
    db.execute("INSERT INTO message (member, text) VALUES (?,?)", (who, text))


def expect_reading(db, task, who, report):
    """Remember that this member has not read this answer to its main task yet."""
    start = latest_start_entry(db, task["id"])
    if not task["side"] and start and start["who"] == who:
        receipts = value(db, "answer_receipts") or {}
        receipts[who] = dict(task=task["id"], report=report, start=start["id"], read=False)
        value(db, "answer_receipts", receipts)


def messages(db, who):
    return col(db, "SELECT text FROM message WHERE member = ? ORDER BY id", who)


def clear_messages(db, who):
    db.execute("DELETE FROM message WHERE member = ?", (who,))
    receipts = value(db, "answer_receipts") or {}
    if who in receipts and not receipts[who]["read"]:
        receipts[who]["read"] = True
        value(db, "answer_receipts", receipts)


def log_action(db, at, who, no, act):
    return db.execute("INSERT INTO log (at, who, task, act) VALUES (?,?,?,?)", (at, who, no, act)).lastrowid


def log(db, no):
    return db.execute("SELECT * FROM log WHERE task = ? ORDER BY id", (no,))


def since_start(db, no, act):
    return col(db, "SELECT act FROM log WHERE task = ? AND act IN ('started', ?) ORDER BY id DESC LIMIT 1",
               no, act) == [act]


def events(db, no):
    events = [(r["at"], r["id"], "start", r["who"]) for r in
              db.execute("SELECT * FROM log WHERE task = ? AND act = 'started'", (no,))]
    events += [(r["at"], r["id"], "back", r["who"]) for r in
               db.execute("SELECT * FROM log WHERE task = ? AND act LIKE 'handed back:%'", (no,))]
    events += [(r["at"], r["id"], r["state"], r["member"]) for r in
               db.execute("SELECT * FROM report WHERE task = ? AND state <> 'GREEN'", (no,))]
    return sorted(events)


def first_log_time(db, default):
    return col(db, "SELECT coalesce(min(at), ?) FROM log", default)[0]


def done_count(db, who, since):
    return col(db, "SELECT count(DISTINCT task) FROM report WHERE state IN ('DONE','GO') "
               "AND member = ? AND at >= ?", who, since)[0]


def notice_count(db, since, who=None):
    if who is None:
        return col(db, "SELECT count(*) FROM notice WHERE types IS NULL AND at >= ?", since)[0]
    return col(db, "SELECT count(*) FROM notice WHERE types IS NULL AND member = ? AND at >= ?", who, since)[0]
