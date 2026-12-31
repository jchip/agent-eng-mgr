"""Optional task constraints in the team database, independent of loop state."""
from . import chains, reviews


def ensure(db):
    reviews.ensure(db)
    chains.ensure(db)
    db.execute("""CREATE TABLE IF NOT EXISTS task_assignment (
        task INTEGER PRIMARY KEY REFERENCES task(id) ON DELETE CASCADE,
        seniority TEXT, returning_to TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS task_before (
        task INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
        other INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE, PRIMARY KEY (task, other))""")


def minimum(db, no):
    row = db.execute("SELECT seniority FROM task_assignment WHERE task = ?", (no,)).fetchone()
    return row[0] if row else None


def require(db, no, rank):
    db.execute("INSERT INTO task_assignment(task, seniority) VALUES (?, ?) "
               "ON CONFLICT(task) DO UPDATE SET seniority = excluded.seniority", (no, rank or None))


def returning(db, no, who):
    return db.execute("SELECT 1 FROM task_assignment WHERE task = ? AND returning_to = ?", (no, who)).fetchone()


def mark_return(db, no, who):
    if who:
        db.execute("INSERT INTO task_assignment(task, returning_to) VALUES (?, ?) "
                   "ON CONFLICT(task) DO UPDATE SET returning_to = excluded.returning_to", (no, who))
    else:
        db.execute("UPDATE task_assignment SET returning_to = NULL WHERE task = ?", (no,))


def order(db):
    """All (task, other) pairs where the lead put task before other."""
    return {tuple(row) for row in db.execute("SELECT task, other FROM task_before")}


def later(db, no):
    return {row[0] for row in db.execute("SELECT other FROM task_before WHERE task = ?", (no,))}


def move_before(db, no, other):
    """The newest move wins. Implied pairs are stored too, so the order survives when a task between them ends."""
    after = ({other} | later(db, other)) - {no}
    db.executemany("DELETE FROM task_before WHERE task = ? AND other = ?", [(n, no) for n in after])
    first = [no, *(row[0] for row in db.execute("SELECT task FROM task_before WHERE other = ?", (no,)))]
    db.executemany("INSERT OR IGNORE INTO task_before VALUES (?, ?)", [(a, b) for a in first for b in after])


def forget_order(db, no):
    db.execute("DELETE FROM task_before WHERE ? IN (task, other)", (no,))
