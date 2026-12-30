"""Task links and name history affected by a team change."""
from .db import col

OPEN_TASK = "state NOT IN ('DONE','DROPPED')"


def transfer_rules(db, member, to):
    db.execute("INSERT OR IGNORE INTO task_who SELECT task, ?, what FROM task_who WHERE who = ?", (to, member))
    db.execute("DELETE FROM task_who WHERE who = ?", (member,))


def remove_open_exclusions(db, member):
    ids = col(db, "SELECT task FROM task_who JOIN task ON task = id WHERE who = ? AND what = 'never' "
              f"AND {OPEN_TASK} ORDER BY task", member)
    if ids:
        db.execute("DELETE FROM task_who WHERE who = ? AND what = 'never' "
                   f"AND task IN (SELECT id FROM task WHERE {OPEN_TASK})", (member,))
    return ids


def open_tasks(db, member):
    return db.execute(f"SELECT * FROM task WHERE member = ? AND {OPEN_TASK} ORDER BY id", (member,)).fetchall()


def update_old_names(db, before, after):
    db.executemany("INSERT OR IGNORE INTO old_name VALUES (?, ?)",
                   ((m["name"], who) for who, m in before.items() if who not in after or after[who]["name"] != m["name"]))
    db.executemany("DELETE FROM old_name WHERE name = ? AND member = ?",
                   ((m["name"], who) for who, m in after.items()))
