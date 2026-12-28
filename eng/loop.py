"""The loop of eng: looks at every member once a minute, reminds it, has it cleared, tells the lead what it must know.
Dry, as it starts: it types into no window and only says what it would type. Live: it types only what line() makes."""
import fcntl, glob, json, os, re, signal, subprocess, threading, time, uuid
from datetime import datetime

import eng, window

EVERY = 60                      # seconds between two rounds
REMIND, TELL = 120, 300         # a member is idle for so long: remind it, tell the lead
SETTLE = 300                    # after eng save, the turn must end within so long to clear
STUCK = 1500                    # busy, but nothing written for so long
LATER = 1800                    # what can wait is told after so long
DEAD = 180                      # no good round for so long: the loop doesn't run
CACHE_ENDS, WORTH = 600, 100_000        # an idle member's cache ends within so long, and its context is worth it
QUOTA = 5                       # percent
SEND_TIMEOUT = 30               # seconds to wait for a member's send command
ME = uuid.uuid4().hex           # this program, among several eng wait
NEXT, SAVE, CLEAR, RENAME = "next", "save", "clear", "rename"
ALLOWED = (NEXT, SAVE, CLEAR, RENAME)
PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


def line(what, who):
    """All that is ever typed. A member may know nothing any more, so the command is whole."""
    if what not in ALLOWED:
        raise ValueError(f"eng never types: {what}")
    if what == CLEAR:
        return "/clear"
    if what == RENAME:
        name = eng.team()["members"][who]["name"]
        if not PLAIN.fullmatch(name):
            raise ValueError(f"bad name: {name}")
        return "/rename " + name
    if not PLAIN.fullmatch(who):
        raise ValueError(f"bad member: {who}")
    return "Run: " + eng.command(what, who)


# --- the state of a member: {state, since, used, left, wrote, quota}. since is None when the source doesn't know it
def look(m, seat):
    try:
        if m.get("state"):
            return asked(m["state"])
        return claude(m["pane"], seat) if m.get("pane") else None
    except Exception:                                   # files of another program, in any shape: it hides nobody else
        return dict(state="unreadable", since=None, used=0)


def asked(command):
    """A member whose tool has a status command. It prints: STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT, ? is unknown."""
    try:
        words = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout.split()
        number = lambda n: None if words[n] == "?" else float(words[n])
        return dict(state=words[0], since=None, used=int(number(1) or 0), quota=number(2))
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return dict(state="unreadable", since=None, used=0)


def claude(pane, seat):
    """The Claude Code session whose program runs in this pane. One that it started itself is further from the pane."""
    found = []
    for file in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(file, encoding="utf-8") as f:
                s = json.load(f)
            at, steps = seat(s["pid"])
            if at == pane:
                found.append((-steps, s.get("statusUpdatedAt") or 0, s["sessionId"], s))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if not found:
        return dict(state="gone", since=None, used=0)
    s = max(found, key=lambda f: f[:3])[3]
    since = s["statusUpdatedAt"] / 1000 if s.get("statusUpdatedAt") else None
    state = s.get("status") if isinstance(s.get("status"), str) and s.get("status") else "unknown"
    name = s.get("name") if isinstance(s.get("name"), str) else None
    out = dict(state=state, since=since, used=0, session=s["sessionId"], name=name)
    for file in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{s['sessionId']}.jsonl")):
        out.update(last_step(file), wrote=os.path.getmtime(file))
    return out


def last_step(file):
    """The context and the end of the cache after the last answer of the model, and when somebody last asked it.
    Only the end of the file is read. If nobody asked in it, its first time counts: it was before that."""
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - (4 << 20)))
        lines = f.read().split(b"\n")
    out, asked_found = {}, False
    for text in reversed(lines):
        try:
            r = json.loads(text)
            at = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
            if r.get("isSidechain") or r.get("isMeta"):
                continue
            if (r.get("type") == "attachment" and isinstance(r.get("attachment"), dict)
                    and r["attachment"].get("type") == "queued_command"):
                if not asked_found:
                    out["asked"], asked_found = at, True
                if "used" in out:
                    return out
                continue
            said = r["message"]
            if r["type"] == "user" and not any(
                    p["type"] == "tool_result" for p in said["content"] if isinstance(p, dict)):
                if not asked_found:
                    out["asked"], asked_found = at, True
                if "used" in out:
                    return out
                continue
            if not asked_found:
                out["asked"] = at
            if r["type"] != "assistant" or "used" in out or said.get("model") == "<synthetic>":
                continue
            u = said["usage"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        short = (u.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")
        kinds = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        out["used"] = sum(u.get(k) or 0 for k in kinds)
        out["cache_ends"] = at + (300 if short else 3600)
        if asked_found:
            return out
    return out


# --- the rules
def mins(seconds): return f"{seconds / 60:.0f} min"


def judge(db, cfg, states, now):
    """All that is to be done now, as notices. The mark is ACT, NOW or LATER. A key counts only once."""
    out = of_reports(db, cfg)

    def tell(mark, key, member, task, text, types=None):
        out.append(notice(mark, key, member, task, text, "" if types else "lead", types))
    of_time(db, now, tell)
    for who, s in states.items():
        if not cfg["members"][who].get("out"):
            of_member(db, cfg, who, s, now, tell)
    return out


def notice(mark, key, member, task, text, helper, types=None):
    return dict(mark=mark, key=key, member=member, task=task, text=text, helper=helper, types=types)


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


def never_type(db, who, state):
    """Why nothing may be typed to this member now, or None."""
    if state == "shell":
        return "a command of its own still runs"
    waits = db.execute("SELECT * FROM task WHERE member = ? AND state IN ('WAITS','RED') ORDER BY hold = '', id",
                       (who,)).fetchone()
    if waits:
        return f"task {waits['id']} is stopped" if waits["hold"] else f"task {waits['id']} waits for the lead's answer"
    mine = eng.running(db, who)
    if mine:
        started = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", mine["id"])[0]
        if eng.col(db, "SELECT 1 FROM report WHERE task = ? AND member = ? AND state = 'DONE' AND at >= ?",
                   mine["id"], who, started):
            return f"task {mine['id']} already has a DONE report"
    return None


def may_clear(saved, s, now):
    """True only when this session saved a handoff, nobody asked it anything since, and it went idle soon after."""
    return bool(saved and (not saved.get("session") or saved["session"] == s.get("session"))
                and saved["at"] > s.get("asked", now) and s["since"] <= saved["at"] + SETTLE)


def of_member(db, cfg, who, s, now, tell):
    idle, state, used = now - s["since"], s["state"], s["used"]
    episode = f"{who} {int(s['since'])} {s.get('session', '')}"         # a clear changes only the session
    if state not in ("idle", "shell", "busy"):          # shell: idle, but a command of its own runs in the background
        if idle >= REMIND:
            tell("NOW", f"{state} {episode}", who, None,
                 f"{state} for {mins(idle)}. Look at its window, a question may be open")
        return
    quiet = now - max(s.get("wrote", now), value(db, "awake") or 0)
    if state == "busy" and quiet >= STUCK:
        tell("NOW", f"stuck {who} {int(s['wrote'])}", who, None, f"busy, but nothing written for {mins(quiet)}")
    if s.get("quota") is not None and s["quota"] < QUOTA:
        tell("LATER", f"quota {who} {int(now // 18000)}", who, None, f"{s['quota']:.0f} % of its quota is left")
    if state == "busy":
        return
    m = cfg["members"][who]
    never = never_type(db, who, state)

    def types(what, key, task, text):
        """Types it, or says why not: to a member in one of these states nothing is ever typed."""
        if not never:
            if m.get("state") and (what != NEXT or not m.get("send")):
                tell("NOW", f"not typed {key}", who, task,
                     f"eng types only to Claude Code. It should get \"{line(what, who)}\": {text}")
            else:
                tell("ACT", key, who, task, text, what)
        elif what in (NEXT, RENAME):
            tell("LATER", f"{key} never", who, task, f"{text}. eng types nothing: {never}")
        else:
            tell("NOW", f"{key} never", who, task, f"{text}. eng types no {what}: {never}")
    if not m.get("state"):
        limit, ends = m.get("context"), s.get("cache_ends", 0) - now
        saved = (value(db, "saved") or {}).get(who)
        if may_clear(saved, s, now):
            types(CLEAR, f"clear {episode}", None, f"its handoff is saved: {saved['file']}")
        elif used >= WORTH and 0 < ends <= CACHE_ENDS:
            types(SAVE, f"save {episode}", None, f"its cache ends in {mins(ends)} with {used // 1000}k context")
        elif limit and used >= limit and idle >= REMIND:
            types(SAVE, f"save {episode}", None, f"idle with {used // 1000}k context, its limit is {limit // 1000}k")
        shuffled, name = value(db, "shuffled"), m["name"]
        if shuffled and "session" in s and s.get("name") != name:
            types(RENAME, f"rename {int(shuffled * 1000)} {who} {s['session']}", None,
                  f"its session is called {s.get('name') or 'nothing'}")
    mine = eng.running(db, who)
    if state == "shell":
        if mine and min(idle, now - mine["changed"]) >= STUCK:
            tell("LATER", f"shell {episode} {mine['id']}", who, mine["id"],
                 f"a command of its own runs for {mins(idle)}, and it does nothing else")
        if not mine and idle >= TELL:                   # a shell that was left over hides a free member
            t = eng.pick(db, cfg, who)[0]
            if t:
                tell("NOW", f"shell free {episode}", who, t["id"],
                     f"no task for {mins(idle)}, a command of its own still runs, and this task fits. "
                     "eng types nothing: look at its window")
        return
    if mine:
        idle = min(idle, now - mine["changed"])         # it may have got the task just now
        if idle >= REMIND and not m.get("send"):
            types(NEXT, f"remind {episode} {mine['id']}", mine["id"], f"idle for {mins(idle)} with a task")
        if idle >= TELL and not never:
            tell("NOW", f"idle {episode} {mine['id']}", who, mine["id"],
                 f"idle for {mins(idle)} with a task, and no report")
    elif idle >= REMIND:
        t, why = eng.pick(db, cfg, who)
        if t:
            types(NEXT, f"next {episode} {t['id']}", t["id"], f"idle for {mins(idle)}, this task fits")
        else:
            can = ", ".join(m["levels"])
            tell("NOW", f"no work {episode}", who, None,
                 f"idle for {mins(idle)}, no task fits. It can do {can}. {len(why)} are READY")


def shown(m, s, shuffled):
    """A member's name in status. After eng team apply it is still both, until its session has the new one."""
    old = s and s.get("name")
    return f"{old}, will be {m['name']}" if shuffled and old and old != m["name"] else m["name"]


def line_of(n):
    cfg = eng.team()
    who = n["member"] and eng.called(cfg, n["member"])
    task, helper = f"task {n['task']}:" if n["task"] else "", f"[{n['helper']}]" if n["helper"] else ""
    if n["types"]:
        text = f"\"{line(n['types'], n['member'])}\": {n['text']}"
        sends = bool(n["member"] and cfg["members"].get(n["member"], {}).get("send") and n["types"] == NEXT)
        verb = ("SENT to" if n.get("typed") else "WOULD send to") if sends else ("TYPED to" if n.get("typed") else "WOULD type to")
        return " ".join(x for x in (verb, who, task, text) if x)
    return " ".join(x for x in (n["mark"], who, task, n["text"], helper) if x)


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
    """Keeps and logs those that are new. What a live loop types is logged when it is typed."""
    add = """INSERT OR IGNORE INTO notice (at, mark, key, member, task, text, helper, types)
             VALUES (:at, :mark, :key, :member, :task, :text, :helper, :types)"""
    live = value(db, "mode") == "live"
    for n in notices:
        if db.execute(add, {"at": now, **n}).rowcount and not (live and n["types"]):
            log(now, line_of(n))


def remember_tmux(db, cfg):
    """Keeps the tmux server's pid and start time, so a restart stops typing until the panes are confirmed."""
    srv = window.server(cfg) if any(m.get("pane") and not m.get("state") for m in cfg["members"].values()) else None
    if srv:
        value(db, "tmux", srv)
    else:
        db.execute("DELETE FROM loop WHERE name = 'tmux'")


def one_round():
    cfg = eng.team()
    with eng.data() as db:
        if value(db, "mode") == "off":
            return value(db, "beat", time.time())
    seat = window.seats(cfg)
    srv = window.server(cfg) if any(m.get("pane") and not m.get("state") for m in cfg["members"].values()) else None
    states = {who: s for who, m in cfg["members"].items() if (s := look(m, seat))}      # slow, so outside of the lock
    now = time.time()
    with eng.data() as db:
        if not 0 <= now - (value(db, "beat") or now) <= DEAD:       # the computer slept, or the clock was set
            value(db, "awake", now)
        before = value(db, "states") or {}
        for who, s in states.items():
            if s["since"] is None:
                old = before.get(who, {})
                s["since"] = old["since"] if old.get("state") == s["state"] else now
        value(db, "states", states)
        want = value(db, "tmux")
        restarted = bool(want and srv and srv != want)
        found = judge(db, cfg, states, now)
        if restarted:
            found.append(notice("NOW", f"tmux {srv[0]} {srv[1]}", None, None,
                                "tmux restarted, panes may have changed. Confirm them: eng config or eng team apply", "lead"))
        keep(db, found, now)
        value(db, "beat", now)
    acts = {}
    for n in found:
        if n["types"]:
            acts.setdefault(n["member"], n)             # only the first one for each member: save, clear, then next
    send_jobs, claimed = [], set()
    for who, n in acts.items():
        m = cfg["members"].get(who, {})
        if m.get("send") and n["types"] == NEXT:
            if n["task"] and n["task"] in claimed:
                continue
            with eng.data() as db:
                if value(db, "mode") != "live":
                    return
                cur = eng.team()
                if who in cur["members"] and not cur["members"][who].get("out"):
                    job, notices = prepare_send(db, cur, states[who], n["key"])
                    keep(db, notices, now)
                    if job:
                        if n["task"]:
                            claimed.add(n["task"])
                        send_jobs.append(job)
    threads = []
    for job in send_jobs:
        t = threading.Thread(target=run_send, args=(job, now))
        t.start()
        threads.append(t)
    try:
        for who, n in acts.items():
            m = cfg["members"].get(who, {})
            if m.get("send") and n["types"] == NEXT:
                continue
            if restarted and not m.get("state"):
                continue
            with eng.data() as db:                      # it holds the lock while it types: after a switch nothing comes
                if value(db, "mode") != "live":
                    return
                cur = eng.team()                        # as it is now: eng out waits for the same lock
                if who in cur["members"] and not cur["members"][who].get("out"):
                    keep(db, act(db, cur, seat, states[who], n["key"]), now)
    finally:
        for t in threads:
            t.join()


# --- sending via a member's send command
def prepare_send(db, cfg, s, key):
    """Checks all guards for a send command under the DB lock. Returns (job_dict or None, notices)."""
    n, now = dict(db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone()), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]

    def trouble(why):
        text = f"{why}. It should get \"{line(what, who)}\": {n['text']}"
        return None, [notice("NOW", f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        return trouble(f"sent at {eng.hm(n['typed'])}, and nothing came of it") if now - n["typed"] >= TELL else (None, [])
    if eng.col(db, "SELECT 1 FROM notice WHERE key = ?", f"not typed {key}"):
        return None, []
    if what != NEXT or not m.get("send"):
        return trouble("eng types only to Claude Code")
    cleared = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ?", who, CLEAR)[0]
    answered = eng.col(db, "SELECT coalesce(max(at), 0) FROM report WHERE task = ? AND state = 'ANSWER'",
                       n["task"])[0] if n["task"] else 0
    before = eng.col(db, "SELECT max(typed) FROM notice WHERE member = ? AND types = ? AND task IS ? AND typed > ?",
                     who, what, n["task"], max(cleared, answered))[0]
    if before:
        return trouble(f"not sent again, it came at {eng.hm(before)}")
    if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
        return trouble("path has unsupported characters")
    if never_type(db, who, s["state"]):
        return None, []
    if n["key"].startswith("remind ") or eng.running(db, who):
        return None, []
    if n["task"]:
        t = db.execute("SELECT state, member FROM task WHERE id = ?", (n["task"],)).fetchone()
        if not t or t["state"] != "READY":
            return None, []
    return dict(cmd=list(m["send"]), text=line(what, who), notice=n, who=who, key=key), []


def invoke_send(cmd, text, timeout=None):
    """Runs cmd with text on stdin, bounded by timeout. Kills the process group on timeout. Returns (ok, detail)."""
    bound = SEND_TIMEOUT if timeout is None else timeout
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
    except OSError as e:
        return False, f"send failed: {e}"
    try:
        out, err = p.communicate(text + "\n", timeout=bound)
    except subprocess.TimeoutExpired:
        for sig, wait in ((signal.SIGTERM, 0.2), (signal.SIGKILL, None)):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                break
            try:
                p.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        return False, f"send timed out after {bound}s"
    msg = next((x.strip() for x in (out + "\n" + err).splitlines() if x.strip()), "")
    if p.returncode == 0:
        return True, msg or "started"
    return False, msg or f"send exited {p.returncode}"


def run_send(job, now):
    """Runs one prepared send outside the DB lock, then records its outcome."""
    ok, detail = invoke_send(job["cmd"], job["text"])
    n = dict(job["notice"])
    with eng.data() as db:
        if ok:
            n["typed"] = time.time()
            db.execute("UPDATE notice SET typed = ?, told = ? WHERE id = ?", (n["typed"], n["typed"], n["id"]))
            db.execute("COMMIT")
            try:
                log(n["typed"], line_of(n))
            except OSError:
                pass
        else:
            text = f"{detail}. It should get \"{job['text']}\": {n['text']}"
            keep(db, [notice("NOW", f"not typed {job['key']}", job["who"], n["task"], text, "lead")], now)


# --- typing
def act(db, cfg, seat, s, key):
    """Types what this notice says, once. Returns what the lead must know about it: a list of notices."""
    n, now = dict(db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone()), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]

    def trouble(why):
        text = f"{why}. It should get \"{line(what, who)}\": {n['text']}"
        return [notice("NOW", f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        return trouble(f"typed at {eng.hm(n['typed'])}, and nothing came of it") if now - n["typed"] >= TELL else []
    if m.get("state"):
        return trouble("eng types only to Claude Code")
    # One line for a member and a task. A clear or a new answer to that task makes it new.
    cleared = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ?", who, CLEAR)[0]
    answered = eng.col(db, "SELECT coalesce(max(at), 0) FROM report WHERE task = ? AND state = 'ANSWER'",
                       n["task"])[0] if n["task"] else 0
    before = eng.col(db, "SELECT max(typed) FROM notice WHERE member = ? AND types = ? AND task IS ? AND typed > ?",
                     who, what, n["task"], max(cleared, answered))[0]
    if before and what != RENAME:                       # each apply renames once
        return trouble(f"not typed again, it came at {eng.hm(before)}")
    if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
        return trouble("path has unsupported characters")
    srv, want = window.server(cfg), value(db, "tmux")
    if not srv or srv != want:
        return trouble("tmux restarted, confirm the panes with eng config or eng team apply")
    again = look(m, window.seats(cfg))
    if (not again.get("session") or [again.get(k) for k in ("state", "session")] != ["idle", s.get("session")]
            or again["since"] != s["since"]):
        return []                                       # it does something now
    others = ({o["name"] for i, o in cfg["members"].items() if i != who}
              | {i for i in cfg["members"] if i != who} | set(cfg["meta"].get("lead", [])))
    mine_old = set(eng.col(db, "SELECT name FROM old_name WHERE member = ?", who))
    if again.get("name") and again["name"] != m["name"] and again["name"] in others - mine_old:
        return trouble(f"pane has {again['name']}'s session")
    if never_type(db, who, again["state"]):
        return []
    if what == CLEAR and not may_clear((value(db, "saved") or {}).get(who), again, now):
        return []
    if what == NEXT and n["task"]:
        t = db.execute("SELECT state, member FROM task WHERE id = ?", (n["task"],)).fetchone()
        if n["key"].startswith("remind ") and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return []
        if n["key"].startswith("next ") and (not t or t["state"] != "READY" or eng.running(db, who)):
            return []
    recorded = []

    def record():
        n["typed"] = time.time()
        db.execute("UPDATE notice SET typed = ?, told = ? WHERE id = ?", (n["typed"], n["typed"], n["id"]))
        if what == CLEAR:
            saved = dict(value(db, "saved") or {})
            entry = saved.pop(who, None)
            value(db, "saved", saved)
            eng.message(db, who, f"Your context was cleared. Read your handoff first: {entry['file']}")
        db.execute("COMMIT")
        recorded.append(True)
    why = window.type_line(cfg, m["pane"], line(what, who), before_enter=record)
    if why:
        return trouble(f"can't type: {why}") if now - n["at"] >= TELL else []
    if not recorded:
        record()
    log(n["typed"], line_of(n))
    return []


def save(who, file):
    """A member's handoff. When its turn ends, the loop clears it."""
    cfg = eng.team()
    if who not in cfg["members"]:
        raise eng.No(f"{who} is not a member in team.json")
    if not file:
        return ("Write a handoff for yourself, for example " + os.path.join(eng.folder(), f"handoff-{who}.md") + "\n"
                "Your task, what is done, what comes next, what runs, and all that you must not forget.\n"
                f"Then, as the last act of your turn: {eng.command('save', who)} --file FILE\n"
                "Your context is cleared after that. eng next then names the file")
    _, file = eng.checked("-", file)
    if time.time() - os.path.getmtime(file) > LATER:
        raise eng.No(f"this file is older than {mins(LATER)}. Write down where you are now")
    m = cfg["members"][who]
    cur = claude(m["pane"], window.seats(cfg)) if m.get("pane") and not m.get("state") else {}
    entry = dict(at=time.time(), file=file, **({"session": cur["session"]} if cur.get("session") else {}))
    with eng.data() as db:
        mine = eng.running(db, who)
        value(db, "saved", {**(value(db, "saved") or {}), who: entry})
        eng.note(db, who, mine and mine["id"], f"saved: {file}")
    return "saved. End your turn now. If anybody asks you something before the clear, save again"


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
            if os.path.isdir(eng.folder()) and not same(lock):
                raise eng.No("loop.lock is another file now, so a second loop could run. This one ends")
            try:
                one_round()
            except Exception as e:
                text = f"{type(e).__name__}: {e}"
                for say in (lambda: log(time.time(), f"FAILED {text}"),
                            lambda: print(time.strftime("%H:%M:%S"), "the round failed:", text, flush=True)):
                    try:
                        say()
                    except (OSError, eng.No):       # the folder is away, the disk is full, nobody reads
                        pass


def same(lock):
    """The lock's path still is the file that this loop holds."""
    try:
        return os.path.samestat(os.fstat(lock.fileno()), os.stat(lock.name))
    except FileNotFoundError:
        return False


def mode(who, new):
    cfg, more = eng.team(), ""
    eng.lead_only(cfg, who, "switch the loop")
    if new == "live":
        if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
            raise eng.No("eng types its own path and the team's folder: they can have only letters, digits and ._-/")
        seat = window.seats(cfg)
        sits = {w: look(m, seat)["state"] != "gone" for w, m in cfg["members"].items()
                if m.get("pane") and not m.get("state") and not m.get("out")}
        sends = [eng.called(cfg, w) for w, m in cfg["members"].items() if m.get("send") and not m.get("out")]
        more = f". It types to {', '.join(eng.called(cfg, w) for w in sits if sits[w]) or 'nobody'}"
        more += f". It sends to {', '.join(sends)}" if sends else ""
        lost = [eng.called(cfg, w) for w in sits if not sits[w]]
        more += f". Not found: {', '.join(lost)}" if lost else ""
        more += ". The way back: eng mode dry"
    with eng.data() as db:
        if new == "live":
            srv = window.server(cfg) if any(m.get("pane") and not m.get("state") for m in cfg["members"].values()) else None
            want = value(db, "tmux")
            if want and srv and srv != want:
                raise eng.No("tmux restarted since the panes were set. Check them and run eng config or eng team apply")
            if not want and srv:
                value(db, "tmux", srv)
        value(db, "mode", new)
        db.execute("UPDATE notice SET told = ? WHERE types IS NOT NULL AND told IS NULL", (time.time(),))
        eng.note(db, who, None, f"loop: {new}")
    return f"the loop is {new}{more}"


# --- the lead waits
def wait(who, hours=10, every=5):
    """What the lead must know: [notices]. They come again until they are told(). What came before comes at once,
    then all but LATER, which is collected for half an hour. Reports come also when no loop runs.
    A dry loop types nothing, so the lead gets that too."""
    cfg = eng.team()
    eng.lead_only(cfg, who, "wait")                     # what is told once isn't told again
    with eng.data() as db:
        value(db, "waiter", ME)
    now, first = time.time(), True
    began = moved = time.monotonic()                    # this clock stands still in sleep, and nobody sets it
    seen = None
    problem = dict(mark="NOW", member=None, task=None, helper="lead", types=None,
                   text="the loop doesn't run, or its rounds fail: eng run, and see loop.log")
    while True:
        with eng.data() as db:
            if value(db, "waiter") != ME:
                raise eng.No("another eng wait of this team has taken over")
            keep(db, of_reports(db, cfg), now)
            mine = "told IS NULL" + (" AND types IS NULL" if value(db, "mode") == "live" else "")
            new = [dict(r) for r in db.execute(
                f"SELECT * FROM notice WHERE {mine} ORDER BY mark = 'LATER', mark = 'ACT', id")]
            if new and (first or new[0]["mark"] != "LATER" or min(n["at"] for n in new) <= now - LATER):
                return new
            beat = value(db, "beat") or 0
        tick = time.monotonic()
        if first and now - beat > DEAD:                 # a loop that starts now gets a moment
            moved = tick - DEAD + EVERY + 10
        elif beat != seen:
            moved = tick
        seen = beat
        if tick - moved > DEAD:
            return [problem]
        if tick >= began + hours * 3600:
            return [dict(mark="LATER", member=None, task=None, text=f"nothing in {hours} hours", helper="", types=None)]
        time.sleep(every)
        now, first = time.time(), False


def told(notices):
    """The lead has seen these. Only after they were printed, and not when a newer wait took over: twice beats never."""
    with eng.data() as db:
        if value(db, "waiter") != ME:
            return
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
    if not beat or value(db, "mode") == "off" or abs(time.time() - beat) <= DEAD:
        return []
    return [f"WARNING: no round of the loop for {mins(abs(time.time() - beat))}. The lead starts it: eng run"]
