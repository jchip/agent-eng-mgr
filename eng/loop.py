"""The loop of eng: looks at every member once a minute, and says what it would do and what the lead must know.
Dry: it types into no window. It only writes to the database and to loop.log in the team's folder."""
import fcntl, glob, json, os, subprocess, time
from datetime import datetime

import eng

EVERY = 60                      # seconds between two rounds
REMIND, TELL = 120, 300         # a member is idle for so long: remind it, tell the lead
STUCK = 1500                    # busy, but nothing written for so long
LATER = 1800                    # what can wait is told after so long
DEAD = 180                      # no good round for so long: the loop doesn't run
CACHE_ENDS, WORTH = 600, 100_000        # an idle member's cache ends within so long, and its context is worth it
QUOTA = 5                       # percent
NEXT, CLEAR = '"Run: eng next"', "/clear after a handoff"        # all that it would ever type


# --- the state of a member: {state, since, used, left, wrote, quota}. since is None when the source doesn't know it
def look(m):
    if m.get("state"):
        return asked(m["state"])
    return claude(m["pane"]) if m.get("pane") else None


def asked(command):
    """A member whose tool has a status command. It prints: STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT, ? is unknown."""
    try:
        words = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout.split()
        number = lambda n: None if words[n] == "?" else float(words[n])
        return dict(state=words[0], since=None, used=int(number(1) or 0), quota=number(2))
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return dict(state="unreadable", since=None, used=0)


def claude(pane):
    """A Claude Code session, found by its tmux pane."""
    found = []
    for file in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(file, encoding="utf-8") as f:
                s = json.load(f)
            if (s["tmux"] or "").endswith("." + pane):
                os.kill(s["pid"], 0)            # only asks if it lives
                found.append(s)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if not found:
        return dict(state="gone", since=None, used=0)
    s = max(found, key=lambda s: s.get("statusUpdatedAt", 0))
    since = s["statusUpdatedAt"] / 1000 if s.get("statusUpdatedAt") else None
    out = dict(state=s.get("status", "unknown"), since=since, used=0)
    for file in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{s['sessionId']}.jsonl")):
        out.update(last_step(file), wrote=os.path.getmtime(file))
    return out


def last_step(file):
    """The context and the end of the cache after the last answer of the model."""
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - (4 << 20)))
        lines = f.read().split(b"\n")
    for line in reversed(lines):
        if b'"usage"' not in line:
            continue
        try:
            r = json.loads(line)
            u = r["message"]["usage"]
            if r["type"] != "assistant" or r.get("isSidechain") or r["message"].get("model") == "<synthetic>":
                continue
            at = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        short = (u.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")
        used = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        return dict(used=used, cache_ends=at + (300 if short else 3600))
    return {}


# --- the rules
def mins(seconds): return f"{seconds / 60:.0f} min"


def judge(db, cfg, states, now):
    """All that is to be done now, as notices. The mark is ACT, NOW or LATER. A key counts only once."""
    out = of_reports(db, cfg)

    def tell(mark, key, member, task, text):
        out.append(notice(mark, key, member, task, text, "" if mark == "ACT" else "lead"))
    of_time(db, now, tell)
    for who, s in states.items():
        if not cfg["members"][who].get("out"):
            of_member(db, cfg, who, s, now, tell)
    return out


def notice(mark, key, member, task, text, helper):
    return dict(mark=mark, key=key, member=member, task=task, text=text, helper=helper)


def of_reports(db, cfg):
    out = []
    new = """SELECT report.*, kind FROM report JOIN task ON task.id = task
             WHERE report.state <> 'ANSWER' AND 'report ' || report.id NOT IN (SELECT key FROM notice)
             ORDER BY report.id"""
    for r in db.execute(new).fetchall():
        helper = "lead" if r["state"] == "QUESTION" else cfg["kinds"].get(r["kind"], {}).get("helper", "lead")
        text = f"{r['state']}: {r['line']}" + (f" ({r['file']})" if r["file"] else "")
        mark = "NOW" if r["state"] in ("RED", "QUESTION") else "LATER"
        out.append(notice(mark, f"report {r['id']}", r["member"], r["task"], text, helper))
    return out


def of_time(db, now, tell):
    for t in db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND due < ?", (now,)).fetchall():
        tell("LATER", f"over {t['id']} {t['due']}", t["member"], t["id"], f"its time ended at {eng.hm(t['due'])}")
    for u in db.execute("SELECT * FROM machine_use WHERE team = ?", (eng.folder(),)).fetchall():
        t, until = eng.get(db, u["task"]), u["until"]
        if until and until >= now or not until and t["state"] == "RUNNING":
            continue
        text = f"{t['state']} and still holds {u['machine']}, "
        text += f"its time ended at {eng.hm(until)}" if until else "with no end time"
        waits = eng.col(db, "SELECT id FROM task JOIN task_machine ON task = id WHERE state = 'READY' AND machine = ?",
                        u["machine"])
        if waits:
            text += f". Task {', '.join(map(str, waits))} waits for it"
        mark = "NOW" if waits else "LATER"
        tell(mark, f"machine {u['machine']} {t['id']} {t['state']} {until} {mark}", t["member"], t["id"], text)


def of_member(db, cfg, who, s, now, tell):
    idle, state, used = now - s["since"], s["state"], s["used"]
    episode = f"{who} {int(s['since'])}"
    if state not in ("idle", "shell", "busy"):          # shell: idle, but a command of its own runs in the background
        if idle >= REMIND:
            tell("NOW", f"{state} {episode}", who, None,
                 f"{state} for {mins(idle)}. Look at its window, a question may be open")
        return
    if state == "busy" and now - s.get("wrote", now) >= STUCK:
        tell("NOW", f"stuck {who} {int(s['wrote'])}", who, None,
             f"busy, but nothing written for {mins(now - s['wrote'])}")
    if s.get("quota") is not None and s["quota"] < QUOTA:
        tell("LATER", f"quota {who} {int(now // 18000)}", who, None, f"{s['quota']:.0f} % of its quota is left")
    if state != "idle":
        return
    limit, ends = cfg["members"][who].get("context"), s.get("cache_ends", 0) - now
    if used >= WORTH and 0 < ends <= CACHE_ENDS:
        why = f"its cache ends in {mins(ends)} with {used // 1000}k context"
        tell("ACT", f"clear {episode}", who, None, f"{CLEAR}: {why}")
    elif limit and used >= limit and idle >= REMIND:
        tell("ACT", f"clear {episode}", who, None,
             f"{CLEAR}: idle with {used // 1000}k context, its limit is {limit // 1000}k")
    mine = eng.running(db, who)
    if mine:
        idle = min(idle, now - mine["changed"])         # it may have got the task just now
        if idle >= REMIND:
            tell("ACT", f"remind {episode} {mine['id']}", who, mine["id"], f"{NEXT}: idle for {mins(idle)} with a task")
        if idle >= TELL:
            tell("NOW", f"idle {episode} {mine['id']}", who, mine["id"],
                 f"idle for {mins(idle)} with a task, and no report")
    elif idle >= REMIND:
        t, why = eng.pick(db, cfg, who)
        if t:
            tell("ACT", f"next {episode} {t['id']}", who, t["id"], f"{NEXT}: idle for {mins(idle)}, this task fits")
        else:
            can = ", ".join(cfg["members"][who]["levels"])
            tell("NOW", f"no work {episode}", who, None,
                 f"idle for {mins(idle)}, no task fits. It can do {can}. {len(why)} are READY")


def line_of(n):
    task, helper = f"task {n['task']}:" if n["task"] else "", f"[{n['helper']}]" if n["helper"] else ""
    mark = n["mark"].replace("ACT", "WOULD type to")
    return " ".join(x for x in (mark, n["member"], task, n["text"], helper) if x)


def log(at, text):
    with open(os.path.join(eng.folder(), "loop.log"), "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(at))} {text}\n")


# --- one round
def value(db, name, new=None):
    """Reads or writes one value of the loop."""
    if new is not None:
        db.execute("INSERT OR REPLACE INTO loop VALUES (?,?)", (name, json.dumps(new)))
    got = eng.col(db, "SELECT value FROM loop WHERE name = ?", name)
    return json.loads(got[0]) if got else None


def keep(db, notices, now):
    """Keeps and logs those that are new."""
    add = """INSERT OR IGNORE INTO notice (at, mark, key, member, task, text, helper)
             VALUES (:at, :mark, :key, :member, :task, :text, :helper)"""
    for n in notices:
        if db.execute(add, {"at": now, **n}).rowcount:
            log(now, line_of(n))


def one_round():
    cfg = eng.team()
    with eng.data() as db:
        if value(db, "mode") == "off":
            return value(db, "beat", time.time())
    states = {who: s for who, m in cfg["members"].items() if (s := look(m))}       # slow, so outside of the lock
    now = time.time()
    with eng.data() as db:
        before = value(db, "states") or {}
        for who, s in states.items():
            if s["since"] is None:
                old = before.get(who, {})
                s["since"] = old["since"] if old.get("state") == s["state"] else now
        value(db, "states", states)
        keep(db, judge(db, cfg, states, now), now)
        value(db, "beat", now)


def run(rounds=None, every=EVERY):
    """Until it is stopped, or for so many rounds. A round that fails is written down, and the next one comes."""
    eng.team()
    with open(os.path.join(eng.folder(), "loop.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise eng.No("the loop of this team runs already") from None
        n = 0
        while rounds is None or n < rounds:
            time.sleep(every if n else 0)
            n += 1
            try:
                one_round()
            except Exception as e:
                text = f"{type(e).__name__}: {e}"
                print(time.strftime("%H:%M:%S"), "the round failed:", text, flush=True)
                try:
                    log(time.time(), f"FAILED {text}")
                except (OSError, eng.No):           # the folder is away, or the disk is full
                    pass


def mode(who, new):
    eng.lead_only(eng.team(), who, "switch the loop")
    with eng.data() as db:
        value(db, "mode", new)
        eng.note(db, who, None, f"loop: {new}")
    return f"the loop is {new}"


# --- the lead waits
def wait(who, hours=10, every=5):
    """What the lead must know: [notices]. They come again until they are told(). What came before comes at once,
    then all but LATER, which is collected for half an hour. Reports come also when no loop runs.
    A dry loop types nothing, so the lead gets that too."""
    cfg = eng.team()
    eng.lead_only(cfg, who, "wait")                     # what is told once isn't told again
    began = now = time.time()
    first = True
    problem = dict(mark="NOW", member=None, task=None, helper="lead",
                   text="the loop doesn't run, or its rounds fail: eng run, and see loop.log")
    while True:
        with eng.data() as db:
            keep(db, of_reports(db, cfg), now)
            new = [dict(r) for r in db.execute("SELECT * FROM notice WHERE told IS NULL ORDER BY mark = 'LATER', id")]
            if new and (first or new[0]["mark"] != "LATER" or min(n["at"] for n in new) <= now - LATER):
                return new
            beat = value(db, "beat") or 0
        if now - max(beat, began - DEAD + 10 * every) > DEAD:       # a loop that starts now gets a moment
            return [problem]
        if now >= began + hours * 3600:
            return [dict(mark="LATER", member=None, task=None, text=f"nothing in {hours} hours", helper="")]
        time.sleep(every)
        now, first = time.time(), False


def told(notices):
    """The lead has seen these. Only after they were printed: better twice than never."""
    with eng.data() as db:
        for n in notices:
            db.execute("UPDATE notice SET told = ? WHERE id = ?", (time.time(), n.get("id")))


def short(notices):
    """(at most ten lines, the notices in them)"""
    shown = notices if len(notices) < 10 else notices[:8]
    lines = [line_of(n) for n in shown]
    if shown != notices:
        lines.append(f"and {len(notices) - 8} more: eng wait again")
    return "\n".join(lines + [f"All: {os.path.join(eng.folder(), 'loop.log')}"]), shown


def dead(db):
    """A line for all when the loop had rounds and has none now."""
    beat = value(db, "beat")
    if not beat or value(db, "mode") == "off" or time.time() - beat <= DEAD:
        return []
    return [f"WARNING: no round of the loop for {mins(time.time() - beat)}. The lead starts it: eng run"]
