"""Stored notice history and the lead's unread inbox."""

UNREAD = "told IS NULL AND (? OR types IS NULL)"


def typed_history(db):
    return [dict(n) for n in db.execute("SELECT * FROM notice WHERE typed IS NOT NULL ORDER BY typed DESC, id DESC")]


def _timed_filter(db, held):
    if not held or not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'job_run'").fetchone():
        return "", ()
    args = ",".join("?" for _ in held)
    return (f" AND key NOT IN (SELECT 'timed ' || token FROM job_run JOIN timed ON timed.id = job_run.item "
            f"WHERE token IS NOT NULL AND owner IN ({args}))"), held


def waiting(db, include_actions, later_cutoff, *, held=()):
    excludes, params = _timed_filter(db, held)
    return tuple(db.execute(f"SELECT count(*), min(at) FROM notice WHERE {UNREAD} "
                            f"AND key NOT LIKE 'lead cache %' AND (mark <> 'LATER' OR at <= ?){excludes}",
                            (include_actions, later_cutoff, *params)).fetchone())


def unread(db, include_actions, *, held=()):
    excludes, params = _timed_filter(db, held)
    return [dict(n) for n in db.execute(f"SELECT * FROM notice WHERE {UNREAD}{excludes} "
                                       "ORDER BY mark = 'LATER', mark = 'ACT', id", (include_actions, *params))]


def mark_read(db, ids, now):
    db.executemany("UPDATE notice SET told = ? WHERE id = ?", ((now, id_) for id_ in ids))


def retire_action(db, action, now):
    db.execute("UPDATE notice SET told = ? WHERE types = ? AND told IS NULL", (now, action))


def retire_key(db, key, now):
    db.execute("UPDATE notice SET told = ? WHERE key = ? AND told IS NULL", (now, key))
