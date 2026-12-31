"""Report, task history, and inbox lookups used by the loop."""
from .db import col, note
from .state import value

_REOPEN = "reopened after notice "


def previous_rejections(db, report, related):
    if related:
        marks = ",".join("?" for _ in related)
        return db.execute(
            "SELECT count(*) FROM report WHERE id < ? AND state IN ('NOGO','RED') "
            f"AND (task = ? OR task IN (SELECT task FROM task_looks_at WHERE other IN ({marks})))",
            (report["id"], report["task"], *related),
        ).fetchone()[0]
    return db.execute("SELECT count(*) FROM report WHERE id < ? AND state IN ('NOGO','RED') AND task = ?",
                      (report["id"], report["task"])).fetchone()[0]


def unnotified_reports(db):
    return db.execute("""SELECT report.*, kind, priority, title, e.reason AS chain_reason
                      FROM report JOIN task ON task.id = task LEFT JOIN chain_event e ON e.report=report.id
                      WHERE (e.reason IS NULL OR e.reason<>'') AND report.state NOT IN ('ANSWER', 'ANSWER_KEEP')
                      AND 'report ' || report.id NOT IN (SELECT key FROM notice) ORDER BY report.id""").fetchall()


def duplicate_reports(db, report, since):
    return col(db, "SELECT id FROM report AS old WHERE id < ? AND task = ? AND state = ? AND member = ? AND line = ? "
                   "AND file = ? AND at >= ? AND NOT EXISTS (SELECT 1 FROM log WHERE task = old.task "
                   "AND act = 'started' AND at > old.at AND at <= ?) "
                   "AND NOT EXISTS (SELECT 1 FROM report WHERE old.state = 'RED_KEEP' AND task = old.task "
                   "AND state = 'ANSWER_KEEP' AND id > old.id AND id < ?)",
               report["id"], report["task"], report["state"], report["member"], report["line"],
               report["file"], since, report["at"], report["id"])


def completed_report(db, task, who, since):
    row = db.execute("SELECT state FROM report WHERE task = ? AND member = ? AND state IN ('DONE','GO') AND at >= ? LIMIT 1",
                     (task, who, since)).fetchone()
    return row[0] if row else None


def latest_start(db, task, *, include_answer=False):
    acts = "act IN ('started', 'answer started')" if include_answer else "act = 'started'"
    return db.execute(f"SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND {acts}", (task,)).fetchone()[0]


def latest_start_entry(db, task):
    return db.execute("SELECT id, who, act FROM log WHERE task = ? AND act IN ('started', 'answer started') "
                      "ORDER BY id DESC LIMIT 1", (task,)).fetchone()


def member_start_including_answers(db, task, who):
    return db.execute("SELECT max(at) FROM log WHERE task = ? AND who = ? AND act IN ('started', 'answer started')",
                      (task, who)).fetchone()[0]


def member_start(db, task, who):
    return col(db, "SELECT at FROM log WHERE task = ? AND who = ? AND act = 'started' ORDER BY id DESC LIMIT 1",
               task, who)


def handed_back_since(db, task, who, since):
    return db.execute("SELECT 1 FROM log WHERE task = ? AND who = ? AND act LIKE 'handed back:%' AND at >= ? LIMIT 1",
                      (task, who, since)).fetchone() is not None


def member_started_after(db, who, after):
    return db.execute("SELECT 1 FROM log WHERE who = ? AND act = 'started' AND at > ? LIMIT 1",
                      (who, after)).fetchone() is not None


def member_work_times(db, who):
    started = db.execute("SELECT max(at) FROM log WHERE who = ? AND task IS NOT NULL AND act = 'started'", (who,)).fetchone()[0]
    reported = db.execute("SELECT max(at) FROM report WHERE member = ? AND state NOT IN ('ANSWER', 'ANSWER_KEEP')", (who,)).fetchone()[0]
    return started or 0, reported or 0


def latest_member_work(db, who):
    """The last task start, answer, log wait or report. Saves and deferrals only keep context."""
    return db.execute("""SELECT coalesce(max(at), 0) FROM (
                      SELECT at FROM log WHERE who = :who AND task IS NOT NULL
                      AND (act IN ('started', 'answer started') OR act LIKE 'waits for %')
                      UNION ALL SELECT at FROM report WHERE member = :who)""", {"who": who}).fetchone()[0]


def latest_member_report(db, task, who, since):
    return db.execute("SELECT state, file, at FROM report WHERE task = ? AND member = ? AND at >= ? ORDER BY id DESC LIMIT 1",
                      (task, who, since)).fetchone()


def report_files_since(db, task, since):
    return db.execute("SELECT file FROM report WHERE task = ? AND at >= ?", (task, since)).fetchall()


def latest_report(db, task):
    return db.execute("SELECT state, at, line FROM report WHERE task = ? ORDER BY id DESC LIMIT 1", (task,)).fetchone()


def latest_outcome(db, task):
    """The latest report or answer. GREEN changes nothing, so it does not count."""
    return db.execute("SELECT id, state FROM report WHERE task = ? AND state <> 'GREEN' ORDER BY id DESC LIMIT 1", (task,)).fetchone()


def runs_with(db, task, who):
    return db.execute("SELECT 1 FROM task WHERE id = ? AND member = ? AND state = 'RUNNING' AND hold = ''",
                      (task, who)).fetchone() is not None


def answer_for(db, task, who):
    """The latest answer for this recipient and run, ordered by durable row IDs."""
    last = latest_start_entry(db, task)
    report = db.execute("SELECT id, state FROM report WHERE task = ? ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    if not last or last["who"] != who or not report:
        return None
    receipt = (value(db, "answer_receipts") or {}).get(who) or {}
    known = (receipt.get("task"), receipt.get("report"), receipt.get("start")) == (task, report["id"], last["id"])
    if ((report["state"] == "ANSWER_KEEP" and known and runs_with(db, task, who))
            or (report["state"] == "ANSWER" and last["act"] == "answer started")):
        return dict(report, read=known and receipt["read"], key=f"answer {who} {task} {report['id']}")


def answer_unread(db, n):
    """False when the answer behind this wake was read, replaced or is no longer for this member."""
    answer = answer_for(db, n["task"], n["member"])
    return bool(answer and not answer["read"] and answer["key"] == n["key"] and runs_with(db, n["task"], n["member"]))


def latest_answer(db, task):
    return db.execute("SELECT coalesce(max(at), 0) FROM report WHERE task = ? AND state IN ('ANSWER','ANSWER_KEEP')",
                      (task,)).fetchone()[0]


def latest_return(db, task):
    return db.execute("SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act LIKE 'back to %'",
                      (task,)).fetchone()[0]


def record_reopen(db, who, task):
    """Fence the old run at the last notice already created for this task."""
    cutoff = db.execute("SELECT coalesce(max(id), 0) FROM notice WHERE task = ?", (task,)).fetchone()[0]
    note(db, who, task, f"{_REOPEN}{cutoff}")


def reopened_after(db, task):
    row = db.execute("SELECT substr(act, ?) FROM log WHERE task = ? AND act LIKE ? ORDER BY id DESC LIMIT 1",
                     (len(_REOPEN) + 1, task, _REOPEN + "%")).fetchone()
    return int(row[0]) if row else 0


def recent_lead_edit(db, leads, since):
    marks = ",".join("?" for _ in leads)
    return db.execute(f"SELECT max(at) FROM log WHERE who IN ({marks}) AND (act = 'added' OR act LIKE 'edited:%') AND at > ?",
                      (*leads, since)).fetchone()[0]


def has_clear_message(db, who):
    return db.execute("SELECT 1 FROM message WHERE member = ? AND text LIKE 'Your context was cleared%' LIMIT 1",
                      (who,)).fetchone() is not None


def old_names(db, who):
    return col(db, "SELECT name FROM old_name WHERE member = ?", who)
