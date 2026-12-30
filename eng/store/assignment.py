"""Optional task constraints in the team database, independent of loop state."""


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS task_assignment (
        task INTEGER PRIMARY KEY REFERENCES task(id) ON DELETE CASCADE,
        seniority TEXT, returning_to TEXT)""")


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
