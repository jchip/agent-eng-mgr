"""Standalone NO GO verdicts. The v7 task CHECK keeps RED as the open storage value."""

from domain.errors import No


def ensure(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_nogo'").fetchone():
        return
    db.execute("""CREATE TABLE task_nogo (
        task INTEGER PRIMARY KEY REFERENCES task, report INTEGER NOT NULL REFERENCES report,
        repair INTEGER REFERENCES task, resolution TEXT)""")
    # Older teams already recorded the verdict separately from the task state.
    db.execute("""INSERT INTO task_nogo(task, report)
        SELECT t.id, r.id FROM task t JOIN report r ON r.task = t.id
        WHERE t.kind = 'look' AND t.state = 'RED' AND r.state = 'NOGO'
        AND NOT EXISTS (SELECT 1 FROM task_looks_at WHERE task = t.id)
        AND r.id = (SELECT max(id) FROM report WHERE task = t.id AND state IN ('NOGO','RED','GO','DONE'))""")


def with_verdict(db, row):
    if row["kind"] == "look" and row["state"] in ("RED", "DONE"):
        result = db.execute("SELECT repair, resolution, report FROM task_nogo WHERE task=?", (row["id"],)).fetchone()
        if result:
            repair, resolution, report = result
            return dict(row, state="DONE" if resolution else "NOGO", verdict="NOGO", repair=repair,
                        resolution=resolution, verdict_report=report)
    return row


def record(db, no):
    db.execute("INSERT INTO task_nogo(task, report) SELECT ?, max(id) FROM report WHERE task=?", (no, no))


def reopen(db, no):
    db.execute("DELETE FROM task_nogo WHERE task=?", (no,))


def link(db, no, repair):
    db.execute("UPDATE task_nogo SET repair=? WHERE task=?", (repair, no))


def close(db, no, reason):
    db.execute("UPDATE task_nogo SET resolution=? WHERE task=?", (reason, no))


def waiting_for(db, repair):
    return [r[0] for r in db.execute("SELECT task FROM task_nogo WHERE repair=? AND resolution IS NULL", (repair,))]


def pending(db):
    return {f"report {r[0]}" for r in db.execute("SELECT report FROM task_nogo WHERE repair IS NULL AND resolution IS NULL")}


def check_links(db):
    """A repair must remain ordinary work and be able to finish before its review."""
    if not db.execute("SELECT 1 FROM task_nogo WHERE resolution IS NULL AND repair IS NOT NULL").fetchone():
        return
    if db.execute("""SELECT 1 FROM task_nogo n JOIN task t ON n.repair=t.id WHERE n.resolution IS NULL
                     AND (t.kind='look' OR t.id IN (SELECT task FROM task_looks_at))""").fetchone():
        raise No("a repair cannot be a look task")
    if db.execute("""WITH RECURSIVE edges(task, dep) AS (
            SELECT task, after FROM needs UNION ALL
            SELECT task, repair FROM task_nogo WHERE resolution IS NULL AND repair IS NOT NULL UNION ALL
            SELECT a.task, l.task FROM task_after a JOIN task_looks_at l ON a.after=l.other
              JOIN task t ON t.id=l.task AND t.state NOT IN ('DONE','DROPPED')),
        waits(review, dep) AS (
            SELECT task, repair FROM task_nogo WHERE resolution IS NULL AND repair IS NOT NULL
            UNION SELECT review, edges.dep FROM waits JOIN edges ON edges.task=waits.dep)
        SELECT 1 FROM waits WHERE review=dep""").fetchone():
        raise No("the repair would depend on its own review")
