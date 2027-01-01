"""Notice storage for the loop. The caller owns the transaction."""
from .db import col
from .state import value


def keys(db):
    return col(db, "SELECT key FROM notice")


def latest_round_gap(db):
    row = db.execute("SELECT text FROM notice WHERE key LIKE 'engine gap %' AND told IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else None


def exists(db, key):
    return db.execute("SELECT 1 FROM notice WHERE key = ?", (key,)).fetchone() is not None


def was_typed(db, key):
    return db.execute("SELECT 1 FROM notice WHERE key = ? AND typed IS NOT NULL", (key,)).fetchone() is not None


def failed_wake(db, who, wakes):
    """(id, text, told) of the failed delivery of this member's unread timed wake, or None. A busy member is no failure."""
    if who not in wakes:
        return None
    last = db.execute("SELECT key FROM notice WHERE member=? AND key LIKE 'timed wake %' ORDER BY id DESC LIMIT 1", (who,)).fetchone()
    key = wakes[who] or (last and last[0])          # a claimed or typed wake keeps its place without its key
    row = key and db.execute("SELECT id, text, told FROM notice WHERE key=?", (f"not typed {key}",)).fetchone()
    return tuple(row) if row else None


def undelivered(db, refused):
    """Untyped actions whose delivery was refused or not confirmed, with the latest reason. 'not typed' ends the tries."""
    return db.execute("SELECT a.*, coalesce(f.text, r.text) AS why FROM notice a LEFT JOIN notice r ON r.key = ? || a.key "
                      "LEFT JOIN notice f ON f.key = 'not typed ' || a.key WHERE a.types IS NOT NULL AND a.typed IS NULL "
                      "AND a.told IS NULL AND coalesce(r.id, f.id) IS NOT NULL ORDER BY a.id", (refused,)).fetchall()


def reword(db, key, text):
    db.execute("UPDATE notice SET text = ? WHERE key = ?", (text, key))


def settle(db, refused, at, *, who=None, key=None):
    """Drop unread refusals once this line arrived, or once the member asked for its work itself."""
    chosen = "member = ? AND types = 'next'" if key is None else "key = ?"
    keys = col(db, f"SELECT key FROM notice WHERE {chosen} AND (typed IS NOT NULL OR told IS NULL) "
                   "AND ? || key IN (SELECT key FROM notice)", who if key is None else key, refused)
    db.executemany("UPDATE notice SET told = ? WHERE key IN (?, ?) AND told IS NULL", ((at, k, refused + k) for k in keys))


def typed_at(db, key):
    row = db.execute("SELECT typed FROM notice WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def by_key(db, key):
    return db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone()


def by_id(db, notice_id):
    return db.execute("SELECT * FROM notice WHERE id = ?", (notice_id,)).fetchone()


def latest_typed(db, who, *types):
    marks = ",".join("?" for _ in types)
    return db.execute(f"SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types IN ({marks})",
                      (who, *types)).fetchone()[0]


def latest_work_prompt(db, who):
    return db.execute("SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = 'next' "
                      "AND key NOT LIKE 'idle-resume %' AND key NOT LIKE 'remind %'", (who,)).fetchone()[0]


def latest_typed_since(db, who, kind, after):
    return db.execute("SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ? AND typed >= ?",
                      (who, kind, after)).fetchone()[0]


def last_task_delivery(db, who, kind, task, after, *, skip_next, after_notice=0):
    key_filter = "AND key NOT LIKE 'next %'" if skip_next else ""
    return db.execute(f"SELECT max(typed) FROM notice WHERE member = ? AND types = ? AND task IS ? {key_filter} AND typed > ? AND id > ?",
                      (who, kind, task, after, after_notice)).fetchone()[0]


def failed_handout(db, who, task, after, after_notice):
    """A sender failure without proof that it pressed no Enter fences the handout."""
    return db.execute("""SELECT 1 FROM notice n JOIN notice failure ON failure.key = 'not typed ' || n.key
                         WHERE n.member = ? AND n.task = ? AND n.typed IS NULL AND n.id > ? AND failure.at >= ?
                         AND (n.key LIKE 'next %' OR n.key LIKE 'side %') LIMIT 1""",
                      (who, task, after_notice, after)).fetchone() is not None


def delivery_counts(db, since):
    return db.execute("SELECT types, count(*) FROM notice WHERE typed > ? AND types IS NOT NULL GROUP BY types ORDER BY types",
                      (since,)).fetchall()


def insert(db, at, notice):
    return db.execute("""INSERT OR IGNORE INTO notice (at, mark, key, member, task, text, helper, types)
                      VALUES (:at, :mark, :key, :member, :task, :text, :helper, :types)""",
                      {"at": at, **notice}).rowcount


def mark_typed(db, notice_id, at):
    db.execute("UPDATE notice SET typed = ?, told = ? WHERE id = ?", (at, at, notice_id))


def claim_transcript_toggle(db, notice_id):
    key = "claude_transcript_toggles"
    attempted = set(value(db, key) or ())
    if notice_id in attempted:
        return False
    attempted.add(notice_id)
    pending = col(db, "SELECT id FROM notice WHERE types IS NOT NULL AND typed IS NULL")
    value(db, key, sorted(attempted.intersection(pending)))
    return True


def commit_delivery(db):
    """Commit the delivery fence before yielding to the action."""
    db.execute("COMMIT")


def mark_actions_told(db, at):
    db.execute("UPDATE notice SET told = ? WHERE types IS NOT NULL AND told IS NULL", (at,))


def unread(db, *, live):
    actions = " AND types IS NULL" if live else ""
    return db.execute(f"SELECT * FROM notice WHERE told IS NULL{actions} ORDER BY mark = 'LATER', mark = 'ACT', id")


def mark_told(db, notice_id, at):
    db.execute("UPDATE notice SET told = ? WHERE id = ?", (at, notice_id))


def postpone(db, notice_id):
    db.execute("UPDATE notice SET mark = 'LATER' WHERE id = ? AND told IS NULL", (notice_id,))


def revise(db, notice_id, text):
    db.execute("UPDATE notice SET text = ? WHERE id = ? AND told IS NULL", (text, notice_id))
