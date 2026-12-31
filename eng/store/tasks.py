"""Task records, membership restrictions and dependency links."""
from domain.errors import No
from . import reviews
from .db import col, get

LINKS = {"after": ("task_after", "after"), "look_at": ("task_looks_at", "other"),
         "machines": ("task_machine", "machine")}
OPEN = "state NOT IN ('DONE','DROPPED')"
LOOK = "(kind = 'look' OR id IN (SELECT task FROM task_looks_at))"


def owner(db, no):
    return db.execute("SELECT id, member FROM task WHERE id = ?", (no,)).fetchone()


def all_tasks(db):
    return db.execute("SELECT * FROM task").fetchall()


def open_tasks(db, *, ordered=False):
    order = " ORDER BY state, side, priority, id" if ordered else ""
    return [reviews.with_verdict(db, t) for t in db.execute(f"SELECT * FROM task WHERE {OPEN}{order}")]


def ended_counts(db):
    return dict(db.execute(f"SELECT state, count(*) FROM task WHERE NOT ({OPEN}) GROUP BY state"))


def old_members(db, name):
    return col(db, "SELECT member FROM old_name WHERE name = ?", name)


def named_members(db, no):
    return col(db, "SELECT DISTINCT who FROM task_who WHERE task = ?", no)


def names(db, no, what):
    return col(db, "SELECT who FROM task_who WHERE task = ? AND what = ? ORDER BY who", no, what)


def exclude(db, no, who):
    db.execute("INSERT OR IGNORE INTO task_who VALUES (?,?,'never')", (no, who))


def linked(db, no, key):
    table, column = LINKS[key]
    return col(db, f"SELECT {column} FROM {table} WHERE task = ?", no)


def prerequisites(db, no):
    return col(db, "SELECT after FROM needs WHERE task = ?", no)


def open_dependents(db, no):
    return col(db, f"SELECT id FROM task JOIN needs ON task = id WHERE after = ? AND {OPEN}", no)


def follow_ups(db, no):
    return col(db, f"SELECT id FROM task WHERE {OPEN} AND "
               "(continues = ? OR id IN (SELECT task FROM needs WHERE after = ?)) ORDER BY id", no, no)


def look_ids(db, no):
    return col(db, "SELECT task FROM task_looks_at WHERE other = ?", no)


def open_look_ids(db, no):
    return col(db, f"SELECT id FROM task JOIN task_looks_at ON task = id WHERE other = ? AND {OPEN}", no)


def retained_looks(db, no):
    return db.execute("SELECT * FROM task JOIN task_looks_at ON task = id WHERE other = ? AND state <> 'DROPPED'",
                      (no,)).fetchall()


def link_look(db, look, no):
    db.execute("INSERT INTO task_looks_at VALUES (?,?)", (look, no))
    for who in names(db, no, "look_by"):
        db.execute("INSERT INTO task_who VALUES (?,?,'only')", (look, who))


def set_lists(db, no, links, people):
    for k, values in links.items():
        table, column = LINKS[k]
        db.execute(f"DELETE FROM {table} WHERE task = ?", (no,))
        for v in values:
            if k != "machines":
                get(db, v)
            db.execute(f"INSERT OR IGNORE INTO {table} (task, {column}) VALUES (?,?)", (no, v))
    for k, values in people.items():
        db.execute("DELETE FROM task_who WHERE task = ? AND what = ?", (no, k))
        for v in values:
            db.execute("INSERT OR IGNORE INTO task_who VALUES (?,?,?)", (no, v, k))
    circle = """WITH RECURSIVE w(n) AS (
                  SELECT after FROM needs WHERE task = ? UNION SELECT after FROM needs JOIN w ON task = n)
                SELECT 1 FROM w WHERE n = ?"""
    if col(db, circle, no, no):
        raise No(f"task {no} would wait for itself")
