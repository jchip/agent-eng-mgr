"""Stored notice history and the lead's unread inbox."""

UNREAD = "told IS NULL AND (? OR types IS NULL)"


def typed_history(db):
    return [dict(n) for n in db.execute("SELECT * FROM notice WHERE typed IS NOT NULL ORDER BY typed DESC, id DESC")]


def waiting(db, include_actions, later_cutoff):
    count, oldest = db.execute(f"SELECT count(*), min(at) FROM notice WHERE {UNREAD} "
                               "AND key NOT LIKE 'lead cache %' AND (mark <> 'LATER' OR at <= ?)", (include_actions, later_cutoff)).fetchone()
    return count, oldest


def unread(db, include_actions):
    return [dict(n) for n in db.execute(f"SELECT * FROM notice WHERE {UNREAD} ORDER BY mark = 'LATER', mark = 'ACT', id",
                                       (include_actions,))]


def mark_read(db, ids, now):
    db.executemany("UPDATE notice SET told = ? WHERE id = ?", ((now, id_) for id_ in ids))


def retire_action(db, action, now):
    db.execute("UPDATE notice SET told = ? WHERE types = ? AND told IS NULL", (now, action))


def retire_key(db, key, now):
    db.execute("UPDATE notice SET told = ? WHERE key = ? AND told IS NULL", (now, key))
