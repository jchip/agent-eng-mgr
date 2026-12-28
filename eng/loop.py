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
    """A member whose tool has a status command of its own. It prints: STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT, ? is unknown."""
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
            if s.get("tmux", "").endswith("." + pane):
                os.kill(s["pid"], 0)            # only asks if it lives
                found.append(s)
        except (OSError, ValueError, KeyError):
            continue
    if not found:
        return dict(state="gone", since=None, used=0)
    s = max(found, key=lambda s: s.get("statusUpdatedAt", 0))
    out = dict(state=s.get("status", "unknown"), since=s["statusUpdatedAt"] / 1000 if s.get("statusUpdatedAt") else None, used=0)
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
def judge(db, cfg, states, now):
    """All that is to be done now: (key, mark, member, task, text, helper). The mark is ACT, NOW or LATER. A key counts once."""
    helper = lambda t: "lead" if t["lead_decides"] else cfg["kinds"].get(t["kind"], {}).get("helper", "lead")
    mins = lambda s: f"{s / 60:.0f} min"
    for r in db.execute("SELECT * FROM report WHERE 'report ' || id NOT IN (SELECT key FROM notice) ORDER BY id").fetchall():
        t = eng.get(db, r["task"])
        yield (f"report {r['id']}", "NOW" if r["state"] in ("RED", "QUESTION") else "LATER", r["member"], t["id"], f"{r['state']}: {r['line']}" + (f" ({r['file']})" if r["file"] else ""),
               "lead" if r["state"] == "QUESTION" else helper(t))
    for t in db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND due < ?", (now,)).fetchall():
        yield f"over {t['id']} {t['due']}", "LATER", t["member"], t["id"], f"its time ended at {eng.hm(t['due'])}", "lead"
    for u in db.execute("SELECT * FROM machine_use WHERE team = ?", (eng.folder(),)).fetchall():
        t = eng.get(db, u["task"])
        if u["until"] < now if u["until"] else t["state"] != "RUNNING":
            waits = eng.col(db, "SELECT id FROM task JOIN task_machine ON task = id WHERE state = 'READY' AND machine = ?", u["machine"])
            mark = "NOW" if waits else "LATER"
            yield (f"machine {u['machine']} {t['id']} {t['state']} {u['until']} {mark}", mark, t["member"], t["id"], f"{t['state']} and still holds {u['machine']}, " +
                   (f"its time ended at {eng.hm(u['until'])}" if u["until"] else "with no end time") + (f". Task {', '.join(map(str, waits))} waits for it" if waits else ""), "lead")
    for who, s in states.items():
        idle, state = now - s["since"], s["state"]
        episode = f"{who} {int(s['since'])}"
        if state not in ("idle", "shell", "busy"):              # shell: idle, but a command of its own runs in the background
            if idle >= REMIND:
                yield f"{state} {episode}", "NOW", who, None, f"{state} for {mins(idle)}. Look at its window, a question may be open", "lead"
            continue
        if state == "busy" and now - s.get("wrote", now) >= STUCK:
            yield f"stuck {who} {int(s['wrote'])}", "NOW", who, None, f"busy, but nothing written for {mins(now - s['wrote'])}", "lead"
        if s.get("quota") is not None and s["quota"] < QUOTA:
            yield f"quota {who} {int(now // 18000)}", "LATER", who, None, f"{s['quota']:.0f} % of its quota is left", "lead"
        if state != "idle":
            continue
        limit = cfg["members"][who].get("context")
        ends = s.get("cache_ends", 0) - now
        if s["used"] >= WORTH and 0 < ends <= CACHE_ENDS:
            yield f"clear {episode}", "ACT", who, None, f"{CLEAR}: its cache ends in {mins(ends)} with {s['used'] // 1000}k context", ""
        elif limit and s["used"] >= limit and idle >= REMIND:
            yield f"clear {episode}", "ACT", who, None, f"{CLEAR}: idle with {s['used'] // 1000}k context, its limit is {limit // 1000}k", ""
        mine = db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND member = ? AND NOT side", (who,)).fetchone()
        if mine:
            idle = min(idle, now - mine["changed"])             # it may have got the task just now
            if idle >= REMIND:
                yield f"remind {episode} {mine['id']}", "ACT", who, mine["id"], f"{NEXT}: idle for {mins(idle)} with a task", ""
            if idle >= TELL:
                yield f"idle {episode} {mine['id']}", "NOW", who, mine["id"], f"idle for {mins(idle)} with a task, and no report", "lead"
        elif idle >= REMIND:
            t, why = eng.pick(db, cfg, who)
            if t:
                yield f"next {episode} {t['id']}", "ACT", who, t["id"], f"{NEXT}: idle for {mins(idle)}, this task fits", ""
            else:
                yield f"no work {episode}", "NOW", who, None, f"idle for {mins(idle)}, no task fits. It can do {', '.join(cfg['members'][who]['levels'])}. {len(why)} are READY", "lead"


def line_of(n):
    return " ".join(str(x) for x in (n["mark"], n["member"] or "", f"task {n['task']}:" if n["task"] else "", n["text"], f"[{n['helper']}]" if n["helper"] else "") if x)


# --- one round
def value(db, name, new=None):
    """Reads or writes one value of the loop."""
    if new is not None:
        db.execute("INSERT OR REPLACE INTO loop VALUES (?,?)", (name, json.dumps(new)))
    got = eng.col(db, "SELECT value FROM loop WHERE name = ?", name)
    return json.loads(got[0]) if got else None


def one_round():
    cfg = eng.team()
    with eng.data() as db:
        if value(db, "mode") == "off":
            return value(db, "beat", time.time())
    states = {who: s for who, m in cfg["members"].items() if (s := look(m))}       # slow, so outside of the lock
    now, new = time.time(), []
    with eng.data() as db:
        before = value(db, "states") or {}
        for who, s in states.items():
            if s["since"] is None:
                old = before.get(who, {})
                s["since"] = old["since"] if old.get("state") == s["state"] else now
        value(db, "states", states)
        for key, mark, member, task, text, helper in list(judge(db, cfg, states, now)):
            if db.execute("INSERT OR IGNORE INTO notice (key, at, mark, member, task, text, helper) VALUES (?,?,?,?,?,?,?)", (key, now, mark, member, task, text, helper)).rowcount:
                new.append(dict(mark=mark, member=member, task=task, text=text, helper=helper))
        value(db, "beat", now)
    with open(os.path.join(eng.folder(), "loop.log"), "a", encoding="utf-8") as f:
        for n in new:
            f.write(time.strftime("%m-%d %H:%M:%S ", time.localtime(now)) + line_of(n).replace("ACT", "WOULD type to", 1) + "\n")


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
                with open(os.path.join(eng.folder(), "loop.log"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%m-%d %H:%M:%S ") + f"FAILED {text}\n")


def mode(who, new):
    if who not in eng.team()["meta"]["lead"]:
        raise eng.No("only the lead switches the loop")
    with eng.data() as db:
        value(db, "mode", new)
        eng.note(db, who, None, f"loop: {new}")
    return f"the loop is {new}"


# --- the lead waits
def wait(who, hours=10, every=5):
    """What the lead must know, as soon as there is something. [notices], each is told once."""
    if who not in eng.team()["meta"]["lead"]:
        raise eng.No("only the lead can wait: what is told once isn't told again")
    end = time.time() + hours * 3600
    began = time.time()
    while True:
        now = time.time()
        with eng.data() as db:
            new = [dict(r) for r in db.execute("SELECT * FROM notice WHERE told IS NULL AND mark <> 'ACT' ORDER BY mark = 'LATER', id")]
            if new and (new[0]["mark"] == "NOW" or min(n["at"] for n in new) <= now - LATER):
                db.execute("UPDATE notice SET told = ? WHERE told IS NULL AND mark <> 'ACT'", (now,))
                return new
            if now - max(value(db, "beat") or 0, began - DEAD + 10 * every) > DEAD:       # a loop that starts now gets a moment
                return [dict(mark="NOW", member=None, task=None, text="the loop doesn't run, or its rounds fail: eng run, and see loop.log", helper="lead")]
        if now >= end:
            return [dict(mark="LATER", member=None, task=None, text=f"nothing in {hours} hours", helper="")]
        time.sleep(every)


def short(notices):
    """At most ten lines."""
    lines = [line_of(n)[:300] for n in notices]
    if len(lines) > 9:
        lines = lines[:8] + [f"and {len(lines) - 8} more"]
    return "\n".join(lines + [f"All: {os.path.join(eng.folder(), 'loop.log')}"])
