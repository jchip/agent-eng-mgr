#!/usr/bin/env python3
"""eng: hands out a team's tasks and machines. Members fetch their work, nobody types it to them.

  eng next                                        your next task, or why there is none
  eng report TASK GREEN|DONE|RED|QUESTION "LINE" [--file F]
        GREEN: a part is good, the task goes on. DONE and RED need the file. DONE and QUESTION answer with your next task.
  eng take MACHINE TASK HH:MM    eng free MACHINE
  eng status [--json]            eng show TASK
  eng add "TITLE" --kind K [--priority 1-3] [--level L] [--job F] [--done-when T] [--after N,N] [--machines M,M]
          [--only WHO,WHO] [--never WHO,WHO] [--look-at N,N] [--needs-look] [--lead-decides] [--side] [--minutes N] [--hold WHY]
  eng edit TASK [the same options] [--title T] [--state READY|WAITS|DROPPED]
  eng init                       makes the team's folder
  eng config [FILE]              the lead gives the settings as JSON (- is stdin). Without FILE: prints them
  eng run                        the loop, once per team, in a window of its own. It looks at every member once a minute
  eng wait [--json]              the lead's: ends when the lead is needed, and says why in ten lines at most
  eng mode off|dry               the lead's switch for the loop. dry: it only writes to loop.log what it would do

WHO is a member or a group. --side: a long watch that leaves its member free for other tasks. --hold: not handed out until --state READY.

--from NAME says who you are when your window doesn't. One folder holds all of a team: --dir, else $ENG_DIR, else .temp/eng-mgr
in the main checkout of the git repo you are in. Guide to its team.json: notes/team-json.md."""
import argparse, json, os, sqlite3, subprocess, sys, time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS task (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, priority INTEGER NOT NULL, level TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('READY','RUNNING','WAITS','RED','DONE','DROPPED')),
  member TEXT, job TEXT NOT NULL DEFAULT '', done_when TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  needs_look INTEGER NOT NULL DEFAULT 0, lead_decides INTEGER NOT NULL DEFAULT 0, side INTEGER NOT NULL DEFAULT 0,
  minutes INTEGER, due REAL, changed REAL NOT NULL,
  CHECK (state <> 'RUNNING' OR member IS NOT NULL));
CREATE TABLE IF NOT EXISTS task_after (task INTEGER NOT NULL REFERENCES task, after INTEGER NOT NULL REFERENCES task, PRIMARY KEY (task, after));
CREATE TABLE IF NOT EXISTS task_looks_at (task INTEGER NOT NULL REFERENCES task, other INTEGER NOT NULL REFERENCES task, PRIMARY KEY (task, other));
CREATE TABLE IF NOT EXISTS task_machine (task INTEGER NOT NULL REFERENCES task, machine TEXT NOT NULL, PRIMARY KEY (task, machine));
CREATE TABLE IF NOT EXISTS task_who (task INTEGER NOT NULL REFERENCES task, who TEXT NOT NULL, may INTEGER NOT NULL, PRIMARY KEY (task, who));
CREATE TABLE IF NOT EXISTS worked_on (task INTEGER NOT NULL REFERENCES task, member TEXT NOT NULL, PRIMARY KEY (task, member));
CREATE TABLE IF NOT EXISTS report (id INTEGER PRIMARY KEY, at REAL NOT NULL, task INTEGER NOT NULL REFERENCES task, state TEXT NOT NULL,
  member TEXT NOT NULL, line TEXT NOT NULL, file TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS log (id INTEGER PRIMARY KEY, at REAL NOT NULL, who TEXT NOT NULL, task INTEGER, act TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS loop (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notice (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, at REAL NOT NULL, mark TEXT NOT NULL CHECK (mark IN ('ACT','NOW','LATER')),
  member TEXT, task INTEGER, text TEXT NOT NULL, helper TEXT NOT NULL, told REAL);
"""
MACHINE_USE = "(machine TEXT PRIMARY KEY, team TEXT NOT NULL, project TEXT NOT NULL, task INTEGER NOT NULL, until REAL)"
LISTS = {"after": ("task_after", "after"), "look_at": ("task_looks_at", "other"), "machines": ("task_machine", "machine")}
REPORTS = {"GREEN": None, "DONE": "DONE", "RED": "RED", "QUESTION": "WAITS"}      # report: the task's new state


class No(Exception):
    """Refused. Nothing was changed."""


# --- the team's folder and its settings
def folder():
    """Where the team lives. Every worktree of a repo has the folder of the main checkout."""
    if os.environ.get("ENG_DIR"):
        return os.path.realpath(os.environ["ENG_DIR"])
    git = lambda what: subprocess.run(["git", "rev-parse", what], capture_output=True, text=True, timeout=10).stdout.strip()
    common = git("--git-common-dir")
    if not common:
        raise No("no team: this is no git repo. Use --dir or $ENG_DIR")
    common = os.path.realpath(common)
    top = os.path.dirname(common) if os.path.basename(common) == ".git" else git("--show-toplevel")
    return os.path.join(os.path.realpath(top), ".temp", "eng-mgr")


def team():
    file = os.path.join(folder(), "team.json")
    try:
        with open(file, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise No(f"no team: {file} is missing. The lead makes it: eng init, then eng config FILE") from None


def faults(cfg):
    """Every fault of a team.json, each with its place."""
    out = []

    def check(place, value, kind, words=None):
        """True when value is of this kind (and one of the words)."""
        names = {dict: "an object", list: "a list", str: "a text", int: "a whole number", bool: "true or false"}
        if not isinstance(value, kind) or (kind is int and (isinstance(value, bool) or value < 0)) or (kind is str and not value.strip()):
            out.append(f"{place}: must be {names[kind]}" + (", 0 or more" if kind is int else ", not empty" if kind is str else ""))
        elif words is not None and value not in words:
            out.append(f"{place}: unknown: {value}. Known: {', '.join(words)}")
        else:
            return True
        return False

    def fields(place, value, must, may):
        """The object's fields that are there and of the right kind."""
        if not check(place or "team.json", value, dict):
            return {}
        dot = place + "." if place else ""
        out.extend(f"{dot}{k}: is missing" for k in must if k not in value)
        out.extend(f"{dot}{k}: unknown field" for k in value if k not in must and k not in may)
        return {k: v for k, v in value.items() if (k in must or k in may) and check(dot + k, v, {**must, **may}[k])}

    def each(place, value, must, may):
        return {k: fields(f"{place}.{k}", v, must, may) for k, v in value.items()}

    c = fields("", cfg, {"meta": dict, "levels": list, "kinds": dict, "members": dict}, {"machines": dict, "limits": dict, "machines_db": str})
    meta = fields("meta", c["meta"], {"project": str, "lead": list}, {"repo": str}) if "meta" in c else {}
    for place, words in (("meta.lead", meta.get("lead", ["-"])), ("levels", c.get("levels", ["-"]))):
        out.extend([] if words else [f"{place}: must not be empty"])
        for n, w in enumerate(words):
            check(f"{place}[{n}]", w, str)
    levels = [x for x in c.get("levels", []) if isinstance(x, str)]
    for name, kind in each("kinds", c.get("kinds", {}), {"level": str, "helper": str}, {}).items():
        if "level" in kind:
            check(f"kinds.{name}.level", kind["level"], str, levels)
    if "kinds" in c and "look" not in c["kinds"]:
        out.append("kinds.look: is missing. eng makes tasks of this kind")
    panes = {}
    for name, m in each("members", c.get("members", {}), {"group": str, "levels": list}, {"pane": str, "first": bool, "state": list, "context": int}).items():
        for n, x in enumerate(m.get("levels", [])):
            check(f"members.{name}.levels[{n}]", x, str, levels)
        for n, x in enumerate(m.get("state", [])):
            check(f"members.{name}.state[{n}]", x, str)
        if m.get("group") in c["members"]:
            out.append(f"members.{name}.group: {m['group']} is also the name of a member")
        if m.get("pane") and panes.setdefault(m["pane"], name) != name:
            out.append(f"members.{name}.pane: {panes[m['pane']]} has it too")
    limits = fields("limits", c.get("limits", {}), {}, {"running_at_most": dict, "machine_groups": dict})
    for part, known in (("running_at_most", ["1", "2", "3"]), ("machine_groups", None)):
        for k, v in limits.get(part, {}).items():
            check(f"limits.{part}.{k}", v, int)
            if known and k not in known:
                out.append(f"limits.{part}.{k}: must be a priority, 1 to 3")
    for name, m in each("machines", c.get("machines", {}), {}, {"group": str}).items():
        if "group" in m:
            check(f"machines.{name}.group", m["group"], str, list(limits.get("machine_groups", {})))
    return out


def missed(db, cfg):
    """What the running work needs and new settings don't have."""
    lost = [("members", w, f"task {n} runs with it") for n, w in db.execute("SELECT id, member FROM task WHERE state = 'RUNNING'")]
    lost += [("machines", m, f"task {n} uses it") for n, m in db.execute("SELECT id, machine FROM task JOIN task_machine ON task = id WHERE state NOT IN ('DONE','DROPPED')")]
    lost += [("machines", m, f"task {n} has it") for m, n in in_use(db).items() if isinstance(n, int)]
    for n, kind, level in db.execute("SELECT id, kind, level FROM task WHERE state NOT IN ('DONE','DROPPED')"):
        lost += [("kinds", kind, f"task {n} is of this kind"), ("levels", level, f"task {n} has it")]
    return [f"{part}.{x}: can't go, {why}" for part, x, why in dict.fromkeys(lost) if x not in cfg.get(part, {})]


def init():
    d = folder()
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".gitignore"), "w") as f:
        f.write("*\n")
    return f"{d} is there. Next: eng config FILE"


def config(who, text):
    """Takes a whole team.json. One fault, and nothing changes."""
    d = folder()
    if not os.path.isdir(d):
        raise No(f"no folder {d}: eng init")
    try:
        cfg = json.loads(text)
    except ValueError as e:
        raise No(f"this is not JSON: {e}") from None
    wrong = faults(cfg)
    file = os.path.join(d, "team.json")
    if not wrong and os.path.exists(file):
        if who not in team()["meta"]["lead"]:
            raise No(f"only {', '.join(team()['meta']['lead'])} can change the settings")
        with data() as db:
            wrong = missed(db, cfg)
    if wrong:
        raise No("nothing was changed\n  " + "\n  ".join(wrong))
    with open(file + ".new", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1, ensure_ascii=False)
    os.replace(file + ".new", file)
    with data() as db:
        note(db, who or "lead", None, "new settings")
    return f"{cfg['meta']['project']}: {len(cfg['members'])} members, {len(cfg.get('machines', {}))} machines"


# --- the data
@contextmanager
def data():
    """One transaction that takes the write lock at its start: whoever comes second sees all that the first did.
    `machine_use` lies in the team's own database, or in machines_db, which several teams share."""
    d, shared = folder(), team().get("machines_db")
    db = sqlite3.connect(os.path.join(d, "eng.db"), timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("ATTACH ? AS use", (os.path.join(d, os.path.expanduser(shared or "machines.db")),))
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")       # locks both files
        db.execute("CREATE TABLE IF NOT EXISTS use.machine_use " + MACHINE_USE)
        if not db.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'notice'").fetchone():
            for one in SCHEMA.split(";")[:-1]:
                db.execute(one)
        yield db
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def in_use(db):
    """{machine: task number, or "7 of <project>" when another team has it}"""
    return {r["machine"]: r["task"] if r["team"] == folder() else f"{r['task']} of {r['project']}" for r in db.execute("SELECT * FROM machine_use")}


def hold(db, cfg, machine, no, until):
    db.execute("INSERT OR REPLACE INTO machine_use VALUES (?,?,?,?,?)", (machine, folder(), cfg["meta"]["project"], no, until))


def held(db, no): return col(db, "SELECT machine FROM machine_use WHERE task = ? AND team = ? ORDER BY machine", no, folder())


def col(db, sql, *a): return [r[0] for r in db.execute(sql, a)]
def note(db, who, task, act): db.execute("INSERT INTO log (at, who, task, act) VALUES (?,?,?,?)", (time.time(), who, task, act))
def hm(at): return time.strftime("%H:%M", time.localtime(at)) if at else ""


def get(db, no):
    t = db.execute("SELECT * FROM task WHERE id = ?", (no,)).fetchone()
    if not t:
        raise No(f"there is no task {no}")
    return t


def clock(text):
    """The next time it is HH:MM."""
    try:
        h, m = time.strptime(text, "%H:%M")[3:5]
    except ValueError:
        raise No(f"not a time: {text}") from None
    now = time.time()
    day = time.localtime(now)
    at = time.mktime((*day[:3], h, m, 0, 0, 0, -1))
    return at if at > now else time.mktime((*day[:2], day[2] + 1, h, m, 0, 0, 0, -1))


# --- who gets what
def blocked(db, cfg, t):
    """Why nobody can start this READY task now, or None."""
    after = col(db, "SELECT after FROM task_after JOIN task ON id = after WHERE task = ? AND state <> 'DONE'", t["id"])
    if after:
        return f"waits for task {', '.join(map(str, after))}"
    use = in_use(db)
    wants = col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"])
    for m in wants:
        if m in use:
            return f"{m} belongs to task {use[m]}"
    full = group_full(cfg, set(use) | set(wants))
    if full:
        return full
    most = cfg.get("limits", {}).get("running_at_most", {}).get(str(t["priority"]))
    if most is not None and col(db, "SELECT count(*) FROM task WHERE state = 'RUNNING' AND priority = ?", t["priority"])[0] >= most:
        return f"{most} tasks of priority {t['priority']} run already"
    return None


def group_full(cfg, used):
    for g, most in cfg.get("limits", {}).get("machine_groups", {}).items():
        if sum(cfg.get("machines", {}).get(m, {}).get("group") == g for m in used) > most:
            return f"only {most} machines of {g} at once"
    return None


def misfit(db, cfg, t, who):
    """Why this member can't have it, or None."""
    me = cfg["members"][who]
    if col(db, "SELECT 1 FROM worked_on JOIN task_looks_at ON other = worked_on.task WHERE task_looks_at.task = ? AND member = ?", t["id"], who):
        return "it looks at your own work"
    rules = dict(db.execute("SELECT who, may FROM task_who WHERE task = ?", (t["id"],)).fetchall())
    mine = [rules[n] for n in (who, me["group"]) if n in rules]
    if 0 in mine or (1 in rules.values() and 1 not in mine):
        return "it is for somebody else"
    if t["level"] not in me["levels"] and rules.get(who) != 1:      # the lead may name a member for a harder task
        return f"its level is {t['level']}"
    return None


def pick(db, cfg, who):
    """(the best task that fits this member or None, the reasons against the others)"""
    fits, why = [], []
    for t in db.execute("SELECT * FROM task WHERE state = 'READY' ORDER BY id").fetchall():
        reason = blocked(db, cfg, t) or misfit(db, cfg, t, who)
        why.append(f"  {t['id']}: {reason}") if reason else fits.append(t)
    first = [n for n, m in cfg["members"].items() if m.get("first")]
    leave = lambda t: who not in first and any(misfit(db, cfg, t, n) is None for n in first)
    return min(fits, key=lambda t: (t["priority"], leave(t), -cfg["levels"].index(t["level"]), t["id"]), default=None), why


def give(db, cfg, who):
    """The best task that fits starts for this member. The answer to print."""
    mine = col(db, "SELECT id FROM task WHERE state = 'RUNNING' AND member = ? AND NOT side", who)
    if mine:
        return f"NO NEW TASK: task {mine[0]} is still yours. Report it first"
    t, why = pick(db, cfg, who)
    if not t:
        return "NO TASK FITS\n" + ("\n".join(why) or "  no task is READY")
    now = time.time()
    due = now + t["minutes"] * 60 if t["minutes"] else None
    db.execute("UPDATE task SET state = 'RUNNING', member = ?, due = ?, changed = ? WHERE id = ?", (who, due, now, t["id"]))
    db.execute("INSERT OR IGNORE INTO worked_on VALUES (?,?)", (t["id"], who))
    for m in col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"]):
        hold(db, cfg, m, t["id"], due)
    note(db, who, t["id"], "started")
    return "YOUR NEXT TASK\n" + describe(db, get(db, t["id"])) + f'\nReport: python3 {os.path.abspath(__file__)} report {t["id"]} DONE "<one line>" --file <report file> --dir {folder()} --from {who}'


def describe(db, t):
    lists = {k: ", ".join(map(str, col(db, f"SELECT {c} FROM {table} WHERE task = ?", t["id"]))) for k, (table, c) in LISTS.items()}
    who = db.execute("SELECT who, may FROM task_who WHERE task = ?", (t["id"],)).fetchall()
    rows = [("Job", t["job"]), ("Done when", t["done_when"]), ("Machines", lists["machines"]), ("After", lists["after"]), ("Looks at", lists["look_at"]),
            ("Only", ", ".join(w["who"] for w in who if w["may"])), ("Never", ", ".join(w["who"] for w in who if not w["may"])), ("Until", hm(t["due"])), ("Note", t["note"])]
    return f"Task {t['id']} (priority {t['priority']}, {t['kind']}, {t['level']}): {t['title']}" + "".join(f"\n{k}: {v}" for k, v in rows if v)


# --- the commands of the members
def next_task(who):
    with data() as db:
        return give(db, team_of(who), who)


def team_of(who):
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    return cfg


def report(who, no, state, line, file=""):
    cfg, line = team(), " ".join(line.split())
    if state not in REPORTS:
        raise No(f"the state is one of {', '.join(REPORTS)}")
    if not line or len(line) > 300:
        raise No("the line is empty or over 300 characters. Put more into the file")
    if state in ("DONE", "RED") and not file:
        raise No(f"{state} needs --file with a report")
    if file and not (os.path.isfile(file) and os.path.getsize(file)):
        raise No(f"the file is missing or empty: {file}")
    file = os.path.abspath(file) if file else ""
    with data() as db:
        t = get(db, no)
        if t["member"] != who:
            raise No(f"task {no} " + (f"belongs to {t['member']}" if t["member"] else "was not started: eng next"))
        db.execute("INSERT INTO report (at, task, state, member, line, file) VALUES (?,?,?,?,?,?)", (time.time(), no, state, who, line, file))
        note(db, who, no, f"{state}: {line}")
        out = [f"stored: task {no} {state}"]
        if t["state"] in ("DONE", "DROPPED"):       # an addition to a task that has ended
            return out[0] + f". It stays {t['state']}"
        if state == "GREEN":
            return out[0]
        db.execute("UPDATE task SET state = ?, note = ?, due = NULL, changed = ? WHERE id = ?", (REPORTS[state], line, time.time(), no))
        if state == "DONE":
            db.execute("DELETE FROM machine_use WHERE task = ? AND team = ?", (no, folder()))
            if t["needs_look"]:
                kind = cfg["kinds"]["look"]
                new = insert(db, dict(title=f"Second look at task {no}: {t['title']}", kind="look", priority=t["priority"], level=kind["level"], job=file))
                db.execute("INSERT INTO task_looks_at VALUES (?,?)", (new, no))
                note(db, "eng", new, f"made: task {no} needs a look")
                out.append(f"Task {new} is the second look")
        else:
            out += [f"{m} stays yours. When nothing of yours runs there: eng free {m}" for m in held(db, no)]
        if state != "RED" and who in cfg["members"]:
            out.append(give(db, cfg, who))
    return "\n".join(out)


def take(who, machine, no, until):
    cfg = team()
    if machine not in cfg.get("machines", {}):
        raise No(f"the machines are {', '.join(cfg.get('machines', {}))}")
    with data() as db:
        t, use = get(db, no), in_use(db)
        if t["member"] != who or t["state"] != "RUNNING":
            raise No(f"task {no} does not run with you")
        if use.get(machine, no) != no:
            raise No(f"{machine} belongs to task {use[machine]}")
        full = group_full(cfg, set(use) | {machine})
        if full:
            raise No(full)
        hold(db, cfg, machine, no, clock(until))
        note(db, who, no, f"took {machine} until {until}")
    return f"{machine} is yours until {until}"


def free(who, machine):
    with data() as db:
        no = in_use(db).get(machine)
        if no is None:
            raise No(f"{machine} is not in use")
        if not isinstance(no, int) or (get(db, no)["member"] != who and who not in team()["meta"]["lead"]):
            raise No(f"{machine} belongs to task {no}")
        db.execute("DELETE FROM machine_use WHERE machine = ?", (machine,))
        note(db, who, no, f"freed {machine}")
    return f"{machine} is free"


# --- the commands of the lead
def insert(db, f):
    f = {"state": "READY", "changed": time.time(), **f}
    return db.execute(f"INSERT INTO task ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", tuple(f.values())).lastrowid


def change(who, no, opts):
    """Adds a task (no is None) or edits one. opts: only what was given."""
    cfg, opts = team(), dict(opts)
    if who not in cfg["meta"]["lead"]:
        raise No(f"only {', '.join(cfg['meta']['lead'])} can add and edit tasks")
    lists = {k: opts.pop(k) for k in (*LISTS, "only", "never") if k in opts}
    if "hold" in opts:
        opts.update(state="WAITS", note=opts.pop("hold"))
    if no is None:
        opts.setdefault("priority", 2)
        opts.setdefault("level", cfg["kinds"].get(opts["kind"], {}).get("level"))
    groups = {m["group"] for m in cfg["members"].values()}
    for what, given, known in (("kind", [opts.get("kind")], cfg["kinds"]), ("level", [opts.get("level")], cfg["levels"]), ("machine", lists.get("machines", []), cfg.get("machines", {})),
                               ("member", lists.get("only", []) + lists.get("never", []), groups | set(cfg["members"]))):
        for x in given:
            if x is not None and x not in known:
                raise No(f"unknown {what}: {x}. Known: {', '.join(sorted(known))}")
    with data() as db:
        if no is None:
            no, act = insert(db, opts), "added"
        else:
            t, act = get(db, no), "edited: " + ", ".join([*opts, *lists])
            if "state" in opts:
                if t["state"] == "RUNNING" and opts["state"] == "READY":
                    raise No(f"it runs with {t['member']}. First --state WAITS, when they have stopped")
                if held(db, no) and opts["state"] != "WAITS":
                    raise No(f"it still holds {', '.join(held(db, no))}: eng free")
                opts["due"] = None
                if opts["state"] == "READY":
                    opts["member"] = None
            if opts:
                opts["changed"] = time.time()
                db.execute(f"UPDATE task SET {', '.join(k + ' = ?' for k in opts)} WHERE id = ?", (*opts.values(), no))
        for k, values in lists.items():
            table, column = LISTS.get(k, ("task_who", "who"))
            if k in LISTS:
                db.execute(f"DELETE FROM {table} WHERE task = ?", (no,))
                for v in values:
                    if k != "machines":
                        get(db, v)
                    db.execute(f"INSERT OR IGNORE INTO {table} (task, {column}) VALUES (?,?)", (no, v))
            else:
                db.execute("DELETE FROM task_who WHERE task = ? AND may = ?", (no, k == "only"))
                db.executemany("INSERT OR REPLACE INTO task_who VALUES (?,?,?)", [(no, v, k == "only") for v in values])
        circle = col(db, "WITH RECURSIVE w(n) AS (SELECT after FROM task_after WHERE task = ? UNION SELECT after FROM task_after JOIN w ON task = n) SELECT 1 FROM w WHERE n = ?", no, no)
        if circle:
            raise No(f"task {no} would wait for itself")
        note(db, who, no, act)
        return f"{act.split(':')[0]}\n" + describe(db, get(db, no))


def show(no):
    with data() as db:
        t = get(db, no)
        lines = [describe(db, t), f"State: {t['state']}" + (f" ({t['member']})" if t["member"] else "")]
        lines += [f"{time.strftime('%m-%d %H:%M', time.localtime(r['at']))} {r['who']}: {r['act']}" for r in db.execute("SELECT * FROM log WHERE task = ? ORDER BY id", (no,))]
        return "\n".join(lines + col(db, "SELECT 'File: ' || file FROM report WHERE task = ? AND file <> '' ORDER BY id", no))


def status():
    """All that the status shows, as data."""
    cfg = team()
    with data() as db:
        tasks = []
        for t in db.execute("SELECT * FROM task WHERE state NOT IN ('DONE','DROPPED') ORDER BY state, side, priority, id").fetchall():
            tasks.append({**dict(t), "why": (blocked(db, cfg, t) if t["state"] == "READY" else t["note"]) or ""})
        use, until = in_use(db), dict(db.execute("SELECT machine, until FROM machine_use").fetchall())
        loop = {n: json.loads(v) for n, v in db.execute("SELECT name, value FROM loop")}
        return {"project": cfg["meta"]["project"], "loop": {"mode": loop.get("mode", "dry"), "beat": loop.get("beat")}, "states": loop.get("states", {}), "members": {w: [t["id"] for t in tasks if t["state"] == "RUNNING" and t["member"] == w] for w in cfg["members"]}, "tasks": tasks,
                "ended": dict(db.execute("SELECT state, count(*) FROM task WHERE state IN ('DONE','DROPPED') GROUP BY state").fetchall()),
                "machines": {m: {"task": use.get(m), "until": until.get(m)} for m in cfg.get("machines", {})}}


def screen(s):
    title = {t["id"]: f"{t['id']} {t['title'][:60]}" for t in s["tasks"]}
    look = lambda w: f"{s['states'][w]['state']:<8}{s['states'][w]['used'] // 1000:>4}k  " if w in s["states"] else ""
    out = [f"{s['project']}, loop {s['loop']['mode']}, last round {hm(s['loop']['beat']) or 'never'}", "MEMBERS"]
    out += [f"  {w:<18}{look(w)}{'; '.join(title[n] for n in has) or '-'}" for w, has in s["members"].items()] + ["TASKS"]
    out += [f"  {t['state']:<6}{t['id']:>5} P{t['priority']} {t['title'][:60]}" + (f" ({t['why'][:80]})" if t["why"] else "") for t in s["tasks"] if t["state"] != "RUNNING"]
    out += [f"  {s['ended'].get('DONE', 0)} done, {s['ended'].get('DROPPED', 0)} dropped", "MACHINES"]
    return "\n".join(out + [f"  {m:<18}" + (f"task {u['task']}" + (f" until {hm(u['until'])}" if u["until"] else "") if u["task"] else "free") for m, u in s["machines"].items()])


def me(given):
    pane = os.environ.get("TMUX_PANE")
    who = given or next((n for n, m in team()["members"].items() if pane and m.get("pane") == pane), None)
    if not who:
        raise No("who are you? Add --from NAME")
    return who


def main(argv):
    p = argparse.ArgumentParser(prog="eng", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    cmds = {c: sub.add_parser(c) for c in ("next", "report", "take", "free", "status", "show", "add", "edit", "init", "config", "run", "wait", "mode")}
    for c in cmds.values():
        c.add_argument("--from", dest="who")
        c.add_argument("--dir")
    for c in ("report", "show", "edit"):
        cmds[c].add_argument("task", type=int)
    cmds["report"].add_argument("state"); cmds["report"].add_argument("line"); cmds["report"].add_argument("--file", default="")
    cmds["take"].add_argument("machine"); cmds["take"].add_argument("task", type=int); cmds["take"].add_argument("until")
    cmds["free"].add_argument("machine")
    for c in ("status", "wait"):
        cmds[c].add_argument("--json", action="store_true")
    cmds["run"].add_argument("--rounds", type=int)
    cmds["mode"].add_argument("mode", choices=("off", "dry"))
    cmds["config"].add_argument("file", nargs="?")
    cmds["add"].add_argument("title")
    cmds["edit"].add_argument("--title", default=argparse.SUPPRESS)
    cmds["edit"].add_argument("--state", choices=("READY", "WAITS", "DROPPED"), default=argparse.SUPPRESS)
    words = lambda s: [w for w in s.split(",") if w]
    nums = lambda s: [int(w) for w in words(s)]
    for c in ("add", "edit"):
        def opt(name, **k): cmds[c].add_argument(name, **{"default": argparse.SUPPRESS, **k})
        opt("--kind", required=c == "add")
        opt("--priority", type=int, choices=(1, 2, 3)); opt("--minutes", type=int)
        for n in ("--level", "--job", "--done-when", "--hold"): opt(n)
        for n in ("--after", "--look-at"): opt(n, type=nums)
        for n in ("--machines", "--only", "--never"): opt(n, type=words)
        for n in ("--needs-look", "--lead-decides", "--side"): opt(n, action=argparse.BooleanOptionalAction)
    a = vars(p.parse_args(argv))
    cmd, who, where = a.pop("cmd"), a.pop("who"), a.pop("dir")
    if where:
        os.environ["ENG_DIR"] = where
    import loop
    try:
        if cmd == "init": return print(init())
        if cmd == "config" and not a["file"]: return print(json.dumps(team(), indent=1, ensure_ascii=False))
        if cmd == "config":
            with open(0 if a["file"] == "-" else a["file"], encoding="utf-8") as f:
                return print(config(who, f.read()))
        if cmd == "status": return print(json.dumps(status(), indent=1, ensure_ascii=False) if a["json"] else screen(status()))
        if cmd == "show": return print(show(a["task"]))
        if cmd == "run": return loop.run(a["rounds"])
        who = me(who)
        if cmd == "mode": return print(loop.mode(who, a["mode"]))
        if cmd == "wait":
            new = loop.wait(who)
            return print(json.dumps(new, indent=1, ensure_ascii=False) if a["json"] else loop.short(new))
        print(next_task(who) if cmd == "next" else report(who, a["task"], a["state"], a["line"], a["file"]) if cmd == "report" else
              take(who, a["machine"], a["task"], a["until"]) if cmd == "take" else free(who, a["machine"]) if cmd == "free" else
              change(who, a.pop("task", None), a))
    except (No, OSError) as e:
        sys.exit(f"NOT DONE: {e}")


if __name__ == "__main__":
    import eng          # the loop imports this module too: there must be only one of it
    eng.main(sys.argv[1:])
