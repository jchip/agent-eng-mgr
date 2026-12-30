#!/usr/bin/env python3
"""eng: hands out a team's tasks and machines. Members fetch their work, nobody types it to them.

Members:
  eng next [--task N]             starts your next task, or shows the one you have again.
                                  --task: exactly this task, if you may have it now, else an error that says why not
  eng report TASK GREEN|DONE|RED|QUESTION|GO|NOGO "LINE" [--file F] [--keep] [--escalate]
        GREEN: a part is good, the task goes on. DONE, RED, GO and NOGO need the file.
        RED --keep: reports RED to the lead at once, and keeps the task and its machines.
        QUESTION "WAIT HH:MM ...": eng sets not-before itself without waking the lead.
        A look task takes GO or NOGO, not DONE. --escalate wakes the lead at once on NOGO.
        DONE, GO, NOGO and QUESTION answer with your next task.
  eng save [--file F]             your handoff, before your context is cleared. Without the file: says how
  eng later [TASK HH:MM|now --file F]
                                  saves your state and hands the clock to eng; eng clears you and gives TASK back at HH:MM
  eng take MACHINE TASK HH:MM     a machine for your task, HH:MM is the end time
  eng until TASK --file LOG --match TEXT --by HH:MM
                                  wait for plain text in a local log (one or more --match), until HH:MM
  eng free MACHINE [--force]      --force: the lead, for any holder
  eng free TASK "WHY"             hands a running task back: READY again, never for you
  eng status [--json] [--last N]    eng show TASK
  eng stats [--hours N]           per member: time worked, waited and free, tasks done, notices to the lead per hour
The lead:
  eng add "TITLE" --kind K [--priority 1-3] [--level L] [--job F] [--done-when T] [--minutes N] [--not-before HH:MM]
          [--quiet HH:MM-HH:MM] [--after N,N] [--look-at N,N] [--continues N] [--needs-look] [--look-by WHO,WHO]
          [--look-level L] [--machines M,M] [--only WHO,WHO] [--never WHO,WHO] [--side] [--escalate] [--hold WHY]
  eng edit TASK [the same options] [--title T] [--state READY|WAITS|DROPPED]
  eng answer TASK "TEXT" [--file F]        the member goes on with the task
  eng out MEMBER ["WHY"] [--keep-context]
                                  stops everything new for one member, at once. Without WHY: it is back
  eng idle-ok MEMBER --until HH:MM "WHY"
                                  marks a member idle on purpose (at most 45 min). --off ends it
  eng hold-machine MACHINE "WHY" --until HH:MM
                                  holds a machine for the lead until HH:MM. --off releases it
  eng team plan FILE              what a new team would change: names, windows, who comes and leaves, whose tasks move.
  eng team apply FILE             does it. FILE is a whole team.json, the ids stay. "hands": {"ID": "ID"} in it
                                  gives the open tasks of a member that leaves to another one
  eng team back                   the team before the last apply
  eng init                        makes the team's folder
  eng config [FILE]               takes the settings as JSON (- is stdin). Without FILE: prints them
  eng run                         the loop, once per team, in a window of its own. One round a minute.
                                  In a terminal it shows the dashboard
  eng dash                        the dashboard alone, in any window. It only reads. q ends it
  eng wait [--json]               ends when the lead is needed, and says why in ten lines at most
  eng notices [--json]            prints waiting notices for the lead, marks them read, and ends at once
  eng mode live|dry|off           switches the loop, at once. live: it types into the members' windows.
                                  dry: it only says what it would type

WHO is a member or a group. --after waits for the second look too. --look-at waits for the work.
--continues N: this task goes on from task N; eng does not clear the context if this member did N last.
--side: a long watch that leaves its member free for other tasks. It starts beside a running task, one side task at a time.
--hold: stops the task or keeps it back, until --state READY. Its member gets it back first.
To give it to another: --only.

--from NAME says who you are when your window doesn't. One folder holds all of a team: --dir, else $ENG_DIR, else
.temp/eng-mgr in the main checkout of the git repo you are in. Guide to its team.json: notes/team-json.md."""
import argparse, json, os, re, shlex, sqlite3, subprocess, sys, time
from contextlib import contextmanager

import dash, lead_wake, loop, shuffle

VERSION = 6             # of the tables. Change it with them, and add a step to UPGRADE
PATIENCE = 30           # seconds to wait for a locked database
SCHEMA = """
CREATE TABLE task (
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, priority INTEGER NOT NULL, level TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('READY','RUNNING','WAITS','RED','DONE','DROPPED')),
  member TEXT, job TEXT NOT NULL DEFAULT '', done_when TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
  hold TEXT NOT NULL DEFAULT '', needs_look INTEGER NOT NULL DEFAULT 0, side INTEGER NOT NULL DEFAULT 0,
  minutes INTEGER, not_before REAL, due REAL, changed REAL NOT NULL, look_level TEXT NOT NULL DEFAULT '', continues INTEGER,
  CHECK (state <> 'RUNNING' OR member IS NOT NULL), CHECK (hold = '' OR state = 'WAITS'));
CREATE TABLE task_after (task INTEGER NOT NULL REFERENCES task, after INTEGER NOT NULL REFERENCES task,
  PRIMARY KEY (task, after));
CREATE TABLE task_looks_at (task INTEGER NOT NULL REFERENCES task, other INTEGER NOT NULL REFERENCES task,
  PRIMARY KEY (task, other));
CREATE VIEW needs AS SELECT task, after FROM task_after UNION SELECT task, other FROM task_looks_at;
CREATE TABLE task_machine (task INTEGER NOT NULL REFERENCES task, machine TEXT NOT NULL, PRIMARY KEY (task, machine));
CREATE TABLE task_who (task INTEGER NOT NULL REFERENCES task, who TEXT NOT NULL,
  what TEXT NOT NULL CHECK (what IN ('only','never','look_by')), PRIMARY KEY (task, who, what));
CREATE TABLE worked_on (task INTEGER NOT NULL REFERENCES task, member TEXT NOT NULL, PRIMARY KEY (task, member));
CREATE TABLE report (id INTEGER PRIMARY KEY, at REAL NOT NULL, task INTEGER NOT NULL REFERENCES task,
  state TEXT NOT NULL, member TEXT NOT NULL, line TEXT NOT NULL, file TEXT NOT NULL);
CREATE TABLE log (id INTEGER PRIMARY KEY, at REAL NOT NULL, who TEXT NOT NULL, task INTEGER, act TEXT NOT NULL);
CREATE TABLE message (id INTEGER PRIMARY KEY, member TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE old_name (name TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (name, member));
CREATE TABLE loop (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE notice (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, at REAL NOT NULL,
  mark TEXT NOT NULL CHECK (mark IN ('ACT','NOW','LATER')),
  member TEXT, task INTEGER, text TEXT NOT NULL, helper TEXT NOT NULL, told REAL, types TEXT, typed REAL);
"""
UPGRADE = {             # from this version to the next one
    1: ["CREATE TABLE message (id INTEGER PRIMARY KEY, member TEXT NOT NULL, text TEXT NOT NULL)"],
    2: ["ALTER TABLE notice ADD COLUMN types TEXT", "ALTER TABLE notice ADD COLUMN typed REAL",
        "UPDATE notice SET told = at WHERE mark = 'ACT' AND told IS NULL"],
    3: ["CREATE TABLE old_name (name TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY (name, member))"],
    4: ["ALTER TABLE task ADD COLUMN look_level TEXT NOT NULL DEFAULT ''"],
    5: ["ALTER TABLE task ADD COLUMN continues INTEGER"],
}
MACHINE_USE = """(
  machine TEXT PRIMARY KEY, team TEXT NOT NULL, project TEXT NOT NULL, task INTEGER NOT NULL, until REAL)"""
LINKS = {"after": ("task_after", "after"), "look_at": ("task_looks_at", "other"),
         "machines": ("task_machine", "machine")}
NAMES = ("only", "never", "look_by")
REPORTS = {"GREEN": None, "DONE": "DONE", "RED": "RED", "QUESTION": "WAITS", "GO": "DONE", "NOGO": "RED"}      # report: the task's new state
OPEN = "state NOT IN ('DONE','DROPPED')"
LOOK = "(kind = 'look' OR id IN (SELECT task FROM task_looks_at))"


class No(Exception):
    """Refused. Nothing was changed."""


# --- the team's folder and its settings
def folder():
    """Where the team lives. Every worktree of a repo has the folder of the main checkout."""
    if os.environ.get("ENG_DIR"):
        return os.path.realpath(os.environ["ENG_DIR"])

    def git(what):
        return subprocess.run(["git", "rev-parse", what], capture_output=True, text=True, timeout=10).stdout.strip()
    common = git("--git-common-dir")
    if not common:
        raise No("no team: this is no git repo. Use --dir or $ENG_DIR")
    common = os.path.realpath(common)
    top = os.path.dirname(common) if os.path.basename(common) == ".git" else git("--show-toplevel")
    return os.path.join(os.path.realpath(top), ".temp", "eng-mgr")


_warned_free_ok = set()


def warn_free_ok(cfg, key=None):
    """Warns once when an old config still contains the removed free_ok key."""
    who = [i for i, m in cfg.get("members", {}).items() if isinstance(m, dict) and "free_ok" in m]
    if not who:
        return ""
    msg = f"WARNING: free_ok ({', '.join(who)}) is removed and has no effect; use eng idle-ok"
    if key is None or key not in _warned_free_ok:
        if key is not None:
            _warned_free_ok.add(key)
        print(msg, file=sys.stderr)
    return msg


def team():
    file = os.path.join(folder(), "team.json")
    try:
        with open(file, encoding="utf-8") as f:
            cfg = json.load(f)
    except ValueError as e:
        raise No(f"{file} is broken, repair it by hand: {e}") from None
    except FileNotFoundError:
        raise No(f"no team: {file} is missing. The lead makes it: eng init, then eng config FILE") from None
    wrong = faults(cfg)
    if wrong:
        raise No("\n  ".join([f"{file} is broken, repair it by hand", *wrong]))
    try:
        mtime = os.path.getmtime(file)
    except OSError:
        mtime = None
    warn_free_ok(cfg, (file, mtime))
    return cfg


def faults(cfg):
    """Every fault of a team.json, each with its place."""
    out = []
    names = {dict: "an object", list: "a list", str: "a text, not empty", int: "a whole number, 0 or more",
             bool: "true or false"}

    def check(place, value, kind, words=None):
        """True when value is of this kind (and one of the words)."""
        good = isinstance(value, kind)
        if kind is int:
            good = good and not isinstance(value, bool) and value >= 0
        if kind is str:
            good = good and value.strip()
        if not good:
            out.append(f"{place}: must be {names[kind]}")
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
        known = {**must, **may}
        out.extend(f"{dot}{k}: is missing" for k in must if k not in value)
        out.extend(f"{dot}{k}: unknown field" for k in value if k not in known)
        return {k: v for k, v in value.items() if k in known and check(dot + k, v, known[k])}

    def each(place, value, must, may):
        return {k: fields(f"{place}.{k}", v, must, may) for k, v in value.items()}

    def words(place, value, known=None):
        for n, w in enumerate(value):
            check(f"{place}[{n}]", w, str, known)

    c = fields("", cfg, {"meta": dict, "levels": list, "kinds": dict, "members": dict},
               {"machines": dict, "limits": dict, "machines_db": str, "queues": list, "checks": list})
    words("queues", c.get("queues", []))
    check_names = set()
    for n, item in enumerate(c.get("checks", [])):
        place = f"checks[{n}]"
        ck = fields(place, item, {"name": str, "run": list}, {"every": int, "timeout": int})
        if "name" in ck:
            if ck["name"] in check_names:
                out.append(f"{place}.name: {ck['name']} is already used")
            check_names.add(ck["name"])
        if "run" in ck:
            words(f"{place}.run", ck["run"])
            if not ck["run"]:
                out.append(f"{place}.run: must not be empty")
        for part in ("every", "timeout"):
            if part in ck and ck[part] < 1:
                out.append(f"{place}.{part}: must be 1 or more")
    meta = {}
    if "meta" in c:
        meta = fields("meta", c["meta"], {"project": str, "lead": list}, {"repo": str, "lead_panes": dict, "tmux": str})
    for place, value in (("meta.lead", meta.get("lead", ["-"])), ("levels", c.get("levels", ["-"]))):
        words(place, value)
        if not value:
            out.append(f"{place}: must not be empty")
    levels = [x for x in c.get("levels", []) if isinstance(x, str)]
    for name, kind in each("kinds", c.get("kinds", {}), {"level": str, "helper": str}, {}).items():
        if "level" in kind:
            check(f"kinds.{name}.level", kind["level"], str, levels)
    if "kinds" in c and "look" not in c["kinds"]:
        out.append("kinds.look: is missing. eng makes tasks of this kind")
    panes, called = {}, {}
    plain = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")          # names and panes are typed or given to tmux
    for name, pane in meta.get("lead_panes", {}).items():
        if check(f"meta.lead_panes.{name}", pane, str):
            panes[pane] = name
        if name not in meta.get("lead", []):
            out.append(f"meta.lead_panes.{name}: is not in meta.lead")
    may = {"pane": str, "first": bool, "takes_first": list, "rest_minutes": int, "out": str, "state": list, "send": list, "answer_send": list, "restart": list,
           "context": int, "window": int, "waits_ok": bool, "free_ok": bool}
    for name, m in each("members", c.get("members", {}), {"name": str, "group": str, "levels": list}, may).items():
        for place, text in ((f"members.{name}", name), (f"members.{name}.name", m.get("name", "x"))):
            if not plain.fullmatch(text):
                out.append(f"{place}: can have only letters, digits and ._-, at most 40")
        if "name" in m and called.setdefault(m["name"], name) != name:
            out.append(f"members.{name}.name: {called[m['name']]} has it too")
        if m.get("name") != name and m.get("name") in [*c["members"], *meta.get("lead", [])]:
            out.append(f"members.{name}.name: {m['name']} is the id of another member, or a lead")
        if m.get("pane") and not re.fullmatch(r"%\d+", m["pane"]):
            out.append(f"members.{name}.pane: must be the number of a tmux pane, like %7")
        words(f"members.{name}.levels", m.get("levels", []), levels)
        words(f"members.{name}.takes_first", m.get("takes_first", []), levels)
        if "levels" in m and "takes_first" in m:
            for n, lv in enumerate(m["takes_first"]):
                if lv in levels and lv not in m["levels"]:
                    out.append(f"members.{name}.takes_first[{n}]: {lv} is not in its levels")
        if "rest_minutes" in m and m["rest_minutes"] < 1:
            out.append(f"members.{name}.rest_minutes: must be 1 or more")
        words(f"members.{name}.state", m.get("state", []))
        words(f"members.{name}.send", m.get("send", []))
        if "send" in m and not m["send"]:
            out.append(f"members.{name}.send: must not be empty")
        words(f"members.{name}.answer_send", m.get("answer_send", []))
        if "answer_send" in m and not (m["answer_send"] and m.get("send")):
            out.append(f"members.{name}.answer_send: must not be empty, and needs send")
        words(f"members.{name}.restart", m.get("restart", []))
        if "restart" in m and not m["restart"]:
            out.append(f"members.{name}.restart: must not be empty")
        if m.get("group") in {*c["members"], *(o.get("name") for o in c["members"].values() if isinstance(o, dict))}:
            out.append(f"members.{name}.group: {m['group']} is also the name of a member")
        if m.get("pane") and panes.setdefault(m["pane"], name) != name:
            out.append(f"members.{name}.pane: {panes[m['pane']]} has it too")
    limits = fields("limits", c.get("limits", {}), {},
                    {"running_at_most": dict, "machine_groups": dict,
                     "free_wait_minutes": int, "free_again_minutes": int,
                     "prepare_minutes": int, "quiet": str, "nogo_now": list,
                     "cache_minutes": dict, "idle_context": dict})
    for part in ("running_at_most", "machine_groups", "cache_minutes", "idle_context"):
        for k, v in limits.get(part, {}).items():
            if check(f"limits.{part}.{k}", v, int):
                if part == "running_at_most" and k not in ("1", "2", "3"):
                    out.append(f"limits.{part}.{k}: must be a priority, 1 to 3")
                if part in ("cache_minutes", "idle_context") and v < 1:
                    out.append(f"limits.{part}.{k}: must be 1 or more")
    for part in ("free_wait_minutes", "free_again_minutes"):
        if part in limits and limits[part] < 1:
            out.append(f"limits.{part}: must be 1 or more")
    if "prepare_minutes" in limits and not 2 <= limits["prepare_minutes"] <= 5:
        out.append("limits.prepare_minutes: must be 2 to 5")
    if "quiet" in limits:
        try:
            quiet_window(limits["quiet"])
        except No as e:
            out.append(f"limits.quiet: {e}")
    words("limits.nogo_now", limits.get("nogo_now", []))
    for name, m in each("machines", c.get("machines", {}), {}, {"group": str}).items():
        if "group" in m:
            check(f"machines.{name}.group", m["group"], str, list(limits.get("machine_groups", {})))
    return out


def missed(db, old, cfg):
    """What open work needs and new settings don't have."""
    lost = []

    def need(part, name, known, why):
        text = f"{part}.{name}: can't go, {why}"
        if name not in known and text not in lost:
            lost.append(text)

    for t in db.execute(f"SELECT * FROM task WHERE {OPEN}").fetchall():
        need("kinds", t["kind"], cfg["kinds"], f"task {t['id']} is of this kind")
        need("levels", t["level"], cfg["levels"], f"task {t['id']} has it")
        if t["member"]:
            need("members", t["member"], cfg["members"],
                 f"task {t['id']} is its task. eng team apply hands it on. To give it away: eng edit --only")
        for m in col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"]):
            need("machines", m, cfg.get("machines", {}), f"task {t['id']} uses it")
        for who in col(db, "SELECT DISTINCT who FROM task_who WHERE task = ?", t["id"]):
            need("members", who, names_in(cfg), f"task {t['id']} names it")
    mine = col(db, "SELECT machine FROM machine_use WHERE team = ?", folder())
    for m in mine:
        need("machines", m, cfg.get("machines", {}), "it is in use")
    for m in loop.machine_holds_state(db, old)[0]:
        need("machines", m, cfg.get("machines", {}), "it is held")
    if mine and cfg.get("machines_db") != old.get("machines_db"):
        lost.append(f"machines_db: can't change, {', '.join(mine)} is in use")
    return lost


def names_in(cfg):
    return set(cfg["members"]) | {m["group"] for m in cfg["members"].values()}


def called(cfg, who):
    """The name of a member today. Leads and groups are their own names."""
    return cfg["members"].get(who, {}).get("name", who)


def whose(given, here=None):
    """The id behind a name: today's or an old one. If two members had the name, the window it comes from decides."""
    cfg = team()
    if given in cfg["members"] or given in names_in(cfg) or given in cfg["meta"]["lead"]:
        return given
    with data() as db:
        ids = {i for i, m in cfg["members"].items() if m["name"] == given}
        ids |= set(col(db, "SELECT member FROM old_name WHERE name = ?", given))
    if len(ids) < 2:
        return [*ids, given][0]
    if here and (who := here()) in ids:
        return who
    which = " or --from ".join(sorted(ids))
    raise No(f"{given} is a name that {len(ids)} members had. Who is it: --from {which}?")


def lead_only(cfg, who, what):
    if who not in cfg["meta"]["lead"]:
        raise No(f"only {', '.join(cfg['meta']['lead'])} can {what}")


def init():
    d = folder()
    new = not os.path.isdir(d)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".gitignore"), "w") as f:
        f.write("*\n")
    return f"{'made' if new else 'it was there already:'} {d}\n" \
           "Next: write a team.json (start from team.example.json) and give it: eng config FILE"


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
        lead_only(team(), who, "change the settings")
        wrong = [f"members.{i}.{k}: changes only with eng team apply" for i, m in team()["members"].items()
                 for k in ("name", "window") if i in cfg["members"] and m.get(k) != cfg["members"][i].get(k)]
    if not wrong and os.path.exists(file):
        with data() as db:
            wrong = missed(db, team(), cfg)
    if wrong:
        raise No("nothing was changed\n  " + "\n  ".join(wrong))
    write(cfg)
    with data() as db:
        loop.remember_tmux(db, cfg)
        note(db, who or "lead", None, "new settings")
    summary = f"{cfg['meta']['project']}: {len(cfg['members'])} members, {len(cfg.get('machines', {}))} machines"
    warn = warn_free_ok(cfg, (file, os.path.getmtime(file)))
    return f"{warn}\n{summary}" if warn else summary


def write(cfg, file="team.json"):
    file = os.path.join(folder(), file)
    with open(file + ".new", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1, ensure_ascii=False)
    os.replace(file + ".new", file)


def out(who, member, why, keep_context=False):
    """The quick stop for one member. The loop types only with the same lock, so nothing comes after this returns."""
    lead_only(team(), who, "take a member out")
    if keep_context and not why:
        raise No("--keep-context only applies when taking a member out (give a reason)")
    ids = {m["name"]: i for i, m in team()["members"].items()}
    member = ids.get(member) or whose(member)
    with data() as db:
        cfg = team()
        if member not in cfg["members"]:
            raise No(f"{member} is not a member in team.json")
        cfg["members"][member].pop("out", None)
        out_clear = dict(loop.value(db, "out_clear") or {})
        out_keep = set(loop.value(db, "out_keep") or [])
        if why:
            cfg["members"][member]["out"] = why
            if keep_context:
                out_clear.pop(member, None)
                out_keep.add(member)
            else:
                out_keep.discard(member)
                out_clear[member] = {"at": time.time(), "done": False}
        else:
            out_clear.pop(member, None)
            out_keep.discard(member)
        loop.value(db, "out_clear", out_clear)
        loop.value(db, "out_keep", sorted(out_keep))
        write(cfg)
        member = called(cfg, member)
        note(db, who, None, f"{member} is {'out: ' + why if why else 'back'}")
    return f"{member} is out: it gets no task and no typed line. Back: eng out {member}" if why else f"{member} is back"


MAX_IDLE_OK = 45 * 60


def idle_ok(who, target, until=None, why="", off=False):
    """Marks one member idle on purpose until HH:MM (at most 45 min ahead), with a required reason."""
    cfg = team()
    lead_only(cfg, who, "mark a member idle-ok")
    ids = {m["name"]: i for i, m in cfg["members"].items()}
    member = ids.get(target) or whose(target)
    if member not in cfg["members"]:
        raise No(f"{target} is not a member in team.json")
    name = called(cfg, member)
    why = why.strip()
    if off:
        if until or why:
            raise No('use either --off or --until HH:MM "WHY"')
        with data() as db:
            loop.clear_idle_ok(db, member)
            note(db, who, None, f"{name} is no longer idle-ok")
        return f"{name} is no longer idle-ok"
    if not until:
        raise No('eng idle-ok needs --until HH:MM "WHY"')
    if not why or len(why) > 300:
        raise No("eng idle-ok needs a reason (1 to 300 characters)")
    now = time.time()
    at = clock(until)
    if at - now > MAX_IDLE_OK:
        raise No("idle-ok is at most 45 minutes ahead")
    with data() as db:
        active, _ = loop.idle_ok_state(db, cfg, now)
        active[member] = {"since": now, "until": at, "why": why}
        loop.value(db, "idle_ok", active)
        pending = [w for w in (loop.value(db, "idle_ok_expired") or []) if w != member]
        loop.value(db, "idle_ok_expired", pending)
        note(db, who, None, f"{name} is idle-ok until {hm(at)}: {why}")
    return f"{name} is idle-ok until {hm(at)}: {why}"


def hold_machine(who, machine, until=None, why="", off=False):
    """Holds a machine for the lead until HH:MM with a required reason, or --off to release it."""
    cfg = team()
    lead_only(cfg, who, "hold a machine")
    if machine not in cfg.get("machines", {}):
        raise No(f"unknown machine: {machine}. Known: {', '.join(sorted(cfg.get('machines', {})))}")
    why = " ".join(why.split())
    if off:
        if until or why:
            raise No('use either --off or "WHY" --until HH:MM')
        with data() as db:
            loop.clear_machine_hold(db, machine)
            note(db, who, None, f"released {machine}")
        return f"{machine} is no longer held"
    if not until:
        raise No('eng hold-machine needs "WHY" --until HH:MM')
    if not why or len(why) > 300:
        raise No("eng hold-machine needs a reason (1 to 300 characters)")
    now = time.time()
    at = clock(until)
    with data() as db:
        use = in_use(db)
        if machine in use:
            raise No(f"{machine} belongs to task {use[machine]}: first eng free {machine}")
        active, _ = loop.machine_holds_state(db, cfg, now)
        active[machine] = {"since": now, "until": at, "why": why, "by": who}
        loop.value(db, "machine_holds", active)
        expired = dict(loop.value(db, "machine_holds_expired") or {})
        if expired.pop(machine, None) is not None:
            loop.value(db, "machine_holds_expired", expired)
        loop.drop_busy_notices(db, machine)
        note(db, who, None, f"held {machine} until {hm(at)}: {why}")
    return f"{machine} is held until {hm(at)}: {why}"


# --- the data
@contextmanager
def data():
    """One transaction that takes the write lock at its start: whoever comes second sees all that the first did.
    `machine_use` lies in the team's own database, or in machines_db, which several teams share."""
    d, shared = folder(), team().get("machines_db")
    db = sqlite3.connect(os.path.join(d, "eng.db"), timeout=PATIENCE, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("ATTACH ? AS use", (os.path.join(d, os.path.expanduser(shared or "machines.db")),))
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")       # locks both files
        db.execute("CREATE TABLE IF NOT EXISTS use.machine_use " + MACHINE_USE)
        version = col(db, "PRAGMA main.user_version")[0]
        if not col(db, "SELECT 1 FROM main.sqlite_master"):
            for one in SCHEMA.split(";")[:-1]:
                db.execute(one)
            db.execute(f"PRAGMA main.user_version = {VERSION}")
            version = VERSION
        while version in UPGRADE:
            for one in UPGRADE[version]:
                db.execute(one)
            version += 1
            db.execute(f"PRAGMA main.user_version = {version}")
        if version != VERSION:
            raise No(f"{d}/eng.db has version {version}, this eng needs {VERSION}")
        tidy(db, d)
        yield db
        if db.in_transaction:
            db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def tidy(db, d):
    """This team's folder was moved: its machines come along."""
    before = col(db, "SELECT value FROM loop WHERE name = 'folder'")
    if before != [json.dumps(d)]:
        if before and not os.path.exists(json.loads(before[0])):
            db.execute("UPDATE machine_use SET team = ? WHERE team = ?", (d, json.loads(before[0])))
        db.execute("INSERT OR REPLACE INTO loop VALUES ('folder', ?)", (json.dumps(d),))


def col(db, sql, *a): return [r[0] for r in db.execute(sql, a)]


def note(db, who, task, act):
    db.execute("INSERT INTO log (at, who, task, act) VALUES (?,?,?,?)", (time.time(), who, task, act))


def hm(at):
    """HH:MM, with the day when it isn't today."""
    today = at and time.localtime(at)[:3] == time.localtime()[:3]
    return time.strftime("%H:%M" if today else "%m-%d %H:%M", time.localtime(at)) if at else ""


def get(db, no):
    t = db.execute("SELECT * FROM task WHERE id = ?", (no,)).fetchone()
    if not t:
        raise No(f"there is no task {no}")
    return t


def put(db, no, **f):
    f["changed"] = time.time()
    db.execute(f"UPDATE task SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", (*f.values(), no))


def insert(db, **f):
    f = {"state": "READY", "changed": time.time(), **f}
    sql = f"INSERT INTO task ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})"
    return db.execute(sql, tuple(f.values())).lastrowid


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


def quiet_window(text):
    """Validates HH:MM-HH:MM for --quiet, or empty string to clear."""
    if not text:
        return ""
    parts = text.split("-")
    if len(parts) != 2:
        raise No(f"not a quiet window (use HH:MM-HH:MM): {text}")
    for part in parts:
        try:
            time.strptime(part, "%H:%M")
        except ValueError:
            raise No(f"not a quiet window (use HH:MM-HH:MM): {text}") from None
    return f"{parts[0]}-{parts[1]}"


WAIT_LINE = re.compile(r"^WAIT\s+(\d{1,2}:\d{2})(?:\s|$)", re.I)


def wait_time(line):
    """HH:MM from a 'WAIT HH:MM ...' question line if valid, else None."""
    m = WAIT_LINE.match(line.strip())
    if not m:
        return None
    try:
        time.strptime(m.group(1), "%H:%M")
    except ValueError:
        return None
    return m.group(1)


# --- machines
def in_use(db):
    """{machine: task number, or "7 of <project>" when another team has it}"""
    use = {}
    for r in db.execute("SELECT * FROM machine_use"):
        use[r["machine"]] = r["task"] if r["team"] == folder() else f"{r['task']} of {r['project']}"
        if not os.path.exists(r["team"]):       # gone, moved, or its disk is away: only the lead can know. free --force
            use[r["machine"]] += ", its folder isn't there"
    return use


def held(db, no):
    return col(db, "SELECT machine FROM machine_use WHERE task = ? AND team = ? ORDER BY machine", no, folder())


def no_machine(db, cfg, no, wants):
    """Why this task can't have these machines now, or None."""
    use = in_use(db)
    held_m, _ = loop.machine_holds_state(db, cfg)
    busy = loop.busy_resources(db, cfg)
    for m in wants:
        if use.get(m, no) != no:
            return f"{m} belongs to task {use[m]}"
        if m in held_m:
            h = held_m[m]
            return f"{m} is held until {hm(h['until'])}: {h['why']}"
        if use.get(m) != no and m in busy:
            return f"{m} is busy: {busy[m]['why']}"
    used = set(use) | set(wants)
    for g, most in cfg.get("limits", {}).get("machine_groups", {}).items():
        if sum(cfg.get("machines", {}).get(m, {}).get("group") == g for m in used) > most:
            return f"only {most} machines of {g} at once"
    return None


def hold(db, cfg, no, wants, until):
    why = no_machine(db, cfg, no, wants)
    if why:
        raise No(why)
    for m in wants:
        db.execute("INSERT OR REPLACE INTO machine_use VALUES (?,?,?,?,?)",
                   (m, folder(), cfg["meta"]["project"], no, until))


# --- who gets what
def blocked(db, cfg, t):
    """Why nobody can start this READY task now, or None."""
    looks_at = col(db, "SELECT other FROM task_looks_at WHERE task = ?", t["id"])
    waits = []
    for n in col(db, "SELECT after FROM needs WHERE task = ?", t["id"]):
        if get(db, n)["state"] != "DONE":
            waits.append(n)
        elif n not in looks_at:             # done is not enough: every look at it must be over too
            waits += col(db, f"SELECT id FROM task JOIN task_looks_at ON task = id WHERE other = ? AND {OPEN}", n)
    if waits:
        return f"waits for task {', '.join(map(str, waits))}"
    if t["not_before"] and time.time() < t["not_before"]:
        return f"not before {hm(t['not_before'])}"
    why = no_machine(db, cfg, t["id"], col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"]))
    if why:
        return why
    most = cfg.get("limits", {}).get("running_at_most", {}).get(str(t["priority"]))
    running = col(db, "SELECT count(*) FROM task WHERE state = 'RUNNING' AND priority = ?", t["priority"])[0]
    if most is not None and running >= most:
        return f"{most} tasks of priority {t['priority']} run already"
    return None


def names(db, no, what): return col(db, "SELECT who FROM task_who WHERE task = ? AND what = ? ORDER BY who", no, what)


def not_for(db, cfg, t, who):
    """Why the task's own rules keep this member away, or None."""
    me = cfg["members"][who]
    only, mine = names(db, t["id"], "only"), {who, me["group"]}
    if mine & set(names(db, t["id"], "never")) or (only and not mine & set(only)):
        return "it is for somebody else"
    if t["level"] not in me["levels"] and who not in only:          # the lead may name a member for a harder task
        return f"its level is {t['level']}"
    return None


def misfit(db, cfg, t, who):
    """Why this member can't have it, or None."""
    if cfg["members"][who].get("out"):
        return f"you are out: {cfg['members'][who]['out']}"
    seen = "SELECT 1 FROM worked_on JOIN task_looks_at ON {} = worked_on.task WHERE {} = ? AND member = ?"
    if col(db, seen.format("other", "task_looks_at.task"), t["id"], who):
        return "it looks at your own work"
    if col(db, seen.format("task_looks_at.task", "other"), t["id"], who):
        return "you looked at it"
    if t["member"] not in (None, who):
        return f"it belongs to {called(cfg, t['member'])}"
    return not_for(db, cfg, t, who)


def rest_until(db, cfg, who, now=None):
    """Timestamp until which member who rests after its last ended task, or None."""
    mins = cfg["members"].get(who, {}).get("rest_minutes")
    if not mins:
        return None
    ended = (loop.value(db, "rest_from") or {}).get(who)
    if ended is None:
        return None
    until = ended + mins * 60
    return until if until > (time.time() if now is None else now) else None


def record_rest(db, who, at=None):
    """Records when member who finished a non-side task (DONE, GO, RED, NOGO, handed back)."""
    rest = dict(loop.value(db, "rest_from") or {})
    rest[who] = time.time() if at is None else at
    loop.value(db, "rest_from", rest)


def answered_own_task(db, t, who):
    """True when READY task t belongs to who and its latest report is an ANSWER."""
    if t["member"] != who:
        return False
    last = db.execute("SELECT state FROM report WHERE task = ? ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
    return bool(last and last["state"] == "ANSWER")


def rest_reason(db, cfg, t, who, reservations=None, now=None):
    """Reason why resting member who cannot take READY task t now, or None."""
    until = rest_until(db, cfg, who, now)
    if not until:
        return None
    if reservations is None:
        reservations = loop.value(db, "reservations") or {}
    if reservations.get(str(t["id"]), {}).get("member") == who:
        return None
    if answered_own_task(db, t, who):
        return None
    return f"rests until {hm(until)}"


def member_free(db, cfg, who, t, states, reservations):
    """True when member who can take READY task t right now (not running, not out, not resting, quota left, not held)."""
    m = cfg["members"].get(who)
    if not m or m.get("out"):
        return False
    if rest_until(db, cfg, who):
        return False
    if running(db, who) is not None:
        return False
    if t["side"] and side_running(db, who) is not None:
        return False
    if not t["side"]:
        my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
        if my_res is not None and my_res != t["id"]:
            return False
    typed_next = not m.get("send")
    if db.execute(
        "SELECT 1 FROM task WHERE member = ? AND state IN ('WAITS','RED') "
        f"AND NOT (state = 'RED' AND {LOOK}) "
        "AND NOT (? AND state = 'WAITS' AND hold = '') LIMIT 1",
        (who, typed_next),
    ).fetchone():
        return False
    if states is not None:
        s = states.get(who)
        if s is None:
            return False
        if s.get("state") != "idle" and not (s.get("state") == "shell" and not m.get("state")):
            return False
        if s.get("quota") is not None and s["quota"] < 1:
            return False
    return True


def preferred_free(db, cfg, t, states, reservations, who):
    """One-line reason why READY task t is left for a free preferred member instead of who, or None."""
    if reservations.get(str(t["id"]), {}).get("member") == who:
        return None
    level = t["level"]
    me = cfg["members"][who]
    if level not in me.get("takes_first", ()):
        tf = [n for n, m in cfg["members"].items()
              if n != who and level in m.get("takes_first", ())
              and misfit(db, cfg, t, n) is None and member_free(db, cfg, n, t, states, reservations)]
        if tf:
            return f"left for {', '.join(called(cfg, n) for n in tf)} (takes {level} first)"
    if not me.get("first") and level not in me.get("takes_first", ()):
        ff = [n for n, m in cfg["members"].items()
              if n != who and m.get("first")
              and misfit(db, cfg, t, n) is None and member_free(db, cfg, n, t, states, reservations)]
        if ff:
            return f"left for {', '.join(called(cfg, n) for n in ff)} (first)"
    return None


def pick(db, cfg, who, side_only=False):
    """(the best task that fits this member or None, the reasons against the others)"""
    fits, why, aside = [], [], side_running(db, who)
    reservations = loop.value(db, "reservations") or {}
    deferred = loop.value(db, "deferred") or {}
    states = loop.value(db, "states")
    my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
    now = time.time()
    for t in db.execute("SELECT * FROM task WHERE state = 'READY' ORDER BY id").fetchall():
        reason = blocked(db, cfg, t) or misfit(db, cfg, t, who) or rest_reason(db, cfg, t, who, reservations, now)
        if not reason and t["side"] and aside:
            reason = "one side task at a time"
        if not reason and not t["side"]:
            if my_res is not None and t["id"] != my_res:
                r = reservations.get(str(my_res), {})
                reason = f"reserved for task {my_res} at {hm(r.get('not_before'))}"
            elif str(t["id"]) in reservations:
                r = reservations[str(t["id"])]
                holder = r.get("member")
                if holder and holder != who:
                    # Keep a reserved timed task for its reserved member while it is free (or before its time)
                    if (r.get("not_before") or 0) > now:
                        reason = f"reserved for {called(cfg, holder)}"
                    elif running(db, holder) is None and not cfg["members"].get(holder, {}).get("out"):
                        hs = (states or {}).get(holder)
                        if hs is None or (hs.get("state") in ("idle", "shell") and (hs.get("quota") is None or hs["quota"] >= 1)):
                            reason = f"reserved for {called(cfg, holder)}"
        if not reason:
            reason = preferred_free(db, cfg, t, states, reservations, who)
        if reason:
            why.append(f"  {t['id']}: {reason}")
        else:
            fits.append(t)
    first = [n for n, m in cfg["members"].items() if m.get("first")]
    my_takes = set(cfg["members"][who].get("takes_first", ()))
    hard_levels = {lv for m in cfg["members"].values() for lv in m.get("takes_first", ())}

    def order(t):
        prefer = (deferred.get(str(t["id"])) or {}).get("prefer")
        leave = who not in first and t["level"] not in my_takes and any(misfit(db, cfg, t, n) is None for n in first)
        return (t["member"] != who, t["level"] not in my_takes, t["level"] not in hard_levels,
                prefer != who, t["priority"], leave, -cfg["levels"].index(t["level"]), t["id"])
    return min((t for t in fits if t["side"] or not side_only), key=order, default=None), why


def running(db, who):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND member = ? AND NOT side", (who,)).fetchone()


def side_running(db, who):
    return db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND member = ? AND side", (who,)).fetchone()


def last_task(db, who):
    """The id of the last non-side task this member worked on, or None."""
    row = db.execute(
        "SELECT log.task FROM log JOIN task ON task.id = log.task "
        "WHERE log.who = ? AND NOT task.side "
        "AND (log.act IN ('started', 'answer started') "
        "     OR log.act LIKE 'DONE:%' OR log.act LIKE 'GO:%' OR log.act LIKE 'GREEN:%' "
        "     OR log.act LIKE 'RED:%' OR log.act LIKE 'RED (%' OR log.act LIKE 'NOGO:%' "
        "     OR log.act LIKE 'QUESTION:%' OR log.act LIKE 'WAIT:%' OR log.act LIKE 'handed back:%') "
        "ORDER BY log.id DESC LIMIT 1", (who,)).fetchone()
    return row[0] if row else None


def continues_work(db, t, who):
    """True when READY task t continues who's earlier work (comes back to its builder, or --continues its last task)."""
    if t["member"] == who:
        return True
    prev = t["continues"]
    if not prev:
        return False
    row = db.execute("SELECT member FROM task WHERE id = ?", (prev,)).fetchone()
    return bool(row and row["member"] == who and last_task(db, who) == prev)


def start(db, cfg, t, who):
    due = time.time() + t["minutes"] * 60 if t["minutes"] else None
    put(db, t["id"], state="RUNNING", member=who, due=due)
    db.execute("INSERT OR IGNORE INTO worked_on VALUES (?,?)", (t["id"], who))
    hold(db, cfg, t["id"], col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"]), due)
    loop.clear_idle_ok(db, who)
    res = dict(loop.value(db, "reservations") or {})
    if res.pop(str(t["id"]), None) is not None:
        loop.value(db, "reservations", res)
    deferred = dict(loop.value(db, "deferred") or {})
    if str(t["id"]) in deferred and deferred[str(t["id"])].get("prefer"):
        deferred[str(t["id"])] = {**deferred[str(t["id"])], "prefer": None}
        loop.value(db, "deferred", deferred)
    note(db, who, t["id"], "started")


def messages(db, who):
    """What this member has to hear, once."""
    new = col(db, "SELECT text FROM message WHERE member = ? ORDER BY id", who)
    db.execute("DELETE FROM message WHERE member = ?", (who,))
    return shuffle.news(db, who) + new


def message(db, who, text):
    db.execute("INSERT INTO message (member, text) VALUES (?,?)", (who, text))


def stopped(t): return f"STOPPED: task {t['id']}: {t['hold']}. Don't go on with it"


def is_look(db, t):
    return t["kind"] == "look" or bool(col(db, "SELECT 1 FROM task_looks_at WHERE task = ?", t["id"]))


def present(db, who, t, head, out):
    """Adds the lines that tell a member its task."""
    look = is_look(db, t)
    word = "GO|NOGO" if look else "DONE"
    rep = f"{command('report', who)} {t['id']} {word} \"<one line>\" --file <report file>"
    if t["job"]:
        out.insert(0, f"Read {t['job']} and report with: {rep}")
    out.extend([head, describe(db, get(db, t["id"])), f"Report: {rep}", "Start now, don't ask first."])
    state_file = ((loop.value(db, "deferred") or {}).get(str(t["id"])) or {}).get("file")
    if state_file:
        out.append(f"Continue from state file: {state_file}")
    quiet = (loop.value(db, "task_quiet") or {}).get(str(t["id"]))
    if quiet:
        end_hm = quiet.split("-", 1)[1]
        out.append(
            f"Quiet time {quiet}: don't run builds or tests then. "
            f"To wait until after it, save your state and run: {command('later', who)} {t['id']} {end_hm} --file <state file>"
        )
    if look:
        out.append(f"Needs the lead at once on NOGO? Add --escalate")
    else:
        out.append(f"RED and going on? {command('report', who)} {t['id']} RED \"<one line>\" --file <report file> --keep (keeps task and machines)")
    if t["kind"] in ("run", "steps"):
        out.append(f"Waiting for a log? {command('until', who)} {t['id']} --file <log> --match <text> --by HH:MM")


def ask(db, cfg, who, no, mine):
    """Why this member may not have exactly this task now, or None."""
    t = get(db, no)
    if t["state"] != "READY":
        return f"it is {t['state']}" + (f" ({called(cfg, t['member'])})" if t["member"] else "")
    reason = blocked(db, cfg, t) or misfit(db, cfg, t, who) or rest_reason(db, cfg, t, who)
    if reason:
        return reason
    if not t["side"] and mine:
        return f"task {mine['id']} runs with you. Report it first"
    if t["side"] and side_running(db, who):
        return "one side task at a time"
    return None


def consume_untils(db, who, shown_ids):
    """Lines for ended waits on this member's tasks, removing them so each is printed once."""
    untils = dict(loop.value(db, "untils") or {})
    lines, changed = [], False
    for key in list(untils):
        u = untils[key]
        if u["member"] != who or not u.get("ended"):
            continue
        no = u["task"]
        if shown_ids is not None and no not in shown_ids:
            continue
        if u["ended"] == "matched":
            lines.append(f"WAIT ENDED: task {no} matched {u['matched']!r} in {u['file']}")
            lines.append(f"Line: {u['line']}")
        else:
            lines.append(f"WAIT ENDED: task {no} timed out at {hm(u['by'])} ({u['file']})")
        untils.pop(key)
        changed = True
    if changed:
        loop.value(db, "untils", untils)
    return lines


def give(db, cfg, who, only=None):
    """The task this member has, or the best one that fits, which starts. The answer to print.
    With only: exactly this task, or an error that says why not."""
    out = loop.dead(db) + messages(db, who)
    out += [stopped(t) for t in db.execute("SELECT * FROM task WHERE hold <> '' AND member = ?", (who,))]
    waits = ("SELECT id FROM task WHERE state IN ('WAITS','RED') AND hold = '' AND member = ? "
             f"AND NOT (state = 'RED' AND {LOOK}) ORDER BY id")
    out += [f"waiting for the lead's answer on task {n}" for n in col(db, waits, who)]
    out += [f"Side task {t['id']} runs with you too: {t['title']}. All of it: eng show {t['id']}" for t in
            db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND side AND member = ? ORDER BY id", (who,))]
    t, side = running(db, who), None
    if only is not None:
        want = get(db, only)
        if want["state"] == "RUNNING" and want["member"] == who:        # it is yours: shown again
            out += consume_untils(db, who, {only})
            present(db, who, want, "ALSO YOURS, A SIDE TASK" if want["side"] else "YOUR TASK", out)
            return "\n".join(out)
        why = ask(db, cfg, who, only, t)
        if why:
            raise No(f"task {only} is not for you now: {why}")
        start(db, cfg, want, who)
        present(db, who, want, "ALSO YOURS, A SIDE TASK" if want["side"] and t else "YOUR TASK", out)
        return "\n".join(out)
    if t:                                               # a side task may start beside it
        side = pick(db, cfg, who, side_only=True)[0]
    else:
        t, why = pick(db, cfg, who)
        if not t:
            out += consume_untils(db, who, None)
            side_run = side_running(db, who)
            if side_run:
                present(db, who, side_run, "YOUR TASK", out)
                return "\n".join(out + (["NO OTHER TASK FITS"] + why if why else []))
            until = rest_until(db, cfg, who)
            empty = [f"  rests until {hm(until)}"] if until else ["  no task is READY"]
            return "\n".join(out + ["NO TASK FITS"] + (why or empty))
        start(db, cfg, t, who)

    out += consume_untils(db, who, None)
    present(db, who, t, "YOUR TASK", out)
    if side:
        start(db, cfg, side, who)
        present(db, who, side, "ALSO YOURS, A SIDE TASK", out)
    return "\n".join(out)


def command(name, who):
    """A command that works in any folder and window."""
    return f"python3 {shlex.quote(os.path.abspath(__file__))} {name} --dir {shlex.quote(folder())} --from {who}"


def describe(db, t):
    no = t["id"]
    linked = {}
    for k, (table, c) in LINKS.items():
        linked[k] = ", ".join(map(str, col(db, f"SELECT {c} FROM {table} WHERE task = ?", no)))
    cfg = team()
    who = {k: ", ".join(called(cfg, w) for w in names(db, no, k)) for k in NAMES}
    quiet = (loop.value(db, "task_quiet") or {}).get(str(no))
    state_file = ((loop.value(db, "deferred") or {}).get(str(no)) or {}).get("file")
    escalate = no in set(loop.value(db, "escalate_tasks") or [])
    rows = [("Job", t["job"]), ("Done when", t["done_when"]), ("Machines", linked["machines"]),
            ("After", linked["after"]), ("Looks at", linked["look_at"]), ("Continues", t["continues"]),
            ("Only", who["only"]), ("Never", who["never"]),
            ("Needs a look", t["needs_look"] and (f"by {who['look_by']}" if who["look_by"] else "yes")),
            ("Look level", t["look_level"]),
            ("Side task", t["side"] and "it leaves its member free for others"),
            ("Escalate", escalate and "yes"),
            ("Minutes", t["minutes"]),
            ("Not before", hm(t["not_before"])), ("Quiet", quiet), ("State file", state_file),
            ("Until", hm(t["due"])), ("On hold", t["hold"]), ("Note", t["note"])]
    for r in db.execute("SELECT * FROM report WHERE task = ? AND state IN ('QUESTION','ANSWER') ORDER BY id", (no,)):
        rows.append((r["state"].capitalize(), r["line"] + (f" ({r['file']})" if r["file"] else "")))
    head = f"Task {no} (priority {t['priority']}, {t['kind']}, {t['level']}): {t['title']}"
    return "\n".join([head] + [f"{k}: {v}" for k, v in rows if v])


# --- the commands of the members
def next_task(who, task=None):
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json" + (". The lead uses add, edit, answer, status and show"
                                                         if who in cfg["meta"]["lead"] else ""))
    with data() as db:
        return give(db, cfg, who, task)


def checked(line, file):
    """The line and the file of a report or an answer."""
    line = " ".join(line.split())
    if not line or len(line) > 300:
        raise No("the line is empty or over 300 characters. Put more into the file")
    if file and not (os.path.isfile(file) and os.path.getsize(file)):
        raise No(f"the file is missing or empty: {file}")
    return line, os.path.abspath(file) if file else ""


def store(db, no, state, who, line, file):
    rid = db.execute("INSERT INTO report (at, task, state, member, line, file) VALUES (?,?,?,?,?,?)",
                     (time.time(), no, state, who, line, file)).lastrowid
    label = "RED (going on)" if state == "RED_KEEP" else state
    note(db, who, no, f"{label}: {line}")
    return rid


def report(who, no, state, line, file="", keep=False, escalate=False):
    cfg = team()
    if state not in REPORTS:
        raise No(f"the state is one of {', '.join(REPORTS)}")
    if keep and state != "RED":
        raise No("--keep is only for RED")
    if escalate and state != "NOGO":
        raise No("--escalate is only for NOGO")
    line, file = checked(line, file)
    with data() as db:
        t = get(db, no)
        look = is_look(db, t)
        if look and state == "DONE":
            raise No("a look task takes GO or NOGO, not DONE")
        if not look and state in ("GO", "NOGO"):
            raise No(f"{state} is only for a look task")
        if keep and look:
            raise No("--keep is not for a look task")
        if state in ("DONE", "RED", "GO", "NOGO") and not file:
            raise No(f"{state} needs --file with a report")
        if t["member"] not in (None, who):
            raise No(f"task {no} belongs to {called(cfg, t['member'])}")
        if t["state"] == "READY" or not t["member"]:
            raise No(f"task {no} was not started: eng next")
        ended = t["state"] in ("DONE", "DROPPED")
        if keep and (ended or (not t["hold"] and t["state"] != "RUNNING")):
            raise No(f"task {no} is {t['state']}, not RUNNING")
        wait_hm = wait_time(line) if (state == "QUESTION" and not ended and not t["hold"] and t["state"] == "RUNNING") else None
        stored_state = "WAIT" if wait_hm else ("RED_KEEP" if keep else state)
        rid = store(db, no, stored_state, who, line, file)
        if escalate:
            esc = sorted(set(loop.value(db, "escalated_reports") or []) | {rid})
            loop.value(db, "escalated_reports", esc)
        out = [f"stored: task {no} {'RED (going on)' if keep else stored_state}"]
        more = (not keep and who in cfg["members"]
                and (state in ("DONE", "GO") or (state == "QUESTION" and not ended)
                     or (state in ("RED", "NOGO") and look and not ended and not t["hold"])))
        if ended:                                   # an addition, or the same report again
            out[0] += f". It stays {t['state']}"
        elif t["hold"]:                             # only the lead ends a stop
            if state != "GREEN":
                put(db, no, note=line)
            out += [] if more else [stopped(t)]
        elif keep:
            put(db, no, note=line)
            machines = held(db, no)
            have = f" with {', '.join(machines)}" if machines else ""
            out.append(f"Task {no} keeps running{have} until you report again or run eng free")
        elif wait_hm:
            at = clock(wait_hm)
            drop_until(db, no)
            put(db, no, state="READY", not_before=at, due=None, note=line)
            if file:
                deferred = dict(loop.value(db, "deferred") or {})
                deferred[str(no)] = {"file": file, "prefer": who, "at": time.time()}
                loop.value(db, "deferred", deferred)
            note(db, "eng", no, f"not before {hm(at)} (from WAIT)")
            out.append(f"Task {no} is READY, not before {hm(at)}")
            out += [f"{m} stays yours. When nothing of yours runs there: eng free {m}" for m in held(db, no)]
        elif state != "GREEN":
            out += settle(db, cfg, t, state, line, file)
        big = more and over_limit(db, cfg, who)         # no gap, unless its context must be cleared first
        out += [give(db, cfg, who)] if more and not big else messages(db, who)
        out += [big] if big else []
    return "\n".join(out)


def over_limit(db, cfg, who):
    """A line when this member's context must be cleared before the next task. Else None.
    A member that waits for an answer is never cleared, so it goes on at once."""
    m = cfg["members"][who]
    limit = m.get("context")
    used = (loop.value(db, "states") or {}).get(who, {}).get("used", 0)
    if loop.never_type(db, who, "idle"):
        return None
    if limit and used >= limit:
        return f"Your context is {used // 1000}k, over its limit of {limit // 1000}k. eng clears it first, then eng next gives the next task"
    if not m.get("state") and not m.get("send") and used >= loop.WORTH and not running(db, who):
        t, _ = pick(db, cfg, who)
        if t and not continues_work(db, t, who):
            return f"Your context is {used // 1000}k and task {t['id']} is new work. eng clears it first, then eng next gives the next task"
    return None


def settle(db, cfg, t, state, line, file):
    """What DONE, GO, RED, NOGO and QUESTION change. Lines for the member."""
    no, out = t["id"], []
    drop_until(db, no)
    new = "RED" if t["state"] == "RED" and state == "QUESTION" else REPORTS[state]
    put(db, no, state=new, note=line, due=None)
    if state in ("DONE", "GO", "RED", "NOGO") and not t["side"] and t["member"]:
        record_rest(db, t["member"])
    if state in ("DONE", "GO"):
        db.execute("DELETE FROM machine_use WHERE task = ? AND team = ?", (no, folder()))
        for key in ("deferred", "reservations", "task_quiet"):
            d = dict(loop.value(db, key) or {})
            if d.pop(str(no), None) is not None:
                loop.value(db, key, d)
        looks = db.execute("SELECT * FROM task JOIN task_looks_at ON task = id WHERE other = ? AND state <> 'DROPPED'",
                           (no,)).fetchall()
        for look in looks:
            if look["state"] in ("RED", "DONE"):    # it judged an older state of the work
                again = still(cfg, look["member"])
                put(db, look["id"], state="READY", member=again, note=f"task {no} is done again: {line} ({file})")
                note(db, "eng", look["id"], f"back to {called(cfg, again) or 'anybody'}: task {no} is done again")
                out.append(f"Task {look['id']}, the second look, goes to {called(cfg, again) or 'anybody'} again")
        if t["needs_look"] and not looks:
            new = insert(db, title=f"Second look at task {no}: {t['title']}", kind="look", priority=t["priority"],
                         level=t["look_level"] or t["level"], job=file)
            db.execute("INSERT INTO task_looks_at VALUES (?,?)", (new, no))
            for who in names(db, no, "look_by"):
                db.execute("INSERT INTO task_who VALUES (?,?,'only')", (new, who))
            note(db, "eng", new, f"made: task {no} needs a look")
            out.append(f"Task {new} is the second look, somebody else does it")
    else:
        out += [f"{m} stays yours. When nothing of yours runs there: eng free {m}" for m in held(db, no)]
    if state in ("RED", "NOGO"):
        label = "NO GO" if state == "NOGO" else "RED"
        for n in col(db, "SELECT other FROM task_looks_at WHERE task = ?", no):
            work = get(db, n)
            if work["state"] == "DONE":
                back = still(cfg, work["member"])
                put(db, n, state="READY", member=back, note=f"look {no} is {label}: {line} ({file})")
                note(db, "eng", n, f"back to {called(cfg, back) or 'anybody'}: look {no} is {label}")
                out.append(f"Task {n} goes back to {called(cfg, back) or 'anybody'}")
    return out


def still(cfg, who): return who if who in cfg["members"] else None


def drop_until(db, no):
    untils = dict(loop.value(db, "untils") or {})
    if untils.pop(str(no), None) is not None:
        loop.value(db, "untils", untils)


def later(who, no=None, when=None, file=""):
    """Hands the clock for a running task to eng: checks state file, returns task to READY, schedules context clear."""
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    if no is None:
        with data() as db:
            mine = running(db, who)
        if not mine:
            return "You have no running task to defer."
        return (
            f"Don't sleep on a long timer for task {mine['id']}.\n"
            f"Save your state to a file and run:\n"
            f"  {command('later', who)} {mine['id']} HH:MM --file <state file>\n"
            "Then cancel any running timer and end your turn. eng keeps the clock, clears your context, and gives the task back at HH:MM."
        )
    if not when:
        raise No("eng later TASK HH:MM|now --file STATE needs a time (HH:MM or now)")
    if not file:
        raise No("eng later needs --file STATE")
    _, file = checked("-", file)
    now = time.time()
    if now - os.path.getmtime(file) > loop.LATER:
        raise No(f"this file is older than {loop.mins(loop.LATER)}. Write down where you are now")
    not_before = None if when.lower() == "now" else clock(when)
    cur = loop.session_of(cfg, who)
    entry = dict(at=now, file=file, deferred_task=no, **({"session": cur["session"]} if cur.get("session") else {}))
    with data() as db:
        t = get(db, no)
        if t["state"] != "RUNNING" or t["member"] != who:
            raise No(f"task {no} does not run with {called(cfg, who)}")
        drop_until(db, no)
        db.execute("DELETE FROM machine_use WHERE task = ? AND team = ?", (no, folder()))
        put(db, no, state="READY", member=None, due=None, not_before=not_before)
        deferred = dict(loop.value(db, "deferred") or {})
        deferred[str(no)] = {"file": file, "prefer": who, "at": now}
        loop.value(db, "deferred", deferred)
        loop.value(db, "saved", {**(loop.value(db, "saved") or {}), who: entry})
        when_label = hm(not_before) if not_before else "now"
        note(db, who, no, f"later until {when_label}: {file}")
    if not_before:
        return f"deferred task {no} until {hm(not_before)}. State saved ({file}). End your turn now; your context will be cleared"
    return f"returned task {no} to READY. State saved ({file}). End your turn now; your context will be cleared"


def stop_msg(who):
    """Fixed instructions printed when a reserved busy member runs `eng stop`."""
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    with data() as db:
        reservations = loop.value(db, "reservations") or {}
        res = next(((int(tid), r) for tid, r in reservations.items() if r.get("member") == who), None)
        mine = running(db, who)
    if not res:
        return "No timed task is reserved for you right now."
    tid, r = res
    due_hm = hm(r.get("not_before")) or "soon"
    if mine:
        return (
            f"A timed task ({tid}) is due at {due_hm}. Bring task {mine['id']} to a safe stop, "
            f"save your state with:\n  {command('later', who)} {mine['id']} now --file <state file>\n"
            "or report if you are done."
        )
    return f"A timed task ({tid}) is due at {due_hm}. Stay ready for it."


def end_wait_msg(who):
    """Fixed instructions printed when an external member still has a timer or background command before /clear."""
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    return (
        "Your context needs to be cleared, but a timer or background command is still running. "
        "Cancel any timer and wait for or stop your background command, then end your turn."
    )


def until(who, no, file, matches, by):
    """Records a local log wait for a running task. The loop watches only new bytes at the end."""
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    if not file or not file.strip():
        raise No("--file must not be empty")
    if not matches or any(not m for m in matches):
        raise No("--match must not be empty")
    path = os.path.abspath(os.path.expanduser(file))
    end = clock(by)
    try:
        pos = os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        pos = 0
    with data() as db:
        t = get(db, no)
        if t["member"] != who or t["state"] != "RUNNING":
            raise No(f"task {no} does not run with you")
        now = time.time()
        untils = dict(loop.value(db, "untils") or {})
        untils[str(no)] = dict(id=int(now * 1000), task=no, member=who, file=path, matches=list(matches),
                               by=end, pos=pos, at=now, ended=None, ended_at=None, matched=None, line=None)
        loop.value(db, "untils", untils)
        note(db, who, no, f"waits for {path} until {hm(end)}")
    return f"watching {path} for {', '.join(matches)} until {hm(end)}"


def take(who, machine, no, until):
    cfg = team()
    if machine not in cfg.get("machines", {}):
        raise No(f"the machines are {', '.join(cfg.get('machines', {}))}")
    with data() as db:
        t = get(db, no)
        if t["member"] != who or t["state"] != "RUNNING":
            raise No(f"task {no} does not run with you")
        until = clock(until)
        hold(db, cfg, no, [machine], until)
        note(db, who, no, f"took {machine} until {hm(until)}")
    return f"{machine} is yours until {hm(until)}"


def free(who, machine, force=False):
    cfg = team()
    if force:
        lead_only(cfg, who, "use --force")
    with data() as db:
        no = in_use(db).get(machine)
        if no is None:
            if machine in loop.machine_holds_state(db, cfg)[0]:
                raise No(f"{machine} is held by the lead: eng hold-machine {machine} --off")
            raise No(f"{machine} is not in use")
        mine = isinstance(no, int) and (get(db, no)["member"] == who or who in cfg["meta"]["lead"])
        if not mine and not force:
            raise No(f"{machine} belongs to task {no}")
        db.execute("DELETE FROM machine_use WHERE machine = ?", (machine,))
        owner = isinstance(no, int) and get(db, no)["member"]
        if owner and owner != who:
            message(db, owner, f"{machine} was taken from you by {called(cfg, who)}, task {no}. Don't use it")
        note(db, who, no if isinstance(no, int) else None, f"freed {machine} of task {no}")
    return f"{machine} is free"


def free_task(who, no, why):
    """Hands a running task back: READY again, never for the same member, and the lead gets a notice."""
    cfg = team()
    why, _ = checked(why, "")
    with data() as db:
        t = get(db, no)
        if t["member"] != who or t["state"] != "RUNNING":
            raise No(f"task {no} does not run with you")
        if held(db, no):
            raise No(f"it still holds {', '.join(held(db, no))}: eng free")
        put(db, no, state="READY", member=None, due=None, note=f"{called(cfg, who)} handed it back: {why}")
        drop_until(db, no)
        db.execute("INSERT OR IGNORE INTO task_who VALUES (?,?,?)", (no, who, "never"))
        at = time.time()
        if not t["side"]:
            record_rest(db, who, at)
        lid = db.execute("INSERT INTO log (at, who, task, act) VALUES (?,?,?,?)",
                         (at, who, no, f"handed back: {why}")).lastrowid
        loop.keep(db, [loop.notice("NOW", f"freed {lid}", who, no, f"handed back: {why}", "lead")], at)
    return f"task {no} is READY again, never for {called(cfg, who)}"


# --- the commands of the lead
def answer(who, no, text, file=""):
    """The member goes on with the task: at once, or first of all when they have another one or its machine is taken."""
    cfg = team()
    lead_only(cfg, who, "answer")
    text, file = checked(text, file)
    with data() as db:
        t = get(db, no)
        if t["state"] not in ("WAITS", "RED") or t["hold"] or not t["member"]:
            raise No(f"nobody waits for an answer to task {no}: it is {t['state']}")
        store(db, no, "ANSWER", who, text, file)
        put(db, no, state="READY", note="")
        away = cfg["members"][t["member"]].get("out")
        busy = side_running if t["side"] else running
        if not away and not busy(db, t["member"]) and not blocked(db, cfg, get(db, no)):
            start(db, cfg, t, t["member"])
            note(db, t["member"], no, "answer started")
            return f"stored. Task {no} runs again with {called(cfg, t['member'])}"
        return f"stored. Task {no} comes first at {called(cfg, t['member'])}'s next: eng next"


def change(who, no, opts):
    """Adds a task (no is None) or edits one. opts: only what was given."""
    cfg, opts = team(), dict(opts)
    lead_only(cfg, who, "add and edit tasks")
    links = {k: opts.pop(k) for k in LINKS if k in opts}
    ids = {m["name"]: i for i, m in cfg["members"].items()}
    people = {k: [ids.get(w) or whose(w) for w in opts.pop(k)] for k in NAMES if k in opts}
    if no is None:
        opts.setdefault("priority", 2)
        opts.setdefault("level", cfg["kinds"].get(opts["kind"], {}).get("level"))
    known(("kind", [opts.get("kind")], cfg["kinds"]), ("level", [opts.get("level"), opts.get("look_level")], cfg["levels"]),
          ("machine", links.get("machines", []), cfg.get("machines", {})),
          ("member", [w for given in people.values() for w in given], names_in(cfg)))
    if not opts.get("title", "-").strip():
        raise No("the title is empty")
    if opts.get("minutes", 1) < 1:
        raise No("--minutes must be 1 or more")
    if opts.get("not_before"):
        opts["not_before"] = clock(opts["not_before"])
    quiet = quiet_window(opts.pop("quiet")) if "quiet" in opts else None
    escalate = opts.pop("escalate") if "escalate" in opts else None
    if people.get("look_by"):
        opts["needs_look"] = True
    if opts.get("hold"):
        opts["state"] = "WAITS"
    with data() as db:
        if opts.get("continues") is not None:
            get(db, opts["continues"])
            if no is not None and opts["continues"] == no:
                raise No(f"task {no} cannot continue itself")
        if no is None:
            t, act = None, "added"
            no = insert(db, **opts)
        else:
            extra = [*opts, *links, *people, *(["quiet"] if quiet is not None else []), *(["escalate"] if escalate is not None else [])]
            t, act = get(db, no), "edited: " + ", ".join(extra)
            if "state" in opts:
                new_state(db, who, t, opts)
            if people.get("look_by"):
                for n in col(db, "SELECT task FROM task_looks_at WHERE other = ?", no):
                    raise No(f"task {n} is its look: eng edit {n} --only")
            if opts:
                put(db, no, **opts)
        if quiet is not None:
            qmap = dict(loop.value(db, "task_quiet") or {})
            if quiet:
                qmap[str(no)] = quiet
            else:
                qmap.pop(str(no), None)
            loop.value(db, "task_quiet", qmap)
        if escalate is not None:
            emap = set(loop.value(db, "escalate_tasks") or [])
            if escalate:
                emap.add(no)
            else:
                emap.discard(no)
            loop.value(db, "escalate_tasks", sorted(emap))
        if opts.get("state") == "DROPPED":
            for key in ("deferred", "reservations", "task_quiet"):
                d = dict(loop.value(db, key) or {})
                if d.pop(str(no), None) is not None:
                    loop.value(db, key, d)
            emap = set(loop.value(db, "escalate_tasks") or [])
            if no in emap:
                emap.discard(no)
                loop.value(db, "escalate_tasks", sorted(emap))
        set_lists(db, no, links, people)
        if t and t["state"] == "RUNNING" and "machines" in links:
            for m in set(held(db, no)) - set(links["machines"]):
                db.execute("DELETE FROM machine_use WHERE machine = ?", (m,))
            hold(db, cfg, no, set(links["machines"]) - set(held(db, no)), t["due"])
        only = names(db, no, "only")
        if len(only) == 1 and only[0] in cfg["members"] and names(db, no, "look_by") == only:
            raise No(f"nobody can look: {called(cfg, only[0])} does the work")
        now = get(db, no)
        if now["state"] == "RUNNING" and people and not_for(db, cfg, now, now["member"]):
            raise No(f"it runs with {called(cfg, now['member'])}. First --hold WHY")
        if now["state"] == "READY" and now["member"]:           # it goes back to its member, if that may still have it
            if now["member"] not in cfg["members"] or not_for(db, cfg, now, now["member"]):
                if held(db, no):
                    raise No(f"it still holds {', '.join(held(db, no))}: eng free")
                put(db, no, member=None)
        if t and t["member"] and t["state"] not in ("DONE", "DROPPED"):
            if opts.get("state") == "DROPPED":
                message(db, t["member"], f"STOPPED: task {no} was dropped. Don't go on with it")
            elif not get(db, no)["member"]:
                message(db, t["member"], f"STOPPED: task {no} is for somebody else now. Don't go on with it")
        note(db, who, no, act)
        return f"{act.split(':')[0]}\n" + describe(db, get(db, no))


def known(*checks):
    for what, given, words in checks:
        for x in given:
            if x is not None and x not in words:
                raise No(f"unknown {what}: {x}. Known: {', '.join(sorted(words))}")


def new_state(db, who, t, opts):
    """The rules for --state and --hold. Fills opts."""
    no, state = t["id"], opts["state"]
    if t["state"] == "RUNNING" and state == "READY":
        raise No(f"it runs with {called(team(), t['member'])}. First --hold WHY")
    if t["state"] in ("DONE", "DROPPED") and state == "WAITS":
        raise No(f"task {no} is {t['state']}")
    if state == "DROPPED":
        waits = col(db, f"SELECT id FROM task JOIN needs ON task = id WHERE after = ? AND {OPEN}", no)
        if waits:
            raise No(f"task {', '.join(map(str, waits))} waits for it. Change or drop that first")
        if held(db, no):
            raise No(f"it still holds {', '.join(held(db, no))}: eng free")
    if t["hold"] and not opts.get("hold"):
        note(db, who, no, f"the hold ended: {t['hold']}")
    opts["hold"] = opts.get("hold", "")
    opts["due"] = None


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


# --- to read
def show(no):
    cfg = team()
    with data() as db:
        t = get(db, no)
        lines = [describe(db, t), f"State: {t['state']}" + (f" ({called(cfg, t['member'])})" if t["member"] else "")]
        for r in db.execute("SELECT * FROM log WHERE task = ? ORDER BY id", (no,)):
            lines.append(f"{time.strftime('%m-%d %H:%M', time.localtime(r['at']))} {called(cfg, r['who'])}: {r['act']}")
        lines += col(db, "SELECT 'File: ' || file FROM report WHERE task = ? AND file <> '' ORDER BY id", no)
        return "\n".join(lines)


def status(source=None):
    """All that the status shows, as data. The dashboard gives a source that only reads."""
    cfg = team()
    with (source or data)() as db:
        of_loop = {n: json.loads(v) for n, v in db.execute("SELECT name, value FROM loop")}
        states = of_loop.get("states")
        reservations = of_loop.get("reservations") or {}
        tasks = []
        for t in db.execute(f"SELECT * FROM task WHERE {OPEN} ORDER BY state, side, priority, id").fetchall():
            why = t["hold"] or t["note"]
            if t["state"] == "READY":
                why = blocked(db, cfg, t) or (f"goes back to {called(cfg, t['member'])}" if t["member"] else "")
                if not why:
                    for w in cfg["members"]:
                        if misfit(db, cfg, t, w) is None and member_free(db, cfg, w, t, states, reservations):
                            why = preferred_free(db, cfg, t, states, reservations, w) or ""
                            if why:
                                break
            tasks.append({**dict(t), "why": why})
        use, until = in_use(db), dict(db.execute("SELECT machine, until FROM machine_use").fetchall())
        dead = loop.dead(db)
        now = time.time()
        idle_ok_map, _ = loop.idle_ok_state(db, cfg, now)
        rest = {w: u for w, m in cfg["members"].items()
                if not m.get("out") and not running(db, w) and (u := rest_until(db, cfg, w, now))}
        seen = of_loop.get("states", {})
        plain = {w: loop.plain(db, cfg, w, seen.get(w), now) for w in cfg["members"]}
        busy = loop.busy_resources(db, cfg, now)
        held_m, _ = loop.machine_holds_state(db, cfg, now)
        lw_status = lead_wake.LeadWake.status(db, now)
        ended = dict(db.execute(f"SELECT state, count(*) FROM task WHERE NOT ({OPEN}) GROUP BY state").fetchall())
    has = {w: [t["id"] for t in tasks if t["state"] == "RUNNING" and t["member"] == w] for w in cfg["members"]}
    return {"project": cfg["meta"]["project"], "dead": dead, "lead_wake": lw_status,
            "loop": {"mode": of_loop.get("mode", "dry"), "beat": of_loop.get("beat")},
            "states": of_loop.get("states", {}), "plain": plain,
            "names": {i: loop.shown(m, of_loop.get("states", {}).get(i), of_loop.get("shuffled"))
                      for i, m in cfg["members"].items()},
            "out": {w: m["out"] for w, m in cfg["members"].items() if m.get("out")},
            "idle_ok": idle_ok_map,
            "rest": rest,
            "members": has, "tasks": tasks, "ended": ended,
            "machines": {m: {"task": use.get(m),
                             "until": until.get(m) if m in use else (held_m[m]["until"] if m in held_m else None),
                             "hold": held_m[m]["why"] if m in held_m else None,
                             "busy": busy[m]["why"] if m in busy else None}
                         for m in cfg.get("machines", {})}}


def spans(db, cfg, now):
    """{member: {"worked": [(from, to)], "waited": [(from, to)]}}, rebuilt from the log and the reports of every task."""
    out = {w: {"worked": [], "waited": []} for w in cfg["members"]}
    for t in db.execute("SELECT * FROM task").fetchall():
        no = t["id"]
        events = [(r["at"], r["id"], "start", r["who"]) for r in
                  db.execute("SELECT * FROM log WHERE task = ? AND act = 'started'", (no,))]
        events += [(r["at"], r["id"], "back", r["who"]) for r in
                   db.execute("SELECT * FROM log WHERE task = ? AND act LIKE 'handed back:%'", (no,))]
        look = is_look(db, t)
        events += [(r["at"], r["id"], r["state"], r["member"]) for r in
                   db.execute("SELECT * FROM report WHERE task = ? AND state <> 'GREEN'", (no,))]
        run = wait = None
        for at, _, kind, who in sorted(events):
            if kind == "start" and not run:
                run = (who, at)
            if kind in ("ANSWER", "start", "DONE", "GO") and wait:
                out.get(wait[0], {"waited": []})["waited"].append((wait[1], at))
                wait = None
            if kind in ("DONE", "GO", "RED", "NOGO", "QUESTION", "WAIT", "back") and run:
                out.get(run[0], {"worked": []})["worked"].append((run[1], at))
                run = None
            if kind == "QUESTION" or (kind == "RED" and not look):
                wait = (who, at)
        end = min(now, t["changed"])
        if run:
            out.get(run[0], {"worked": []})["worked"].append((run[1], now if t["state"] == "RUNNING" else end))
        if wait:
            out.get(wait[0], {"waited": []})["waited"].append((wait[1], now if t["state"] in ("WAITS", "RED") else end))
    return out


def union(parts, lo, hi):
    """The merged parts, cut to lo..hi."""
    merged = []
    for a, b in sorted((max(a, lo), min(b, hi)) for a, b in parts if min(b, hi) > max(a, lo)):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def cut(parts, others):
    """The parts without the others, both merged."""
    out = []
    for a, b in parts:
        for c, d in others:
            if c < b and d > a:
                if c > a:
                    out.append((a, c))
                a = max(a, d)
        if b > a:
            out.append((a, b))
    return out


def stats(hours=24):
    """Per member: the time worked, waited and free, the tasks done, and the notices to the lead per hour. From the
    database only, over the last HOURS hours or since the team began."""
    cfg, now = team(), time.time()
    with data() as db:
        lo = max(now - hours * 3600, col(db, "SELECT coalesce(min(at), ?) FROM log", now)[0])
        span, made = max(now - lo, 1), spans(db, cfg, now)
        rows = []
        for who in cfg["members"]:
            worked = union(made[who]["worked"], lo, now)
            waited = cut(union(made[who]["waited"], lo, now), worked)
            w, q = sum(b - a for a, b in worked), sum(b - a for a, b in waited)
            done = col(db, "SELECT count(DISTINCT task) FROM report WHERE state IN ('DONE','GO') AND member = ? AND at >= ?", who, lo)[0]
            sent = col(db, "SELECT count(*) FROM notice WHERE types IS NULL AND member = ? AND at >= ?", who, lo)[0]
            rows.append((called(cfg, who), w, q, span - w - q, done, sent * 3600 / span))
        total = col(db, "SELECT count(*) FROM notice WHERE types IS NULL AND at >= ?", lo)[0]
    out = [f"{cfg['meta']['project']}: the last {span / 3600:.1f} hours, since {hm(lo)}",
           f"{'member':<14}{'worked':>9}{'waited':>9}{'free':>9}{'done':>6}{'notices/h':>11}"]
    out += [f"{n:<14}{w / 60:>5.0f} min{q / 60:>5.0f} min{f / 60:>5.0f} min{d:>6}{r:>11.1f}" for n, w, q, f, d, r in rows]
    out.append(f"notices to the lead: {total} in {span / 3600:.1f} hours, {total * 3600 / span:.1f} per hour")
    return "\n".join(out)


def screen(s):
    title = {t["id"]: f"{t['id']} {t['title'][:60]}" for t in s["tasks"]}
    out = [f"{s['project']}, loop {s['loop']['mode']}, last round {hm(s['loop']['beat']) or 'never'}"]
    out += s["dead"] + ["MEMBERS"]
    for who, has in s["members"].items():
        seen = s["states"].get(who)
        look = f"{seen['state']:<8}{seen['used'] // 1000:>4}k  " if seen else ""
        work = "; ".join(title[n] for n in has) or "-"
        tags = []
        if who in s["out"]:
            tags.append(f"out: {s['out'][who]}")
        if who in s.get("idle_ok", {}):
            q = s["idle_ok"][who]
            tags.append(f"idle-ok since {hm(q['since'])} until {hm(q['until'])}: {q['why']}")
        if who in s.get("rest", {}):
            tags.append(f"rests until {hm(s['rest'][who])}")
        tag = f" ({'; '.join(tags)})" if tags else ""
        out.append(f"  {s['names'][who]:<18}{look}{work}{tag}")
        out.append(f"      {s['plain'][who]}")
    away = loop.away_line(team(), s.get("idle_ok", {}))
    if away:
        out.append(away)
    out.append("TASKS")
    for t in s["tasks"]:
        if t["state"] != "RUNNING":
            why = f" ({t['why'][:80]})" if t["why"] else ""
            out.append(f"  {t['state']:<6}{t['id']:>5} P{t['priority']} {t['title'][:60]}{why}")
    out += [f"  {s['ended'].get('DONE', 0)} done, {s['ended'].get('DROPPED', 0)} dropped", "MACHINES"]
    for m, u in s["machines"].items():
        until = f" until {hm(u['until'])}" if u["until"] else ""
        if u["task"]:
            tail = f"task {u['task']}{until}" + (f" (busy: {u['busy']})" if u.get("busy") else "")
        elif u.get("hold"):
            tail = f"held{until}: {u['hold']}" + (f" (busy: {u['busy']})" if u.get("busy") else "")
        elif u.get("busy"):
            tail = f"busy: {u['busy']}"
        else:
            tail = "free"
        out.append(f"  {m:<18}{tail}")
    return "\n".join(out)


# --- the command line
def me(given):
    def here():
        """Who sits in the pane that this command comes from."""
        pane = os.environ.get("TMUX_PANE")
        if not pane:
            return None
        cfg = loop.placed(team())
        panes = {m["pane"]: n for n, m in cfg["members"].items() if m.get("pane")}
        panes.update({p: n for n, p in cfg["meta"].get("lead_panes", {}).items()})
        return panes.get(pane)
    who = whose(given, here) if given else here()
    if not who:
        raise No("who are you? Add --from NAME")
    return who


def words(text): return [w for w in text.split(",") if w]


def numbers(text): return [int(w) for w in words(text)]


def whole(text):
    """A number that the database and a clock can hold."""
    if not 0 <= int(text) < 10**7:
        raise ValueError(text)
    return int(text)


def parser():
    p = argparse.ArgumentParser(prog="eng", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, *places):
        c = sub.add_parser(name)
        for place in places:
            c.add_argument(place, **({"type": whole} if place == "task" else {}))
        c.add_argument("--from", dest="who")
        c.add_argument("--dir")
        return c
    add("next").add_argument("--task", type=whole, default=None)
    add("stats").add_argument("--hours", type=float, default=24)
    add("show", "task")
    add("init")
    add("dash")
    add("take", "machine", "task", "until")
    c = add("until", "task")
    c.add_argument("--file", required=True)
    c.add_argument("--match", action="append", required=True)
    c.add_argument("--by", required=True)
    c = add("report", "task", "state", "line")
    c.add_argument("--file", default="")
    c.add_argument("--keep", action="store_true")
    c.add_argument("--escalate", action="store_true")
    add("answer", "task", "line").add_argument("--file", default="")
    c = add("out", "member")
    c.add_argument("why", nargs="?", default="")
    c.add_argument("--keep-context", action="store_true")
    c = add("idle-ok", "member")
    c.add_argument("--until", dest="until", default=None)
    c.add_argument("--off", action="store_true")
    c.add_argument("why", nargs="?", default="")
    c = add("hold-machine", "machine")
    c.add_argument("--until", dest="until", default=None)
    c.add_argument("--off", action="store_true")
    c.add_argument("why", nargs="?", default="")
    add("save").add_argument("--file", default="")
    c = add("later")
    c.add_argument("task", nargs="?", type=whole, default=None)
    c.add_argument("when", nargs="?", default=None)
    c.add_argument("--file", default="")
    add("stop")
    add("end-wait")
    c = add("free", "what")
    c.add_argument("why", nargs="?")
    c.add_argument("--force", action="store_true")
    add("config").add_argument("file", nargs="?")
    add("run").add_argument("--rounds", type=int)
    c = add("team")
    c.add_argument("what", choices=("plan", "apply", "back"))
    c.add_argument("file", nargs="?")
    add("mode").add_argument("mode", choices=("live", "dry", "off"))
    for c in ("status", "wait", "notices"):
        p_c = add(c)
        p_c.add_argument("--json", action="store_true")
        if c == "status":
            p_c.add_argument("--last", type=whole, default=None)
    edit = add("edit", "task")
    for c, new in ((add("add", "title"), True), (edit, False)):
        def opt(name, **k): c.add_argument(name, default=argparse.SUPPRESS, **k)
        opt("--kind", required=new)
        opt("--priority", type=int, choices=(1, 2, 3))
        opt("--minutes", type=whole)
        opt("--continues", type=whole)
        for n in ("--level", "--look-level", "--job", "--done-when", "--hold", "--not-before", "--quiet"):
            opt(n)
        for n in ("--after", "--look-at"):
            opt(n, type=numbers)
        for n in ("--machines", "--only", "--never", "--look-by"):
            opt(n, type=words)
        for n in ("--needs-look", "--side", "--escalate"):
            opt(n, action=argparse.BooleanOptionalAction)
    edit.add_argument("--title", default=argparse.SUPPRESS)
    edit.add_argument("--state", choices=("READY", "WAITS", "DROPPED"), default=argparse.SUPPRESS)
    p.subcommands = sub.choices
    return p


def do(cmd, who, a):
    """Does one command. What it returns is printed."""
    if cmd == "init":
        return init()
    if cmd == "show":
        return show(a["task"])
    if cmd == "stats":
        return stats(a["hours"])
    if cmd == "run":
        with dash.beside():
            return loop.run(a["rounds"])
    if cmd == "dash":
        return dash.watch()
    if cmd == "status":
        if a["last"] is not None:
            return loop.last_rounds(a["last"])
        return as_json(status()) if a["json"] else screen(status())
    if cmd == "config":
        if not a["file"]:
            return as_json(team())
        if not who and os.path.exists(os.path.join(folder(), "team.json")):
            who = me(None)
        with open(0 if a["file"] == "-" else a["file"], encoding="utf-8") as f:
            return config(who, f.read())
    who = me(who)
    if cmd == "next":
        return next_task(who, a["task"])
    if cmd == "report":
        return report(who, a["task"], a["state"], a["line"], a["file"], a["keep"], a["escalate"])
    if cmd == "answer":
        return answer(who, a["task"], a["line"], a["file"])
    if cmd == "team":
        if a["what"] == "back":
            return shuffle.back(who)
        if not a["file"]:
            raise No(f"eng team {a['what']} needs a FILE, - is stdin")
        with open(0 if a["file"] == "-" else a["file"], encoding="utf-8") as f:
            return getattr(shuffle, a["what"])(who, f.read())
    if cmd == "take":
        return take(who, a["machine"], a["task"], a["until"])
    if cmd == "until":
        return until(who, a["task"], a["file"], a["match"], a["by"])
    if cmd == "free":
        if a["why"] is not None:
            if a["force"]:
                raise No("--force is only for freeing a machine")
            try:
                no = whole(a["what"])
            except ValueError:
                raise No(f"not a task number: {a['what']}") from None
            return free_task(who, no, a["why"])
        if a["what"].isdigit() and a["what"] not in team().get("machines", {}):
            raise No('eng free TASK "WHY" needs a reason')
        return free(who, a["what"], a["force"])
    if cmd == "out":
        return out(who, a["member"], a["why"].strip(), keep_context=a["keep_context"])
    if cmd == "idle-ok":
        return idle_ok(who, a["member"], a["until"], a["why"], a["off"])
    if cmd == "hold-machine":
        return hold_machine(who, a["machine"], a["until"], a["why"], a["off"])
    if cmd == "save":
        return loop.save(who, a["file"])
    if cmd == "later":
        return later(who, a["task"], a["when"], a["file"])
    if cmd == "stop":
        return stop_msg(who)
    if cmd == "end-wait":
        return end_wait_msg(who)
    if cmd == "mode":
        return loop.mode(who, a["mode"])
    if cmd == "wait":
        new = loop.wait(who)
        text, shown = (as_json(new), new) if a["json"] else loop.short(new)
        print(text, flush=True)
        return loop.told(shown)
    if cmd == "notices":
        new = lead_wake.LeadWake.read_notices(who)
        if not new:
            return "[]" if a["json"] else "nothing waiting"
        text, shown = (as_json(new), new) if a["json"] else loop.short(new)
        print(text, flush=True)
        return lead_wake.LeadWake.mark_read(shown)
    return change(who, a.pop("task", None), a)          # add and edit


def as_json(x): return json.dumps(x, indent=1, ensure_ascii=False)


def main(argv):
    p = parser()
    if argv and argv[0] in ("idle-ok", "hold-machine", "out", "later") and "-h" not in argv and "--help" not in argv:
        a = {"cmd": argv[0], **vars(p.subcommands[argv[0]].parse_intermixed_args(argv[1:]))}
    else:
        a = vars(p.parse_args(argv))
    cmd, who, where = a.pop("cmd"), a.pop("who"), a.pop("dir")
    if where:
        os.environ["ENG_DIR"] = where
    try:
        text = do(cmd, who, a)
    except sqlite3.Error as e:
        sys.exit(f"NOT DONE: the database: {e}")
    except (No, OSError, UnicodeDecodeError) as e:
        sys.exit(f"NOT DONE: {e}")
    if text:
        print(text)


if __name__ == "__main__":
    import eng          # the loop imports this module too: there must be only one of it
    eng.main(sys.argv[1:])
