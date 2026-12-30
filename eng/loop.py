"""The loop of eng: looks at every member every 15 seconds, reminds it, has it cleared, tells the lead what it must know.
Dry, as it starts: it types into no window and only says what it would type. Live: it types only what line() makes."""
import ctypes, fcntl, fnmatch, glob, json, os, re, signal, subprocess, sys, threading, time, uuid
from contextlib import closing
from datetime import datetime

from agents import codex
from domain.clock import ClockTime, QuietWindow, mins, wait_time
from domain.errors import ValidationError
from domain.member import rank_order
from domain.notice import notice
from domain.values import FixedLine
from engine import supervisor
from engine.event_queue import EventQueue, PROBE_EVERY, TimedEvents
from plugins import machine as machine_plugins
from engine.job_runner import JobRunner
from engine.logs import log_anchor, scan_log, scan_tracked
from store.machines import MachineRepo
from views.timed import terminal_text
from views.timers import timer_deadline

import eng, lead_wake, window

EVERY = 15                      # seconds between two rounds
REMIND, TELL = 120, 300         # a member is idle for so long: remind it, tell the lead
SETTLE = 300                    # after eng save, the turn must end within so long to clear
STUCK = 1500                    # busy, but nothing written for so long
LATER = 1800                    # what can wait is told after so long (oldest batch item)
FREE_WAIT = 300                 # a free member waited so long and only the lead can give it work (5 min default)
FREE_AGAIN = 1200               # a free member that was told to the lead is told again after so long (20 min default)
P1_WAIT = 600                   # a finished result that a priority 1 task waits for is so old
UNBLOCK_SOON = 900              # a task or look becomes free for a member within so long
ONLY_SOON = 1200                # 20 min: skip idle-ok task hint if an --only member is free or gets free within this
SOON = 180                      # another running task is due within so long: wait for it once
LEAD_QUIET = 180                # the lead added or edited tasks within so long: wait one round
DEAD = 180                      # no good round for so long: the loop doesn't run
CACHE_ENDS, WORTH = 600, 100_000        # an idle member's cache ends within so long, and its context is worth it
IDLE_CLEAR, IDLE_CONTEXT = 600, 50_000  # idle member clears after 10 min without idle-ok; default group context limit 50k
QUOTA = 5                       # percent
SEND_TIMEOUT = 30               # seconds to wait for a member's send command
CHECK_EVERY = 60                # default seconds between runs of a project check
CHECK_TIMEOUT = 10              # default seconds to wait for a project check
CHECK_TTL = 300                 # a check's last good busy answer counts for at most 5 minutes
CHECK_REPEAT = 1200             # unchanged project check line repeats every 20 minutes
CHECK_BUSY_FREE = 600           # free for 10 minutes and busy again starts a new busy summary
P1_MACHINE_STUCK = 600          # a P1 task stuck on a busy machine for 10 minutes escalates to NOW
TIMED_MACHINE_WARN = 300        # 5 minutes before a timed task's start, warn NOW if blocked by a machine
DEADLINE_RISK = 3600            # downstream timed task within 60 minutes puts a NO GO deadline at risk
TIMER_MIN = 300                 # waits of 5 minutes or shorter stay untouched
PREPARE_DEFAULT = 5             # default minutes before a timed task to prepare a member
CHECKIN_LINES = 15              # at most so many lines in one consolidated check-in
QUEUE_WAIT = 300                # a lockf process without a child waits for so long
WAIT_ROUNDS, WAIT_MOSTLY = 20, 16       # not busy in 16 of the last 20 minute-spaced observations with a task
SPIN_WINDOW, SPIN_TURN, SPIN_TURNS = 900, 30, 10        # >10 turns under 30s in 15 min with large context
BOTTLE = 900                    # a READY task of priority 1 or 2 that only busy members may take, for so long
SAME_REPORT = 300               # the same report again within so long is told once
ROUNDS_KEEP = 2000              # lines kept in rounds.log
ME = uuid.uuid4().hex           # this program, among several eng wait
NEXT, SAVE, CLEAR, RENAME, COMPACT = "next", "save", "clear", "rename", "compact"
STOP, LATER_CMD, END_WAIT, RESTART = "stop", "later", "end-wait", "restart"
ALLOWED = (NEXT, SAVE, CLEAR, RENAME, COMPACT, STOP, LATER_CMD, END_WAIT)
COMMANDS = ("state", "send", "answer_send", "restart")      # of a member. {pane} in them is its pane
TIMED_WAKE = "timed wake "


def line(what, who):
    """Build a fixed member command with the current team paths."""
    if what not in ALLOWED:
        raise ValueError(f"eng never types: {what}")
    name = eng.team()["members"][who]["name"] if what == RENAME else ""
    return FixedLine(what, who, name=name, program=os.path.abspath(eng.__file__), folder=eng.folder())


def describe_line(what, who):
    """A refusal or dry run must still be printable if the path cannot be typed."""
    try:
        return str(line(what, who))
    except ValidationError as error:
        return f"{what} ({error})"


# --- the state of a member: {state, since, used, left, wrote, quota}. since is None when the source doesn't know it
def is_codex(m):
    return m.get("agent") == "codex"


def is_agy(m):
    return m.get("agent") == "agy"


def external(m):
    return is_codex(m) or is_agy(m) or bool(m.get("state"))


def agy_state(cfg, pane):
    """Observe only a live foreground agy in the selected pane."""
    if not pane:
        return dict(state="gone")
    try:
        where = window.tmux(cfg, "display-message", "-p", "-t", pane,
                            "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_current_command}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead, command = where.split()
        if int(dead):
            return dict(state="gone")
        if int(mode) or os.path.basename(command) != "agy":
            return dict(state="unreadable")
        from agents import agy
        text = window.tmux(cfg, "capture-pane", "-p", "-t", pane)
        return agy.observe(text, int(y), int(x), int(mode))
    except (ImportError, ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def codex_state(cfg, pane):
    """Read the marked pane on this team's server. Never infer tokens or quota from a percentage."""
    if not pane:
        return dict(state="gone")
    try:
        where = window.tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead}")
        if not where:
            return dict(state="gone")
        y, x, mode, dead = map(int, where.split())
        if dead:
            return dict(state="gone")
        text = window.tmux(cfg, "capture-pane", "-p", "-t", pane)
        return codex.observe(text, y, x, mode)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def live_lead_panes(cfg, server):
    """Pane numbers are meaningful only on the pinned tmux server."""
    if not server:
        return set()
    try:
        listed = window.tmux(cfg, "list-panes", "-a", "-F", "#{pid} #{start_time} #{pane_id} #{pane_dead}")
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {fields[2] for row in (listed or "").splitlines() if len(fields := row.split()) == 4
            and fields[:2] == server and fields[3] == "0"}


def read_lead_context(cfg, server):
    pins = cfg["meta"].get("lead_panes", {})
    live = live_lead_panes(cfg, server) if pins else set()
    readings = {}
    for name, pane in pins.items():
        if pane in live:
            seen = codex_state(cfg, pane)
            if seen["state"] in ("idle", "busy", "waiting") and (left := seen.get("context_left")) is not None:
                readings[name] = {"pane": pane, "context_left": left}
    return {"server": server, "panes": readings} if readings else {}


def visible_lead_context(cfg, server, observed):
    if not observed or observed["server"] != server:
        return {}
    live = live_lead_panes(cfg, server)
    pins = cfg["meta"].get("lead_panes", {})
    return {name: {"context_left": reading["context_left"]} for name, reading in observed["panes"].items()
            if pins.get(name) == reading["pane"] and reading["pane"] in live}


def look(m, seat):
    try:
        if is_agy(m):
            seen = asked(m["state"]) if m.get("state") else None
            observed = agy_state(eng.team(), m.get("pane"))
            if seen is not None:
                if seen["state"] == "idle" and observed["state"] != "idle":
                    seen["state"] = observed["state"]
                if seen.get("model") and seen["model"] != observed.get("model"):
                    return seen  # The footer's effort belongs to a different model.
                return {**seen, **{k: observed[k] for k in ("model", "effort") if k in observed}}
            return dict(since=None, used=0, **observed)
        if m.get("state"):
            return asked(m["state"])
        if is_codex(m):
            return dict(since=None, used=0, **codex_state(eng.team(), m.get("pane")))
        return claude(m["pane"], seat) if m.get("pane") else None
    except Exception:                                   # files of another program, in any shape: it hides nobody else
        return dict(state="unreadable", since=None, used=0)


def asked(command):
    """Read STATE CONTEXT-TOKENS QUOTA-LEFT-IN-PERCENT [MODEL]. A ? means unknown."""
    try:
        words = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout.split(None, 3)
        number = lambda n: None if words[n] == "?" else float(words[n])
        context = number(1)
        seen = dict(state=words[0], since=None, used=int(context or 0), quota=number(2))
        if context is None:
            seen["context_unknown"] = True
        if len(words) == 4:
            model = "".join(c if c.isprintable() else " " for c in words[3]).strip()
            if model and model != "?":
                seen.update(model=model, model_source="state")
        return seen
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return dict(state="unreadable", since=None, used=0)


def sessions(seat):
    """All Claude Code sessions in the team's panes: (pane, steps up to the pane's first program, session)."""
    for file in glob.glob(os.path.expanduser("~/.claude/sessions/*.json")):
        try:
            with open(file, encoding="utf-8") as f:
                s = json.load(f)
            at, steps = seat(s["pid"])
            s["sessionId"], s.get
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if at:
            yield at, steps, s


def tops(seat):
    """{pane: its session}. One that a session started itself is further from the pane and doesn't count."""
    best = {}
    for at, steps, s in sessions(seat):
        if at not in best or steps < best[at][0]:
            best[at] = (steps, s)
    return {at: s for at, (_, s) in best.items()}


def pin(s): return [s["pid"], s.get("procStart")]       # a pid alone can come again


def needs_pane(m): return any("{pane}" in w for k in COMMANDS for w in m.get(k, []))


def numbered(m):
    """A pane number in team.json that eng would type by."""
    return bool(m.get("pane") and not is_codex(m) and (is_agy(m) or not m.get("state") or needs_pane(m)))


def signs(cfg):
    """Who carries which sign now: ({pane: session}, {pane: ids}). It runs ps, so not while the database is locked."""
    seat = window.seats(cfg)
    outside = any(external(m) or m.get("send") for m in cfg["members"].values())
    return tops(seat), window.carriers(seat) if outside else {}


def placed(cfg, db=None, seen=None):
    """The settings with each member's pane as it is now, and {pane} in its commands filled in. Never written to a file.
    A Claude Code member is found by its session's name, any other by ENG_MEMBER=<id>. The number in team.json counts
    only when nobody carries the name, and for ENG_MEMBER only until the member had it once.
    cfg["lost"]: {member: why eng doesn't know its pane}. cfg["numbered"]: who was found only by the number."""
    seen = seen or signs(cfg)
    if db is None:
        with eng.data() as db:
            return placed(cfg, db, seen)
    cfg = json.loads(json.dumps(cfg))
    members, (here, carried) = cfg["members"], seen
    others = {i for i, m in members.items() if external(m) or m.get("send")}
    had = value(db, "had_env") or []
    # after eng team apply a session has its old name, maybe another member's, until /rename came: it is known by its pid
    pins = {i: p for i, p in (value(db, "pins") or {}).items() if i in members and i not in others}
    owner = {at: i for at, s in here.items() for i, p in pins.items() if pin(s) == p}
    names = {m["name"]: i for i, m in members.items() if i not in others}
    claims = {}
    for at, s in here.items():
        name = s.get("name") if isinstance(s.get("name"), str) else None
        who = owner.get(at) or names.get(name)
        if who:
            claims.setdefault(who, set()).add(at)
    for at, ids in carried.items():
        for who in ids & others:
            claims.setdefault(who, set()).add(at)
    cfg["lost"], cfg["numbered"], cfg["env"] = {}, [], sorted(i for i in others if i in claims)
    for who, m in members.items():
        at, number = sorted(claims.get(who, ())), m.pop("pane", None)
        sign = f"ENG_MEMBER={who}" if who in others else f"the session name {m['name']}"
        taken = [i for i, panes in claims.items() if i != who and number in panes]
        if len(at) > 1 or (at and [i for i, panes in claims.items() if i != who and at[0] in panes]):
            cfg["lost"][who] = f"more than one claim: {sign} is in {', '.join(at)}" if len(at) > 1 else \
                f"pane {at[0]} carries the signs of two members"
        elif at and (is_codex(m) or is_agy(m)) and (carried[at[0]] != {who} or at[0] in cfg["meta"].get("lead_panes", {}).values()):
            cfg["lost"][who] = f"pane {at[0]} has conflicting identities"
        elif at:
            m["pane"] = at[0]
        elif number and not taken and who not in had and not is_codex(m) and not (is_agy(m) and
                (number in carried or number in here or number in cfg["meta"].get("lead_panes", {}).values())):
            m["pane"] = number
            cfg["numbered"].append(who)
        elif is_codex(m) or is_agy(m) or who not in others or needs_pane(m):
            cfg["lost"][who] = f"no pane has {sign}" + (f", and {number} is {members[taken[0]]['name']}'s" if taken else "")
        for k in COMMANDS:
            if k in m and "pane" in m:
                m[k] = [w.replace("{pane}", m["pane"]) for w in m[k]]
    return cfg


def session_of(cfg, who):
    """The Claude Code session of this member, or {}."""
    if external(cfg["members"][who]):
        return {}
    cfg = placed(cfg)
    m = cfg["members"][who]
    return claude(m["pane"], window.seats(cfg)) if m.get("pane") else {}


def claude(pane, seat):
    """The Claude Code session whose program runs in this pane. One that it started itself is further from the pane."""
    found = [(-steps, s.get("statusUpdatedAt") or 0, s["sessionId"], s) for at, steps, s in sessions(seat) if at == pane]
    if not found:
        return dict(state="gone", since=None, used=0)
    s = max(found, key=lambda f: f[:3])[3]
    since = s["statusUpdatedAt"] / 1000 if s.get("statusUpdatedAt") else None
    state = s.get("status") if isinstance(s.get("status"), str) and s.get("status") else "unknown"
    name = s.get("name") if isinstance(s.get("name"), str) else None
    out = dict(state=state, since=since, used=0, session=s["sessionId"], name=name)
    identity = model_process(pane, s)
    if identity:
        out["_model_identity"] = identity
    for file in glob.glob(os.path.expanduser(f"~/.claude/projects/*/{s['sessionId']}.jsonl")):
        out.update(last_step(file), wrote=os.path.getmtime(file))
    return out


class ProcessInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid", "svuid", "svgid", "reserved")]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "pjobc", "tdev", "tpgid", "nice")]
    _fields_ += [("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


def process_started(pid):
    """Return a kernel process-birth token, or None when it cannot be verified."""
    try:
        if sys.platform == "darwin":
            info = ProcessInfo()
            proc = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
            size = proc(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
            return [info.start_sec, info.start_usec] if size == ctypes.sizeof(info) and info.pid == pid and info.start_sec else None
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/stat", encoding="ascii") as f:
                started = f.read().rsplit(")", 1)[1].split()[19]
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
                boot = f.read().strip()
            return [boot, started] if boot and started.isdigit() else None
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return None


def model_process(pane, session):
    """A live process and birth token distinguish a clear from a replacement."""
    pid = session.get("pid")
    if type(pid) is not int or pid <= 0:
        return None
    started = process_started(pid)
    return [pid, started, session.get("procStart"), pane, session.get("name")] if started else None


def model_config(member):
    """Only a configured native Claude member can own a retained model."""
    if not member or external(member) or member.get("send") or member.get("restart") or not member.get("name"):
        return None
    return [member["name"], member.get("pane")]


def retain_models(cfg, states, cache):
    members = cfg["members"]
    saved = {who: item for who, item in cache.items() if model_config(members.get(who)) is not None
             and item.get("config") == model_config(members[who])}
    for who, state in states.items():
        identity = state.pop("_model_identity", None)
        config = model_config(members.get(who))
        if not config:
            continue
        model = state.get("model")
        old = saved.get(who)
        if old and ((identity and old.get("identity") != identity) or (not identity and model)):
            saved.pop(who)
        if not identity:
            continue
        if isinstance(model, str) and model.strip() and model != "<synthetic>":
            saved[who] = dict(config=config, identity=identity, model=model)
        elif (old := saved.get(who)) and old.get("identity") == identity:
            state["model"] = old["model"]
    return saved


def invalidate_models(db, old, new):
    """Forget models when a configured member or its agent identity changes."""
    before, after = old.get("members", {}), new.get("members", {})
    changed = {who for who in before.keys() | after.keys() if model_config(before.get(who)) != model_config(after.get(who))}
    if not changed:
        return
    epochs = value(db, "claude_model_epochs") or {}
    value(db, "claude_model_epochs", {**epochs, **{who: epochs.get(who, 0) + 1 for who in changed}})
    cache = value(db, "claude_models") or {}
    kept = {who: item for who, item in cache.items() if who not in changed}
    if kept != cache:
        value(db, "claude_models", kept)
    states = value(db, "states") or {}
    updated = {who: ({k: v for k, v in state.items() if k not in ("model", "model_source", "effort")} if who in changed else state)
               for who, state in states.items()}
    if updated != states:
        value(db, "states", updated)


def _is_compact_user(r, content):
    """True when a transcript user entry comes from /compact rather than a real prompt."""
    if r.get("isCompactSummary"):
        return True
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
        content = content[0].get("text")
    if isinstance(content, str):
        s = content.strip()
        return (s == "/compact" or "<command-name>/compact</command-name>" in s
                or s.startswith("<local-command-stdout>"))
    return False


def last_step(file):
    """The context and the end of the cache after the last answer of the model, and when somebody last asked it.
    Only the end of the file is read. If nobody asked in it, its first time counts: it was before that."""
    with open(file, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - (4 << 20)))
        lines = f.read().split(b"\n")
    out, asked_found, events = {}, False, []
    cutoff = time.time() - SPIN_WINDOW
    for text in reversed(lines):
        try:
            r = json.loads(text)
            if r.get("isSidechain") or r.get("isMeta"):
                continue
            if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
                if "used" not in out:
                    post = (r.get("compactMetadata") or {}).get("postTokens")
                    out["used"] = int(post) if isinstance(post, (int, float)) and not isinstance(post, bool) else 0
                continue
            at = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp()
            if "used" in out and asked_found and at < cutoff - SPIN_TURN:
                break
            if (r.get("type") == "attachment" and isinstance(r.get("attachment"), dict)
                    and r["attachment"].get("type") == "queued_command"):
                if str(r["attachment"].get("prompt") or "").strip() == "/compact":
                    continue
                events.append((at, "ask"))
                if not asked_found:
                    out["asked"], asked_found = at, True
                continue
            said = r["message"]
            if r["type"] == "user":
                if _is_compact_user(r, said.get("content")):
                    continue
                if not any(p["type"] == "tool_result" for p in said["content"] if isinstance(p, dict)):
                    events.append((at, "ask"))
                    if not asked_found:
                        out["asked"], asked_found = at, True
                    continue
            if not asked_found:
                out["asked"] = at
            if r["type"] != "assistant" or said.get("model") == "<synthetic>":
                continue
            events.append((at, "ans"))
            if "used" in out:
                continue
            u = said["usage"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        short = (u.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")
        kinds = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        out["used"] = sum(u.get(k) or 0 for k in kinds)
        out["model"] = said.get("model")
        out["cache_ends"] = at + (300 if short else 3600)
    if events:
        turns, last_ask, last_ans = [], None, None
        for at, kind in reversed(events):
            if kind == "ask":
                if last_ask is not None and last_ans is not None and last_ans >= cutoff:
                    turns.append(last_ans - last_ask)
                last_ask, last_ans = at, None
            elif kind == "ans" and last_ask is not None:
                last_ans = at
        if last_ask is not None and last_ans is not None and last_ans >= cutoff:
            turns.append(last_ans - last_ask)
        short_turns = sum(1 for d in turns if 0 <= d < SPIN_TURN)
        out["short_turns"] = short_turns
        out["all_short"] = bool(turns) and all(0 <= d < SPIN_TURN for d in turns)
    return out


# --- the rules
def in_quiet_time(cfg, now):
    spec = cfg.get("limits", {}).get("quiet")
    if not spec:
        return False
    local = time.localtime(now)
    return QuietWindow.parse(spec).contains(ClockTime(local.tm_hour, local.tm_min))


def judge(db, cfg, states, now):
    """All that is to be done now, as notices. The mark is ACT, NOW or LATER. A key counts only once."""
    out = of_reports(db, cfg, now)

    def tell(mark, key, member, task, text, types=None):
        out.append(notice(mark, key, member, task, text, "" if types else "lead", types))
    of_time(db, now, tell)
    of_machine_holds(db, cfg, now, tell)
    of_p1_busy(db, cfg, now, tell)
    of_timed_machine(db, cfg, now, tell)
    of_bottleneck(db, cfg, states, now, tell)
    prepare_timed(db, cfg, states, now, tell)
    wakes = (value(db, "timed_wakes") or {}) if value(db, "mode") == "live" else {}
    for who, s in states.items():
        m, key = cfg["members"][who], wakes.get(who)
        if m.get("out"):
            of_out_member(db, cfg, who, s, now, tell)
        elif (key and s["state"] == "idle" and (m.get("answer_send") or not (external(m) or m.get("send")))
              and not never_type(db, who, s["state"], what=NEXT, answer=True)
              and not eng.col(db, "SELECT 1 FROM notice WHERE key = ? AND typed IS NOT NULL", key)):
            tell("ACT", key, who, None, "a timed result is ready", NEXT)
        else:
            of_member(db, cfg, who, s, now, tell)
    return out


def _nogo_urgent(db, cfg, r, now):
    """True when a NO GO must wake the lead at once (second NO GO, --escalate, deadline at risk, or configured keyword)."""
    others = eng.col(db, "SELECT other FROM task_looks_at WHERE task = ?", r["task"])
    if others:
        q = ",".join("?" * len(others))
        prev = eng.col(
            db,
            f"SELECT count(*) FROM report WHERE id < ? AND state IN ('NOGO','RED') "
            f"AND (task = ? OR task IN (SELECT task FROM task_looks_at WHERE other IN ({q})))",
            r["id"], r["task"], *others,
        )[0]
    else:
        prev = eng.col(
            db,
            "SELECT count(*) FROM report WHERE id < ? AND state IN ('NOGO','RED') AND task = ?",
            r["id"], r["task"],
        )[0]
    if prev >= 1:
        return True
    if r["id"] in set(value(db, "escalated_reports") or []):
        return True
    esc_tasks = set(value(db, "escalate_tasks") or [])
    rel = [r["task"], *others]
    if any(tid in esc_tasks for tid in rel):
        return True
    rq = ",".join("?" * len(rel))
    soon = eng.col(
        db,
        f"SELECT id FROM task JOIN needs ON task = id WHERE after IN ({rq}) "
        f"AND {eng.OPEN} AND not_before IS NOT NULL AND not_before <= ? LIMIT 1",
        *rel, now + DEADLINE_RISK,
    )
    if soon:
        return True
    for tid in rel:
        trow = db.execute("SELECT due FROM task WHERE id = ?", (tid,)).fetchone()
        if trow and trow["due"] and trow["due"] < now:
            return True
    pats = cfg.get("limits", {}).get("nogo_now") or []
    if pats:
        titles = [r["title"]] + [eng.get(db, o)["title"] for o in others]
        hay = " ".join([r["line"], *titles]).lower()
        if any(p.lower() in hay for p in pats):
            return True
    return False


def of_reports(db, cfg, now=None):
    now = time.time() if now is None else now
    out, seen = [], set(value(db, "seen") or ())
    told = seen | set(eng.col(db, "SELECT key FROM notice"))
    new = """SELECT report.*, kind, priority, title FROM report JOIN task ON task.id = task
             WHERE report.state NOT IN ('ANSWER', 'ANSWER_KEEP') AND 'report ' || report.id NOT IN (SELECT key FROM notice)
             ORDER BY report.id"""
    for r in db.execute(new).fetchall():
        key = f"report {r['id']}"
        if key in seen:
            continue
        twins = eng.col(db, "SELECT id FROM report AS old WHERE id < ? AND task = ? AND state = ? AND member = ? AND line = ? "
                        "AND file = ? AND at >= ? AND NOT EXISTS (SELECT 1 FROM log WHERE task = old.task "
                        "AND act = 'started' AND at > old.at AND at <= ?)", r["id"], r["task"], r["state"], r["member"],
                        r["line"], r["file"], r["at"] - SAME_REPORT, r["at"])
        if any(f"report {i}" in told for i in twins):       # the same report again, and no new start between: told once
            continue
        told.add(key)
        is_wait = r["state"] == "WAIT" or (r["state"] == "QUESTION" and bool(wait_time(r["line"])))
        helper = "lead" if r["state"] in ("QUESTION", "WAIT") else cfg["kinds"].get(r["kind"], {}).get("helper", "lead")
        label = {"NOGO": "NO GO", "RED_KEEP": "RED (going on)"}.get(r["state"], r["state"])
        text = f"{label}: {r['line']}" + (f" ({r['file']})" if r["file"] else "")
        if is_wait:
            mark = "LATER"
        elif r["state"] == "NOGO":
            mark = "NOW" if _nogo_urgent(db, cfg, r, now) else "LATER"
        elif r["state"] in ("QUESTION", "RED_KEEP") or (r["state"] == "RED" and r["priority"] == 1):
            mark = "NOW"
        else:
            mark = "LATER"
        out.append(notice(mark, key, r["member"], r["task"], text, helper))
    return out


def of_p1_busy(db, cfg, now, tell):
    """Escalates to NOW when a P1 READY task is stuck on a check-reported busy machine for P1_MACHINE_STUCK seconds."""
    busy = busy_resources(db, cfg, now)
    use = eng.in_use(db)
    held_m, _ = machine_holds_state(db, cfg, now)
    since = dict(value(db, "p1_busy_since") or {})
    active = {}
    for t in db.execute("SELECT * FROM task WHERE state = 'READY' AND priority = 1 ORDER BY id").fetchall():
        if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            continue
        for m in eng.col(db, "SELECT machine FROM task_machine WHERE task = ? ORDER BY machine", t["id"]):
            if m in busy and use.get(m) != t["id"] and m not in held_m:
                k = f"{t['id']}:{m}"
                first_at = since.get(k, now)
                active[k] = first_at
                if now - first_at >= P1_MACHINE_STUCK:
                    tell("NOW", f"p1-busy {t['id']} {m} {int(first_at)}", None, t["id"],
                         f"P1 task {t['id']} stuck {mins(now - first_at)}: {m} is busy ({busy[m]['why']})")
    if active != since:
        value(db, "p1_busy_since", active)


def of_timed_machine(db, cfg, now, tell):
    """From 5 min before a timed READY task's start (and after), warns NOW if a machine blocks it, naming machine & holder."""
    repo = MachineRepo(db)
    leases = repo.leases()
    use = {m: lease.holder(repo.team) for m, lease in leases.items()}
    held_m, _ = machine_holds_state(db, cfg, now)
    busy = busy_resources(db, cfg, now)
    rows = db.execute(
        "SELECT * FROM task WHERE state = 'READY' AND not_before IS NOT NULL AND not_before <= ? "
        "ORDER BY priority, not_before, id",
        (now + TIMED_MACHINE_WARN,),
    ).fetchall()
    for t in rows:
        if waits_for_task(db, t):
            continue
        machines = eng.col(db, "SELECT machine FROM task_machine WHERE task = ? ORDER BY machine", t["id"])
        if not machines:
            continue
        when = (f"starts at {eng.hm(t['not_before'])} (in {mins(t['not_before'] - now)})"
                if now < t["not_before"]
                else f"due at {eng.hm(t['not_before'])} (overdue {mins(now - t['not_before'])})")
        told_direct = False
        for m in machines:
            if use.get(m, t["id"]) != t["id"]:
                holder = use[m]
                if isinstance(holder, int):
                    ht = eng.get(db, holder)
                    hwho = eng.called(cfg, ht["member"]) if ht["member"] else "unassigned"
                    u = leases[m].until
                    u_s = f", until {eng.hm(u)}" if u else ""
                    desc = f"held by task {holder} ({hwho}, {ht['state']}{u_s})"
                    hkey = f"task-{holder}"
                else:
                    desc = f"held by {eng.holder_label(holder)}"
                    hkey = f"ext-{holder}"
            elif m in held_m:
                h = held_m[m]
                desc = f"held by {h.get('by', 'lead')} until {eng.hm(h['until'])} ({h['why']})"
                hkey = f"hold-{int(h['until'])}"
            elif use.get(m) != t["id"] and m in busy:
                desc = f"busy ({busy[m]['why']})"
                hkey = "busy"
            else:
                continue
            told_direct = True
            tell("NOW", f"timed-machine {t['id']} {int(t['not_before'])} {m} {hkey}", None, t["id"],
                 f"timed task {t['id']} (P{t['priority']}) {when}, blocked by {m}: {desc}")
        if not told_direct:
            why = eng.no_machine(db, cfg, t["id"], machines)
            if why:
                tell("NOW", f"timed-machine {t['id']} {int(t['not_before'])} group", None, t["id"],
                     f"timed task {t['id']} (P{t['priority']}) {when}, blocked: {why}")


def of_time(db, now, tell):
    for t in db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND due < ?", (now,)).fetchall():
        tell("LATER", f"over {t['id']} {t['due']}", t["member"], t["id"], f"its time ended at {eng.hm(t['due'])}")
    for lease in MachineRepo(db).mine():
        if lease.kind != "task":
            continue
        t, until = eng.get(db, lease.number), lease.until
        if not lease.is_overdue(now, t["state"] == "RUNNING"):
            continue
        text = f"{t['state']} and still holds {lease.machine}, "
        text += f"its time ended at {eng.hm(until)}" if until else "with no end time"
        waits = eng.col(db, "SELECT id FROM task JOIN task_machine ON task = id WHERE state = 'READY' AND machine = ?",
                        lease.machine)
        if waits:
            text += f". Task {', '.join(map(str, waits))} waits for it"
        mark = "NOW" if waits else "LATER"
        tell(mark, f"machine {lease.machine} {t['id']} {t['state']} {until} {mark}", t["member"], t["id"], text)


def of_bottleneck(db, cfg, states, now, tell):
    """A READY task of priority 1 or 2 that only busy members may take, for BOTTLE seconds or more, with what would free it."""
    reservations = value(db, "reservations") or {}

    def free(who, task):
        return eng.member_free(db, cfg, who, task, states, reservations)

    since, seen = dict(value(db, "bottle") or {}), {}
    for t in db.execute("SELECT * FROM task WHERE state = 'READY' AND priority <= 2 ORDER BY id").fetchall():
        machines = eng.col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"])
        taken = eng.no_machine(db, cfg, t["id"], machines)
        if eng.blocked(db, cfg, t) not in (None, taken):         # it waits for work, a time or a limit: not for members
            continue
        fits = [w for w in cfg["members"] if eng.misfit(db, cfg, t, w) is None]
        if not fits or any(free(w, t) for w in fits):
            continue
        seen[str(t["id"])] = since.get(str(t["id"]), now)
        if now - seen[str(t["id"])] < BOTTLE:
            continue
        help = f"a machine ({taken})" if taken else f"another member of level {t['level']}"
        if not taken:
            others = [w for w in cfg["members"] if w not in fits and eng.misfit(db, cfg, t, w, ignore_only=True) is None]
            if others:
                others.sort(key=lambda w: (not free(w, t), w))
                help = f"another member: {', '.join(eng.called(cfg, w) for w in others)}"
        tell("LATER", f"bottleneck {t['id']} {int(seen[str(t['id'])])}", None, t["id"],
             f"bottleneck: task {t['id']} (P{t['priority']}) waits {mins(now - seen[str(t['id'])])}, "
             f"only busy members may take it ({', '.join(eng.called(cfg, w) for w in fits)}). "
             f"What would free it: {help}")
    value(db, "bottle", seen)


def never_type(db, who, state, allow_shell=False, what=None, answer=False, stop_key=None):
    """Why nothing may be typed to this member now, or None. A task in WAITS from its own QUESTION, with no hold,
    does not keep the next line from a member: eng next then gives a second task. Not with a send command: that
    may clear the context first. An answer line never clears. /compact never starts or continues work."""
    if what == COMPACT:
        return None
    typed_next = what == NEXT and (answer or not eng.team()["members"].get(who, {}).get("send"))
    if state == "shell" and not allow_shell:
        return "a command of its own still runs"
    if what == STOP and stop_key:
        if state != "idle" or eng.pending_stop(db, who)[1] != stop_key:
            return "no matching idle stop request"
        return None
    waits = db.execute(
        "SELECT * FROM task WHERE member = ? AND state IN ('WAITS','RED') "
        f"AND NOT (state = 'RED' AND {eng.LOOK}) "
        "AND NOT (? AND state = 'WAITS' AND hold = '') ORDER BY hold = '', id",
        (who, typed_next)).fetchone()
    if waits:
        return f"task {waits['id']} is stopped" if waits["hold"] else f"task {waits['id']} waits for the lead's answer"
    mine = eng.running(db, who)
    if mine:
        started = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", mine["id"])[0]
        done_rep = eng.col(db, "SELECT state FROM report WHERE task = ? AND member = ? AND state IN ('DONE','GO') AND at >= ? LIMIT 1",
                           mine["id"], who, started)
        if done_rep:
            return f"task {mine['id']} already has a {done_rep[0]} report"
    return None


def answer_started(db, task, who):
    """True when the last start of this task was made by an answer (eng.answer marks it), and for this member."""
    last = db.execute("SELECT who, act FROM log WHERE task = ? AND act IN ('started', 'answer started') "
                      "ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    return bool(last and last["act"] == "answer started" and last["who"] == who)


def group_cache_ttl(cfg, who):
    """Cache time in seconds for who's group from config, or None."""
    g = cfg["members"][who]["group"]
    mins_val = cfg.get("limits", {}).get("cache_minutes", {}).get(g)
    return mins_val * 60 if mins_val is not None else None


def group_idle_limit(cfg, who):
    """Idle context token limit for who's group from config, or default 50k."""
    g = cfg["members"][who]["group"]
    return cfg.get("limits", {}).get("idle_context", {}).get(g, IDLE_CONTEXT)


def cache_left(cfg, who, s, now):
    """Seconds until this member's cache ends, or None when unknown."""
    ttl = group_cache_ttl(cfg, who)
    pts = []
    if s.get("cache_ends") is not None:
        pts.append(s["cache_ends"])
    if ttl is not None and s.get("since") is not None:
        pts.append(s["since"] + ttl)
    return min(pts) - now if pts else None


def can_type_ctx(m):
    """True when eng can send /clear and save to this member (Claude Code, or external member with answer_send)."""
    return not (is_codex(m) or is_agy(m)) and (not m.get("state") or bool(m.get("send") and m.get("answer_send")))


def uses_send(m, what):
    """True when eng delivers this action through the member's send/answer_send/restart command rather than act()."""
    if (is_codex(m) or is_agy(m)) and what not in (NEXT, STOP):
        return False
    if what == RESTART:
        return bool(m.get("restart"))
    return bool(m.get("send") and (what == NEXT or (m.get("answer_send") and what in (SAVE, CLEAR, STOP, LATER_CMD, END_WAIT))))


def agy_ready(who, cfg, member, idle=True):
    """Recheck the pin, current placement and foreground before delivery."""
    try:
        with eng.data() as db:
            saved = value(db, "tmux")
        if not saved or window.server(cfg) != saved:
            return False
        current = placed(eng.team())
        if (current["meta"].get("tmux") != cfg["meta"].get("tmux") or current["members"].get(who) != member
                or who not in (*current.get("env", ()), *current.get("numbered", ())) or not member.get("pane")):
            return False
        if idle:
            return look(member, None)["state"] == "idle"
        where = window.tmux(cfg, "display-message", "-p", "-t", member["pane"],
                            "#{pane_in_mode} #{pane_dead} #{pane_current_command}")
        return bool(where and where.split() == ["0", "0", "agy"])
    except (eng.No, eng.DatabaseError, OSError, subprocess.SubprocessError):
        return False


def external_clear_blocked(m, s):
    """True when an external member still has a timer or running command, so /clear must not run."""
    return bool(m.get("state") and (s.get("state") == "shell" or s.get("timer_end") is not None))


def _blocked_except_time(db, cfg, t):
    """True when READY task t is blocked by anything other than not_before."""
    looks_at = eng.col(db, "SELECT other FROM task_looks_at WHERE task = ?", t["id"])
    for n in eng.col(db, "SELECT after FROM needs WHERE task = ?", t["id"]):
        if eng.get(db, n)["state"] != "DONE":
            return True
        if n not in looks_at and eng.col(db, f"SELECT 1 FROM task JOIN task_looks_at ON task = id WHERE other = ? AND {eng.OPEN}", n):
            return True
    if eng.no_machine(db, cfg, t["id"], eng.col(db, "SELECT machine FROM task_machine WHERE task = ?", t["id"])):
        return True
    most = cfg.get("limits", {}).get("running_at_most", {}).get(str(t["priority"]))
    if most is not None:
        running = eng.col(db, "SELECT count(*) FROM task WHERE state = 'RUNNING' AND priority = ?", t["priority"])[0]
        if running >= most:
            return True
    return False


def _can_reserve(db, cfg, states, t, w):
    """True when member w is eligible to be reserved for timed task t."""
    m = cfg["members"].get(w)
    if not m or m.get("out"):
        return False
    s = states.get(w)
    if s:
        if s.get("state") not in ("idle", "shell", "busy"):
            return False
        if s.get("quota") is not None and s["quota"] < 1:
            return False
    if eng.misfit(db, cfg, t, w) is not None:
        return False
    if never_type(db, w, s["state"] if s else "idle", allow_shell=True, what=STOP) is not None:
        return False
    return True


def prepare_timed(db, cfg, states, now, tell):
    """1b: 2-5 min before a timed READY task, reserve a fitting member (prefer previous/free, else lowest-cost busy)."""
    prep_sec = cfg.get("limits", {}).get("prepare_minutes", PREPARE_DEFAULT) * 60
    is_live = value(db, "mode") == "live"
    orig = value(db, "reservations") or {}
    res = {k: dict(v) for k, v in orig.items()}
    # Drop stale reservations.
    for tid_s in list(res):
        r = res[tid_s]
        who = r.get("member")
        row = db.execute("SELECT * FROM task WHERE id = ?", (int(tid_s),)).fetchone()
        if (not row or row["state"] != "READY" or not row["not_before"]
                or row["not_before"] > now + prep_sec
                or _blocked_except_time(db, cfg, row)
                or not _can_reserve(db, cfg, states, row, who)):
            res.pop(tid_s, None)
        else:
            r["not_before"] = row["not_before"]
    # Find timed READY tasks within prepare window.
    timed = db.execute(
        "SELECT * FROM task WHERE state = 'READY' AND NOT side AND not_before IS NOT NULL AND not_before <= ? "
        "ORDER BY priority, not_before, id", (now + prep_sec,)).fetchall()
    deferred = value(db, "deferred") or {}
    for t in timed:
        tid_s = str(t["id"])
        if _blocked_except_time(db, cfg, t):
            continue
        if tid_s not in res:
            taken_members = {r["member"] for r in res.values()}
            eligible = [
                w for w in cfg["members"]
                if w not in taken_members and _can_reserve(db, cfg, states, t, w)
            ]
            prefer = (deferred.get(tid_s) or {}).get("prefer")
            free_cands = [w for w in eligible if eng.running(db, w) is None and not eng.rest_until(db, cfg, w, now)]
            if any("seniority" in cfg["members"][w] for w in free_cands):
                free_cands = [w for w in free_cands if eng.member_free(db, cfg, w, t, states, res)]
            chosen = None
            if prefer in eligible and eng.running(db, prefer) is None:
                chosen = prefer
            elif free_cands:
                chosen = min(free_cands, key=lambda w: (
                    rank_order(cfg, t["level"], w),
                    t["level"] not in cfg["members"][w].get("takes_first", ()),
                    not cfg["members"][w].get("first"),
                    w,
                ))
            else:
                busy_cands = [
                    w for w in eligible
                    if (mine := eng.running(db, w)) is not None and mine["priority"] > t["priority"]
                ]
                if busy_cands:
                    def busy_score(w):
                        mine = eng.running(db, w)
                        started = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", mine["id"])[0]
                        has_rep = any(
                            r["file"] and os.path.isfile(r["file"]) and os.path.getsize(r["file"]) > 0
                            for r in db.execute("SELECT file FROM report WHERE task = ? AND at >= ?", (mine["id"], started)).fetchall()
                        )
                        rem = (mine["due"] - now) if mine["due"] else float("inf")
                        return (not has_rep, rem, -mine["priority"], w)
                    chosen = min(busy_cands, key=busy_score)
                else:
                    only = set(eng.names(db, t["id"], "only"))
                    explicit = [
                        w for w in eligible
                        if eng.running(db, w) is None and eng.rest_until(db, cfg, w, now)
                        and (t["member"] == w or {w, cfg["members"][w]["group"]} & only)
                    ]
                    if explicit:
                        chosen = min(explicit)
            if chosen:
                res[tid_s] = {"member": chosen, "not_before": t["not_before"], "at": now, "warned_late": False}
    # Notify reserved busy members (once, at next idle turn end) and warn lead at <= 1 min.
    for tid_s, r in sorted(res.items(), key=lambda kv: int(kv[0])):
        who = r["member"]
        m = cfg["members"][who]
        s = states.get(who)
        mine = eng.running(db, who)
        if not mine or mine["id"] == int(tid_s):
            continue
        stop_key = f"stop {who} {tid_s}"
        asked_stop = bool(eng.col(db, "SELECT 1 FROM notice WHERE key = ? AND typed IS NOT NULL", stop_key))
        if s and s["state"] == "idle" and not asked_stop:
            why_no = never_type(db, who, s["state"], what=STOP)
            if not why_no:
                if external(m) and not uses_send(m, STOP):
                    tell("NOW", f"not typed {stop_key}", who, mine["id"],
                         f"eng types only to Claude Code. It should get \"{describe_line(STOP, who)}\": timed task {tid_s} due at {eng.hm(r['not_before'])}")
                else:
                    tell("ACT", stop_key, who, mine["id"],
                         f"timed task {tid_s} due at {eng.hm(r['not_before'])}, bring task {mine['id']} to a safe stop", STOP)
        if r["not_before"] - now <= 60 and not r.get("warned_late"):
            state_desc = s["state"] if s else "unknown"
            tell("NOW", f"timed-late {tid_s} {who}", who, int(tid_s),
                 f"timed task {tid_s} due at {eng.hm(r['not_before'])}: {eng.called(cfg, who)} is still {state_desc} on task {mine['id']}")
            r["warned_late"] = True
    if is_live and res != orig:
        value(db, "reservations", res)


def direct_clear_report(db, who, s, now):
    """Report file path when this member may be cleared directly without a save, else None.
    Requires: last task ended with DONE, GREEN or GO; not handed back; report file exists, is not empty,
    was written after the task started; no /clear since that report; no untasked work since that report."""
    last = eng.last_task(db, who)
    if last is None:
        return None
    start_at = eng.col(
        db,
        "SELECT max(at) FROM log WHERE task = ? AND who = ? AND act IN ('started', 'answer started')",
        last, who,
    )[0]
    if start_at is None:
        return None
    if eng.col(db, "SELECT 1 FROM log WHERE task = ? AND who = ? AND act LIKE 'handed back:%' AND at >= ? LIMIT 1",
               last, who, start_at):
        return None
    rep = db.execute(
        "SELECT state, file, at FROM report WHERE task = ? AND member = ? AND at >= ? ORDER BY id DESC LIMIT 1",
        (last, who, start_at),
    ).fetchone()
    if not rep or rep["state"] not in ("DONE", "GREEN", "GO", "WAIT") or not rep["file"]:
        return None
    cleared = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types IN (?, ?)", who, CLEAR, RESTART)[0]
    if cleared >= rep["at"]:
        return None
    try:
        st = os.stat(rep["file"])
    except OSError:
        return None
    if not os.path.isfile(rep["file"]) or st.st_size <= 0 or st.st_mtime < start_at:
        return None
    if s.get("asked") is not None and s["asked"] > rep["at"]:
        return None
    settle_from = max(rep["at"], _end_wait_at(db, who, rep["at"]))
    if s.get("since") is not None and s["since"] > settle_from + SETTLE:
        return None
    if (value(db, "busy_after_idle") or {}).get(who, 0) > rep["at"]:
        return None
    return rep["file"]


def keeps_context(db, cfg, who):
    """Reason why this free member keeps its context until 10 min before cache ends, or None."""
    last = eng.last_task(db, who)
    if last is None:
        return None
    for c in db.execute("SELECT * FROM task WHERE continues = ? AND state IN ('READY', 'WAITS')", (last,)).fetchall():
        if eng.misfit(db, cfg, c, who) is None:
            return f"task {c['id']} continues task {last}"
    last_row = db.execute("SELECT member FROM task WHERE id = ?", (last,)).fetchone()
    if last_row and last_row["member"] == who:
        look_id = eng.col(
            db,
            "SELECT id FROM task JOIN task_looks_at ON task = id "
            "WHERE other = ? AND state IN ('READY', 'RUNNING', 'WAITS') LIMIT 1",
            last,
        )
        if look_id:
            return f"task {last} waits for look {look_id[0]}"
    return None


def _end_wait_at(db, who, after):
    if db is None or who is None:
        return 0
    return eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ? AND typed >= ?",
                   who, END_WAIT, after)[0]


def _asked_after_save(saved, s, now, db=None, who=None):
    if "session" in s or "asked" in s:
        if saved["at"] <= s.get("asked", now):
            return True
    if db is not None and who is not None and (value(db, "busy_after_idle") or {}).get(who, 0) > saved["at"]:
        return True
    return False


def save_problem(db, who, saved, s, now):
    """Reason why a saved handoff cannot be used to clear (missing, empty, or stale), or None."""
    if not saved or (saved.get("session") and saved["session"] != s.get("session")):
        return None
    if _asked_after_save(saved, s, now, db, who):
        return None
    settle_from = max(saved["at"], _end_wait_at(db, who, saved["at"]))
    if s["since"] > settle_from + SETTLE:
        last_clear = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types IN (?, ?)", who, CLEAR, RESTART)[0]
        last_save = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ?", who, SAVE)[0]
        if last_save > last_clear and saved["at"] >= last_save:
            return "handoff is stale (member kept working after save)"
        return None
    path = saved.get("file", "")
    try:
        st = os.stat(path)
    except OSError:
        return f"handoff file is missing: {path}"
    if not os.path.isfile(path) or st.st_size <= 0:
        return f"handoff file is empty: {path}"
    if saved["at"] - st.st_mtime > LATER:
        return f"handoff file is stale: {path}"
    return None


def may_clear(saved, s, now, db=None, who=None):
    """True only when this session saved a fresh, non-empty handoff, nobody asked it anything since, and it went idle soon after."""
    if not saved or (saved.get("session") and saved["session"] != s.get("session")):
        return False
    settle_from = max(saved["at"], _end_wait_at(db, who, saved["at"]))
    if _asked_after_save(saved, s, now, db, who) or s["since"] > settle_from + SETTLE:
        return False
    path = saved.get("file", "")
    try:
        st = os.stat(path)
    except OSError:
        return False
    return os.path.isfile(path) and st.st_size > 0 and saved["at"] - st.st_mtime <= LATER


def _defer_task(db, who, tid, timer_end, state_file, now):
    """Moves a member's running task back to READY with not_before=timer_end after a verified clear/restart."""
    eng.drop_until(db, tid)
    MachineRepo(db).release(tid)
    eng.put(db, tid, state="READY", member=None, due=None, not_before=timer_end)
    deferred = dict(value(db, "deferred") or {})
    deferred[str(tid)] = {"file": state_file, "prefer": who, "at": now}
    value(db, "deferred", deferred)
    eng.note(db, "eng", tid, f"later until {eng.hm(timer_end)}: {state_file}")


def _emit_clear(db, cfg, who, s, episode, reason, direct, tell, types_fn):
    """Emits CLEAR, or for an external member with an active timer/command: RESTART, END_WAIT (once), or NOW notice."""
    m = cfg["members"][who]
    if external_clear_blocked(m, s):
        if m.get("restart"):
            key = f"restart-direct {episode}" if direct else f"restart {episode}"
            return types_fn(RESTART, key, None, f"restart to clear ({reason})", allow_shell=True)
        ew_key = f"end-wait {episode}"
        asked_ew = bool(eng.col(db, "SELECT 1 FROM notice WHERE key = ? AND typed IS NOT NULL", ew_key))
        if m.get("answer_send") and not asked_ew:
            return types_fn(END_WAIT, ew_key, None, "end timer or running command before clear", allow_shell=True)
        tell("NOW", f"clear-blocked {episode}", who, None,
             f"cannot clear {eng.called(cfg, who)}: timer or running command is still active")
        return True
    key = f"clear-direct {episode}" if direct else f"clear {episode}"
    return types_fn(CLEAR, key, None, reason)


def measured_context(s):
    if s and s["state"] in ("idle", "busy", "shell", "waiting") and not s.get("context_unknown"):
        return s.get("used")


def record_clear_context(db, n, used):
    if used is None:
        return
    clears = value(db, "clear_contexts") or {}
    who = n["member"]
    clears[who] = {**clears.get(who, {}), "typed": n["typed"], "used": used}
    value(db, "clear_contexts", clears)


def observe_clear_contexts(db, states):
    clears = value(db, "clear_contexts") or {}
    changed = False
    for who, clear in clears.items():
        used = measured_context(states.get(who))
        if clear["typed"] > clear.get("confirmed", 0) and used is not None and used < clear["used"]:
            clear["confirmed"] = clear["typed"]
            changed = True
    if changed:
        value(db, "clear_contexts", clears)


def clear_completed(db, n):
    who, typed = n["member"], n["typed"]
    clear = (value(db, "clear_contexts") or {}).get(who, {})
    return clear.get("confirmed", 0) >= typed or db.execute(
        "SELECT 1 FROM log WHERE who = ? AND act = 'started' AND at > ? LIMIT 1", (who, typed)).fetchone() is not None


def of_out_member(db, cfg, who, s, now, tell):
    """5: a member marked out still gets saved (if needed) and cleared once, unless --keep-context."""
    m = cfg["members"][who]
    out_keep = set(value(db, "out_keep") or [])
    if who in out_keep:
        return
    out_clear = dict(value(db, "out_clear") or {})
    entry = out_clear.get(who)
    if entry and entry.get("done"):
        return
    state, used = s["state"], s["used"]
    if state not in ("idle", "shell") or not can_type_ctx(m):
        return
    episode = f"{who} {int(s['since'])} {s.get('session', '')}"

    def types(what, key, task, text, allow_shell=False):
        why_no = never_type(db, who, state, allow_shell=allow_shell, what=what)
        if not why_no:
            if external(m) and not uses_send(m, what):
                tell("NOW", f"not typed {key}", who, task,
                     f"eng types only to Claude Code. It should get \"{describe_line(what, who)}\": {text}")
                return False
            tell("ACT", key, who, task, text, what)
            return True
        tell("NOW", f"{key} never", who, task, f"{text}. eng types no {what}: {why_no}")
        return False

    saved = (value(db, "saved") or {}).get(who)
    bad_save = save_problem(db, who, saved, s, now)
    if bad_save:
        tell("NOW", f"save-bad {who} {int(saved['at'])}", who, None, f"cannot clear: {bad_save}")
        return
    if may_clear(saved, s, now, db, who):
        _emit_clear(db, cfg, who, s, episode, f"after save: handoff saved {saved['file']}", False, tell, types)
        return
    grp_limit = group_idle_limit(cfg, who)
    if used < grp_limit:
        if entry:
            out_clear[who] = {**entry, "done": True}
            value(db, "out_clear", out_clear)
        return
    if state != "idle":
        return
    rep_file = direct_clear_report(db, who, s, now)
    if rep_file:
        _emit_clear(db, cfg, who, s, episode, f"no save, report is there (out with {used // 1000}k context)", True, tell, types)
    else:
        types(SAVE, f"save-out {episode}", None, f"out with {used // 1000}k context (save first)")


def of_member(db, cfg, who, s, now, tell):
    idle, state, used = now - s["since"], s["state"], s["used"]
    episode = f"{who} {int(s['since'])} {s.get('session', '')}"         # a clear changes only the session
    if state not in ("idle", "shell", "busy"):          # shell: idle, but a command of its own runs in the background
        if idle >= REMIND:
            tell("NOW", f"{state} {episode}", who, None,
                 f"{state} for {mins(idle)}. " + (f"{s['why']}. eng types nothing to it" if s.get("why") else
                                                  "Look at its window, a question may be open"))
        return
    quiet = now - max(s.get("wrote", now), value(db, "awake") or 0)
    if state == "busy" and quiet >= STUCK:
        tell("NOW", f"stuck {who} {int(s['wrote'])}", who, None, f"busy, but nothing written for {mins(quiet)}")
    if s.get("quota") is not None and s["quota"] < QUOTA:
        tell("LATER", f"quota {who} {int(now // 18000)}", who, None, f"{s['quota']:.0f} % of its quota is left")
    if state == "busy":
        for u in (value(db, "untils") or {}).values():
            if u["member"] == who and u.get("ended") == "timeout":
                tell("NOW", f"until-timeout {who} {u['task']} {u['id']}", who, u["task"],
                     f"wait on {os.path.basename(u['file'])} timed out at {eng.hm(u['by'])}")
        return
    m = cfg["members"][who]
    never = never_type(db, who, state, what=NEXT)

    def types(what, key, task, text, allow_shell=False):
        """Types it, or says why not: to a member in one of these states nothing is ever typed. Returns True if ACT."""
        why_no = never_type(db, who, state, allow_shell=allow_shell, what=what, answer=key.startswith("answer "),
                            stop_key=key if what == STOP else None)
        if not why_no:
            if external(m) and not uses_send(m, what):
                tell("NOW", f"not typed {key}", who, task,
                     f"eng types only to Claude Code. It should get \"{describe_line(what, who)}\": {text}")
                return False
            tell("ACT", key, who, task, text, what)
            return True
        elif what in (NEXT, RENAME):
            tell("LATER", f"{key} never", who, task, f"{text}. eng types nothing: {why_no}")
        else:
            tell("NOW", f"{key} never", who, task, f"{text}. eng types no {what}: {why_no}")
        return False
    pending, stop_key = eng.pending_stop(db, who)
    if pending:
        if state == "idle":
            types(STOP, stop_key, pending["id"], f"bring held task {pending['id']} to a safe stop")
        return
    untils = value(db, "untils") or {}
    mine = eng.running(db, who)
    side_mine = eng.side_running(db, who)
    mine_u = untils.get(str(mine["id"])) if mine else None
    waits_task = db.execute(
        "SELECT * FROM task WHERE member = ? AND state IN ('WAITS','RED') "
        f"AND NOT (state = 'RED' AND {eng.LOOK}) ORDER BY hold = '', id",
        (who,)).fetchone()
    has_task = mine or side_mine or waits_task
    until_ended = any(u["member"] == who and u.get("ended") for u in untils.values())
    clearing = compacting = False
    timer_end = s.get("timer_end")
    # 2: member sleeping on its own timer (> 5 min away) on a running task
    if mine and timer_end and timer_end - now > TIMER_MIN and state in ("idle", "shell"):
        saved = (value(db, "saved") or {}).get(who)
        if not may_clear(saved, s, now, db, who):
            started = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act IN ('started', 'answer started')", mine["id"])[0]
            types(LATER_CMD, f"ask-later {who} {mine['id']} {int(started)}", mine["id"],
                  f"sleeps on a timer until {eng.hm(timer_end)}, use eng later", allow_shell=True)
    if can_type_ctx(m):
        limit, grp_limit = m.get("context"), group_idle_limit(cfg, who)
        ttl, ends = group_cache_ttl(cfg, who), cache_left(cfg, who, s, now)
        saved = (value(db, "saved") or {}).get(who)
        fitting = None if (has_task or state != "idle") else eng.pick(db, cfg, who)[0]
        ready = None if (fitting is None or idle < REMIND or m.get("send")) else fitting
        idle_ok, _ = idle_ok_state(db, cfg, now)
        ckey = f"compact {who} {int(s.get('cache_ends', 0))} {s.get('session', '')}"

        def clear_or_save(reason, force_save=False):
            rep_file = None if force_save else direct_clear_report(db, who, s, now)
            if rep_file:
                return _emit_clear(db, cfg, who, s, episode, f"no save, report is there ({reason})", True, tell, types)
            return types(SAVE, f"save {episode}", None, f"{reason} (save first)")

        bad_save = save_problem(db, who, saved, s, now)
        if bad_save:
            tell("NOW", f"save-bad {who} {int(saved['at'])}", who, None, f"cannot clear: {bad_save}")
            clearing = True
        elif may_clear(saved, s, now, db, who):
            clearing = _emit_clear(db, cfg, who, s, episode, f"after save: handoff saved {saved['file']}", False, tell, types)
        elif not m.get("state") and has_task and used >= WORTH and ends is not None and 0 < ends <= CACHE_ENDS:
            if not m.get("send") and not until_ended and not eng.col(db, "SELECT 1 FROM notice WHERE key = ? AND typed IS NOT NULL", ckey):
                compacting = types(COMPACT, ckey, has_task["id"], f"its cache ends in {mins(ends)} with {used // 1000}k context")
        elif not m.get("state") and not mine_u and limit and used >= limit and idle >= REMIND:
            clearing = clear_or_save(f"idle with {used // 1000}k context, its limit is {limit // 1000}k", force_save=bool(has_task))
        elif ready and used >= WORTH and not eng.continues_work(db, ready, who):
            clearing = clear_or_save(f"idle with {used // 1000}k context, task {ready['id']} is new work")
        elif not has_task and state == "idle" and fitting is None and used >= grp_limit:
            hold_why = keeps_context(db, cfg, who)
            if hold_why:
                if ends is not None and 0 < ends <= CACHE_ENDS:
                    clearing = clear_or_save(f"its cache ends in {mins(ends)} with {used // 1000}k context ({hold_why})", force_save=True)
            else:
                if who in idle_ok:
                    why_now = f"idle-ok, {used // 1000}k context"
                elif ttl is not None and ttl < IDLE_CLEAR:
                    why_now = f"cache {mins(ttl)}, {used // 1000}k context"
                elif ends is not None and 0 < ends <= CACHE_ENDS:
                    why_now = f"its cache ends in {mins(ends)} with {used // 1000}k context"
                elif idle >= IDLE_CLEAR:
                    why_now = f"idle {mins(idle)} with {used // 1000}k context"
                else:
                    why_now = None
                if why_now:
                    rep_file = direct_clear_report(db, who, s, now)
                    if rep_file:
                        clearing = _emit_clear(db, cfg, who, s, episode, f"no save, report is there ({why_now})", True, tell, types)
                    elif ends is None or ends > 0:
                        clearing = types(SAVE, f"save {episode}", None, f"{why_now} (save first)")
        elif not m.get("state") and not has_task and state == "shell" and used >= WORTH and ends is not None and 0 < ends <= CACHE_ENDS:
            clearing = types(SAVE, f"save {episode}", None, f"its cache ends in {mins(ends)} with {used // 1000}k context (save first)")
        if not m.get("state"):
            shuffled, name = value(db, "shuffled"), m["name"]
            if shuffled and "session" in s and s.get("name") != name:
                types(RENAME, f"rename {int(shuffled * 1000)} {who} {s['session']}", None,
                      f"its session is called {s.get('name') or 'nothing'}")
    for u in untils.values():
        if u["member"] != who or not u.get("ended"):
            continue
        ukey = f"{who} {u['task']} {u['id']}"
        base = os.path.basename(u["file"])
        if u["ended"] == "timeout":
            why_ended = f"wait on {base} timed out at {eng.hm(u['by'])}"
            tell("NOW", f"until-timeout {ukey}", who, u["task"], why_ended)
        else:
            why_ended = f"wait on {base} matched {u['matched']!r}"
        if m.get("send"):
            if state == "idle":
                if m.get("answer_send"):
                    types(NEXT, f"until {ukey}", u["task"], why_ended)
                else:
                    tell("NOW", f"until-no-send {ukey}", who, u["task"],
                         f"{why_ended}. It has no answer_send: tell it yourself")
        elif state in ("idle", "shell"):
            types(NEXT, f"until {ukey}", u["task"], why_ended, allow_shell=True)
    if state == "shell":
        if mine and not mine_u:
            waited = min(idle, now - mine["changed"])
            if mine["minutes"] and waited > mine["minutes"] * 60:
                handed = int(eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", mine["id"])[0])
                tell("NOW", f"shell-over {who} {mine['id']} {handed}", who, mine["id"],
                     f"waits for a command for {mins(waited)} (over {mine['minutes']} min) without eng until")
            elif waited >= STUCK:
                tell("LATER", f"shell {episode} {mine['id']}", who, mine["id"],
                     f"a command of its own runs for {mins(idle)}, and it does nothing else")
        if not mine and idle >= TELL and not external(m):    # a Claude Code member with only a leftover shell counts as free
            t = eng.pick(db, cfg, who)[0]
            if t:
                types(NEXT, f"next {episode} {t['id']}", t["id"],
                      f"no task for {mins(idle)}, a command of its own runs, this task fits", allow_shell=True)
        return
    if mine:
        if mine_u:
            return
        idle = min(idle, now - mine["changed"])         # it may have got the task just now
        handed = int(eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", mine["id"])[0])
        open_question = bool(db.execute(
            "SELECT 1 FROM task WHERE member = ? AND state = 'WAITS' AND hold = '' LIMIT 1", (who,)).fetchone())
        can_remind = not m.get("send") or bool(m.get("answer_send"))
        if (idle >= REMIND and can_remind and not open_question and not (clearing or compacting)
                and not (m.get("send") and answer_started(db, mine["id"], who))):
            types(NEXT, f"remind {episode} {mine['id']} {handed}", mine["id"], f"idle for {mins(idle)} with a task")
        if state == "idle" and m.get("send") and answer_started(db, mine["id"], who):
            key = f"{who} {mine['id']} {handed}"        # once per answer: no episode in it
            if m.get("answer_send"):
                types(NEXT, f"answer {key}", mine["id"], "its answer came and it is idle")
            else:
                tell("NOW", f"answered {key}", who, mine["id"],
                     "its answer came and it is idle. It has no answer_send: tell it yourself")
        if idle >= TELL and not never:
            tell("NOW", f"idle {episode} {mine['id']} {handed}", who, mine["id"],
                 f"idle for {mins(idle)} with a task, and no report")
    elif not (clearing or compacting):
        res_due = any(
            r.get("member") == who and (r.get("not_before") or 0) <= now
            for r in (value(db, "reservations") or {}).values()
        )
        if idle >= REMIND or res_due:
            t, _ = eng.pick(db, cfg, who)
            if t:
                types(NEXT, f"next {episode} {t['id']}", t["id"], f"idle for {mins(idle)}, this task fits")
            elif side_mine and idle >= REMIND and eng.col(
                db, "SELECT 1 FROM message WHERE member = ? AND text LIKE 'Your context was cleared%' LIMIT 1", who
            ):
                side_u = untils.get(str(side_mine["id"]))
                if not (side_u and not side_u.get("ended")):
                    handed = int(eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act = 'started'", side_mine["id"])[0])
                    open_question = bool(db.execute(
                        "SELECT 1 FROM task WHERE member = ? AND state = 'WAITS' AND hold = '' LIMIT 1", (who,)).fetchone())
                    can_remind = not m.get("send") or bool(m.get("answer_send"))
                    if can_remind and not open_question:
                        types(NEXT, f"remind {episode} {side_mine['id']} {handed}", side_mine["id"],
                              f"idle for {mins(idle)} with a task")


# --- jam detection: lockf queues, mostly-waiting members, short-turn spinning
def ps_secs(text):
    d, _, rest = text.rpartition("-")
    parts = [int(x) for x in rest.split(":")]
    return int(d or 0) * 86400 + sum(x * 60 ** i for i, x in enumerate(reversed(parts)))


def find_queues(cfg, min_age=QUEUE_WAIT):
    """lockf processes without a child of their own that match cfg['queues'] and waited >= min_age seconds."""
    patterns = [os.path.expanduser(p) for p in cfg.get("queues", [])]
    if not patterns:
        return []
    try:
        raw = subprocess.run(["ps", "-axo", "pid=,ppid=,etime=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = [line.split(None, 3) for line in raw.splitlines() if len(line.split(None, 3)) == 4]
    parents = {r[1] for r in rows}
    by_lock = {}
    for pid, _, age, cmd in rows:
        if pid in parents:
            continue
        tokens = cmd.split()
        if not tokens or os.path.basename(tokens[0]) != "lockf":
            continue
        lock = next((tok for tok in tokens[1:] if not tok.startswith("-")
                     and any(fnmatch.fnmatch(tok, pat) for pat in patterns)), None)
        if not lock:
            continue
        try:
            secs = ps_secs(age)
        except ValueError:
            continue
        if secs < min_age:
            continue
        entry = by_lock.setdefault(lock, dict(lock=lock, pids=[], longest=0))
        entry["pids"].append(int(pid))
        entry["longest"] = max(entry["longest"], secs)
    return list(by_lock.values())


def of_jams(db, cfg, states, seat, now):
    """Detects lockf queues, mostly-waiting members, and short-turn spinning. Returns LATER notices for the batch."""
    out = []
    queues = find_queues(cfg)
    active_locks = {q["lock"] for q in queues}
    # Drop stale queue items from pending batch if their queue is gone
    batch = list(value(db, "batch") or [])
    trimmed = [b for b in batch if not b["key"].startswith("queue ") or b["key"].split(" ", 2)[1] in active_locks]
    if len(trimmed) != len(batch):
        value(db, "batch", trimmed)
    pane_lock = {}
    if queues and seat:
        for q in queues:
            for pid in q["pids"]:
                at, _ = seat(pid)
                if at:
                    pane_lock[at] = q["lock"]
    # b. Member that mostly waits (16 of 20 minute-spaced observations while having a task)
    hist, untils = dict(value(db, "wait_hist") or {}), value(db, "untils") or {}
    last_sample = value(db, "wait_sample_at")
    sample = last_sample is None or not 0 <= now - last_sample < 60
    if sample:
        if last_sample is not None and now < last_sample:
            hist = {}
        value(db, "wait_sample_at", now)
    combined_locks = set()
    for who, s in states.items():
        m = cfg["members"][who]
        if m.get("out"):
            continue
        mine = eng.running(db, who)
        waiting_known = bool(
            mine and (
                untils.get(str(mine["id"]))
                or (mine["not_before"] and mine["not_before"] > now)
                or (s.get("timer_end") and s["timer_end"] > now)
            )
        )
        h = (hist.get(who) or []) + ([1 if (mine and not waiting_known and s["state"] != "busy") else 0] if sample else [])
        h = h[-WAIT_ROUNDS:]
        hist[who] = h
        if mine and len(h) == WAIT_ROUNDS and sum(h) >= WAIT_MOSTLY:
            lock = pane_lock.get(m.get("pane"))
            msg = f"mostly waits ({sum(h)}/{WAIT_ROUNDS} rounds) on task {mine['id']}"
            if lock:
                msg += f", in queue at {os.path.basename(lock)}"
            if m.get("waits_ok"):
                key = f"waits_ok {who} {mine['id']} {int(now // 3600)}"
                prev_waits = value(db, "jam_log_waits")
                waits_logged = dict(prev_waits) if isinstance(prev_waits, dict) else {}
                if waits_logged.get(who) != key:
                    waits_logged[who] = key
                    value(db, "jam_log_waits", waits_logged)
                    log(now, f"WAITS ok: {eng.called(cfg, who)} {msg}")
            else:
                if lock:
                    combined_locks.add(lock)
                out.append(notice("LATER", f"mostly_waits {who} {mine['id']} {int(now // 3600)}",
                                  who, mine["id"], msg, "lead"))
            # Offer a fitting READY side task (without machine conflict) to a mostly-waiting member
            side = eng.pick(db, cfg, who, side_only=True)[0]
            if side and s["state"] in ("idle", "shell"):
                allow_shell = s["state"] == "shell"
                if not never_type(db, who, s["state"], allow_shell=allow_shell, what=NEXT):
                    if not external(m) or m.get("send"):
                        out.append(notice("ACT", f"side {who} {side['id']} {int(now // 3600)}",
                                          who, side["id"],
                                          f"mostly waits on task {mine['id']}, side task {side['id']} fits", "", NEXT))
        # d. Short-turn spinning with large context
        if s.get("used", 0) >= WORTH and s.get("short_turns", 0) > SPIN_TURNS and s.get("all_short"):
            out.append(notice("LATER", f"spin {who} {int(now // 3600)}", who, mine and mine["id"],
                              f"{s['short_turns']} short turns (<{SPIN_TURN}s) in {mins(SPIN_WINDOW)} with {s['used'] // 1000}k context",
                              "lead"))
    value(db, "wait_hist", hist)
    if combined_locks:
        batch = [b for b in (value(db, "batch") or [])
                 if not (b["key"].startswith("queue ") and b["key"].split(" ", 2)[1] in combined_locks)]
        value(db, "batch", batch)
    # a. Lockf queues
    if queues:
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = 0.0
        cores = os.cpu_count() or 1
        for q in queues:
            if q["lock"] in combined_locks:
                continue
            summary = f"queue at {os.path.basename(q['lock'])}: {len(q['pids'])} waiting, longest {mins(q['longest'])}, load {load:.1f} of {cores} cores"
            if load >= cores / 2:
                key = f"queue_ok {q['lock']} {int(now // 3600)}"
                prev_q = value(db, "jam_log_queue")
                q_logged = dict(prev_q) if isinstance(prev_q, dict) else {}
                if q_logged.get(q["lock"]) != key:
                    q_logged[q["lock"]] = key
                    value(db, "jam_log_queue", q_logged)
                    log(now, f"QUEUE ok: {summary}")
            else:
                out.append(notice("LATER", f"queue {q['lock']} {int(now // 3600)}", None, None,
                                  f"{summary}; low load, can open a second lane", "lead"))
    return out


# --- consolidated check-in for the lead
def coming_free_soon(db, cfg, who, now):
    """Reason why a task or look will become free for who within UNBLOCK_SOON, or None."""
    me = cfg["members"][who]
    mine = {who, me["group"]}
    for t in db.execute("SELECT * FROM task WHERE state = 'READY' ORDER BY id").fetchall():
        if eng.misfit(db, cfg, t, who) is not None:
            continue
        if t["not_before"] and t["not_before"] > now + UNBLOCK_SOON:
            continue
        deps = [eng.get(db, n) for n in eng.col(db, "SELECT after FROM needs WHERE task = ?", t["id"])]
        open_deps = [d for d in deps if d["state"] != "DONE"]
        if open_deps and not all(d["state"] == "RUNNING" and d["due"] and now < d["due"] <= now + UNBLOCK_SOON for d in open_deps):
            continue
        if t["not_before"] and now < t["not_before"] <= now + UNBLOCK_SOON:
            return f"task {t['id']} opens at {eng.hm(t['not_before'])}"
        if open_deps:
            first = min(open_deps, key=lambda d: d["due"])
            return f"task {first['id']} due in {mins(first['due'] - now)}"
    for w in db.execute("SELECT * FROM task WHERE state = 'RUNNING' AND needs_look = 1 AND due > ? AND due <= ? ORDER BY due",
                        (now, now + UNBLOCK_SOON)).fetchall():
        if w["member"] == who or eng.col(db, "SELECT 1 FROM worked_on WHERE task = ? AND member = ?", w["id"], who):
            continue
        look_by = eng.names(db, w["id"], "look_by")
        if (not look_by or mine & set(look_by)) and ((w["look_level"] or w["level"]) in me["levels"] or who in look_by):
            return f"look on task {w['id']} due in {mins(w['due'] - now)}"
    return None


def free_timings(cfg):
    """(first_notice_seconds, repeat_seconds) for free members, from config or defaults."""
    lim = cfg.get("limits", {})
    wait = lim["free_wait_minutes"] * 60 if "free_wait_minutes" in lim else FREE_WAIT
    again = lim["free_again_minutes"] * 60 if "free_again_minutes" in lim else FREE_AGAIN
    return wait, again


def idle_ok_state(db, cfg, now):
    """Returns (active_dict, expired_set). Drops expired marks from idle_ok and keeps them pending until told or busy."""
    raw = value(db, "idle_ok") or {}
    active = {w: v for w, v in raw.items() if w in cfg["members"] and v.get("until", 0) > now}
    just_expired = {w for w, v in raw.items() if w in cfg["members"] and v.get("until", 0) <= now}
    if active != raw:
        value(db, "idle_ok", active)
    prev = value(db, "idle_ok_expired") or []
    pending = (set(prev) | just_expired) & set(cfg["members"]) - set(active)
    if sorted(pending) != prev:
        value(db, "idle_ok_expired", sorted(pending))
    return active, pending


def clear_idle_ok(db, who):
    """Ends an idle-ok mark (manual --off or member took a task)."""
    raw = dict(value(db, "idle_ok") or {})
    if raw.pop(who, None) is not None:
        value(db, "idle_ok", raw)
    prev = value(db, "idle_ok_expired") or []
    if who in prev:
        value(db, "idle_ok_expired", [w for w in prev if w != who])


def machine_holds_state(db, cfg, now=None):
    """Returns (active_dict, expired_dict) for lead machine holds. Moves expired holds to pending for one know line."""
    now = time.time() if now is None else now
    known = set(cfg.get("machines", {}))
    raw = value(db, "machine_holds") or {}
    active, just_expired = {}, {}
    for m, v in raw.items():
        if m not in known:
            continue
        if v.get("until", 0) > now:
            active[m] = v
        else:
            just_expired[m] = v
    if active != raw:
        value(db, "machine_holds", active)
    prev = value(db, "machine_holds_expired") or {}
    pending = {m: v for m, v in prev.items() if m in known and m not in active}
    pending.update(just_expired)
    if pending != prev:
        value(db, "machine_holds_expired", pending)
    return active, pending


def clear_machine_hold(db, machine):
    """Ends a lead machine hold manually (--off) without emitting an expiry notice."""
    raw = dict(value(db, "machine_holds") or {})
    if raw.pop(machine, None) is not None:
        value(db, "machine_holds", raw)
    expired = dict(value(db, "machine_holds_expired") or {})
    if expired.pop(machine, None) is not None:
        value(db, "machine_holds_expired", expired)


def of_machine_holds(db, cfg, now, tell):
    """Emits one LATER (know) line for each lead machine hold that reached its end time."""
    _, expired = machine_holds_state(db, cfg, now)
    if not expired:
        return
    for m, v in sorted(expired.items()):
        tell("LATER", f"hold-ended {m} {int(v['until'])}", None, None,
             f"hold on {m} ended at {eng.hm(v['until'])} ({v['why']})")
        eng.note(db, "eng", None, f"hold on {m} ended ({v['why']})")
    value(db, "machine_holds_expired", {})


def _drop_busy_batch(db, drop_pairs):
    """Drops pending LATER check-busy batch items matching (check_name, machine)."""
    if not drop_pairs:
        return
    batch = list(value(db, "batch") or [])

    def match(b):
        if b.get("mark") == "NOW" or not b.get("key", "").startswith("check-busy "):
            return False
        rest = b["key"][len("check-busy "):]
        for cname, rname in drop_pairs:
            if rest.startswith(f"{cname} ") and rest.endswith(f" {rname}"):
                mid = rest[len(cname) + 1:len(rest) - len(rname) - 1]
                if mid.isdigit():
                    return True
        return False

    trimmed = [b for b in batch if not match(b)]
    if len(trimmed) != len(batch):
        value(db, "batch", trimmed)


def drop_busy_notices(db, machine):
    """Clears remembered busy-notice state and pending LATER busy notices for a held machine."""
    saved = value(db, "checks") or {}
    _drop_busy_batch(db, {(cn, machine) for cn in saved})
    changed = False
    for st in saved.values():
        if isinstance(st, dict) and isinstance(st.get("busy_seen"), dict) and machine in st["busy_seen"]:
            st["busy_seen"].pop(machine, None)
            changed = True
    if changed:
        value(db, "checks", saved)


def away_line(cfg, idle_ok):
    """One summary line listing members marked idle-ok (since, until, why) and members that are out, or None."""
    parts = [f"{eng.called(cfg, w)} idle-ok since {eng.hm(v['since'])} until {eng.hm(v['until'])} ({v['why']})"
             for w, v in sorted(idle_ok.items()) if w in cfg["members"]]
    parts += [f"{eng.called(cfg, w)} out ({m['out']})"
              for w, m in cfg["members"].items() if m.get("out")]
    return ("idle-ok/out: " + "; ".join(parts)) if parts else None


def busy_with_work(db, who):
    """True when member runs a task, holds a machine on a running task, or has an active eng until wait."""
    if eng.running(db, who) or eng.side_running(db, who):
        return True
    if any(u["member"] == who and not u.get("ended") for u in (value(db, "untils") or {}).values()):
        return True
    return MachineRepo(db).running(who)


def waits_for_task(db, t):
    """True when task t waits on an unfinished dependency or an open look on an --after dependency."""
    looks_at = eng.col(db, "SELECT other FROM task_looks_at WHERE task = ?", t["id"])
    for n in eng.col(db, "SELECT after FROM needs WHERE task = ?", t["id"]):
        if eng.get(db, n)["state"] != "DONE":
            return True
        if n not in looks_at and eng.col(
            db, f"SELECT 1 FROM task JOIN task_looks_at ON task = id WHERE other = ? AND {eng.OPEN} LIMIT 1", n
        ):
            return True
    return False


def deferred_tasks_summary(db, now):
    """Short summary like '27 on hold, 3 later' for open tasks on hold, before not_before, or waiting on another task."""
    on_hold = later = 0
    for t in db.execute("SELECT * FROM task WHERE state IN ('WAITS', 'READY')").fetchall():
        if t["hold"]:
            on_hold += 1
        elif (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            later += 1
    parts = []
    if on_hold:
        parts.append(f"{on_hold} on hold")
    if later:
        parts.append(f"{later} later")
    return ", ".join(parts)


def actionable_tasks(db, cfg, members, now=None):
    """Open unheld tasks not before their time and not waiting on another task that a member in members could
    start now or after one lead act (--only, level, or answering WAITS).
    Returns [(task, matching_members, why)] ordered by priority, id."""
    if not members:
        return []
    now = time.time() if now is None else now
    out = []
    seen = "SELECT 1 FROM worked_on JOIN task_looks_at ON {} = worked_on.task WHERE {} = ? AND member = ?"
    for t in db.execute("SELECT * FROM task WHERE state IN ('WAITS', 'READY') ORDER BY priority, id").fetchall():
        if t["hold"]:
            continue
        if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            continue
        only = eng.names(db, t["id"], "only")
        never = set(eng.names(db, t["id"], "never"))
        level_only = t["state"] == "READY" and not only and not t["member"]
        fit = []
        for w in members:
            m = cfg["members"][w]
            mine = {w, m["group"]}
            if mine & never:
                continue
            if eng.col(db, seen.format("other", "task_looks_at.task"), t["id"], w):
                continue
            if eng.col(db, seen.format("task_looks_at.task", "other"), t["id"], w):
                continue
            if level_only:
                if t["level"] in m["levels"]:
                    continue
            else:
                if t["level"] not in m["levels"]:
                    continue
                if t["state"] == "READY" and only and (mine & set(only)):
                    continue
                if t["state"] == "READY" and not only and t["member"] == w:
                    continue
            fit.append(w)
        if not fit:
            continue
        if t["state"] == "WAITS":
            why = f"WAITS: {t['note']}" if t["note"] else "WAITS for answer"
        elif level_only:
            blk = eng.blocked(db, cfg, t)
            why = f"level {t['level']}" + (f", {blk}" if blk else "")
        elif only:
            who_s = ", ".join(eng.called(cfg, w) for w in only)
            blk = eng.blocked(db, cfg, t)
            why = f"only {who_s}" + (f", {blk}" if blk else "")
        else:
            blk = eng.blocked(db, cfg, t)
            why = f"belongs to {eng.called(cfg, t['member'])}" + (f", {blk}" if blk else "")
        out.append((t, fit, why))
    return out


def member_free_within(db, states, who, now, horizon=ONLY_SOON, cfg=None):
    """True when who is free now or its running task is due within horizon seconds."""
    s = states.get(who)
    mine = eng.running(db, who)
    if mine:
        return bool(mine["due"] and now < mine["due"] <= now + horizon)
    if busy_with_work(db, who):
        return False
    until = eng.rest_until(db, cfg or eng.team(), who, now)
    if until and until > now + horizon:
        return False
    if db.execute(
        "SELECT 1 FROM task WHERE member = ? AND state IN ('WAITS','RED') "
        f"AND NOT (state = 'RED' AND {eng.LOOK}) LIMIT 1", (who,)
    ).fetchone():
        return False
    return s is None or s["state"] in ("idle", "shell")


def of_idle_ok_tasks(db, cfg, states, now):
    """Ride-along lines for free idle-ok members about actionable tasks whose --only members are not free
    and will not get free within ONLY_SOON. Never NOW and never triggers a notice by itself."""
    idle_ok, _ = idle_ok_state(db, cfg, now)
    free_ok = [w for w in idle_ok
               if w in states and not cfg["members"][w].get("out") and not eng.rest_until(db, cfg, w, now)
               and states[w]["state"] in ("idle", "shell") and not busy_with_work(db, w)]
    if not free_ok:
        return []
    lines = []
    for t, fit, why in actionable_tasks(db, cfg, free_ok, now):
        only = eng.names(db, t["id"], "only")
        if only:
            only_members = [
                w for w, m in cfg["members"].items()
                if not m.get("out") and {w, m["group"]} & set(only)
                and eng.misfit(db, cfg, t, w) is None
            ]
            if any(member_free_within(db, states, w, now) for w in only_members):
                continue
        elif t["state"] == "READY" and t["member"]:
            if not cfg["members"].get(t["member"], {}).get("out") and member_free_within(db, states, t["member"], now):
                continue
        elif t["state"] == "READY":
            fits_level = [
                w for w, m in cfg["members"].items()
                if not m.get("out") and w not in idle_ok and eng.misfit(db, cfg, t, w) is None
            ]
            if any(member_free_within(db, states, w, now) for w in fits_level):
                continue
        names = ", ".join(eng.called(cfg, w) for w in fit)
        lines.append(f"idle-ok {names} could do task {t['id']} (P{t['priority']}, {t['level']}): {t['title'][:50]} ({why})")
    return lines


def free_members_info(db, cfg, states, now):
    """(free members only the lead can help, [(who, reason)] skipped because work comes free soon)."""
    idle_ok, _ = idle_ok_state(db, cfg, now)
    free, skipped = [], []
    for who, s in states.items():
        m = cfg["members"][who]
        if m.get("out") or who in idle_ok or eng.rest_until(db, cfg, who, now) or s["state"] not in ("idle", "shell") or busy_with_work(db, who):
            continue
        t, why = eng.pick(db, cfg, who)
        allow_shell = s["state"] == "shell" and not external(m) and now - s["since"] >= TELL
        if t and not never_type(db, who, s["state"], allow_shell=allow_shell, what=NEXT):
            continue
        if s["state"] == "shell" and t and not external(m) and now - s["since"] < TELL:
            skipped.append((who, f"task {t['id']} fits after shell wait"))
            continue
        soon = coming_free_soon(db, cfg, who, now)
        if soon:
            skipped.append((who, soon))
            continue
        waits = db.execute(
            "SELECT * FROM task WHERE member = ? AND state IN ('WAITS','RED') "
            f"AND NOT (state = 'RED' AND {eng.LOOK}) ORDER BY hold = '', id",
            (who,)).fetchone()
        if waits:
            if waits["hold"]:
                continue
            reason = f"waits for task {waits['id']}"
        elif s["state"] == "shell" and not allow_shell:
            reason = "shell"
        elif not why:
            reason = "no READY tasks"
        else:
            reason = no_fit(db, cfg, why, who)
        free.append(dict(who=who, idle=now - s["since"], state=s["state"], levels=m["levels"], why=reason))
    return free, skipped


def option_fits(db, cfg, task, who, *, ignore_only=False):
    """A suggestion must meet the member's level and all non-relaxed task rules."""
    member = cfg["members"].get(who)
    return bool(member and task["level"] in member["levels"]
                and eng.misfit(db, cfg, task, who, ignore_only=ignore_only) is None)


def no_fit(db, cfg, why, who=None):
    """The short reason from the long ones that eng.pick gives, why no READY task fits a member."""
    joined = " ".join(why)
    if "rests until " in joined:
        return next((w.strip().split(": ", 1)[1] for w in why if "rests until " in w), "resting")
    if "left for " in joined:
        return next((w.strip().split(": ", 1)[1] for w in why if "left for " in w), "left for another")
    if "reserved for " in joined:
        return next((w.strip().split(": ", 1)[1] for w in why if "reserved for " in w), "reserved")
    if "needs seniority " in joined:
        return next(w.strip().split(": ", 1)[1] for w in why if "needs seniority " in w)
    level_fallback = None
    for line in why:
        no, _, reason = line.strip().partition(": ")
        owned = reason.startswith("it belongs to ")
        if not owned and reason != "it is for somebody else":
            continue
        t = eng.get(db, int(no))
        mismatch = False
        if who is not None:
            problem = eng.misfit(db, cfg, dict(t, member=None), who, ignore_only=True)
            if problem and not problem.startswith("its level is "):
                continue
            mismatch = bool(problem)
        if owned:
            members = [t["member"]] if option_fits(db, cfg, t, t["member"]) else []
        else:
            only = eng.names(db, t["id"], "only")
            if not only:
                continue
            members = [w for w in cfg["members"] if option_fits(db, cfg, t, w)]
        title = " ".join(terminal_text(t["title"]).split())[:60]
        names = ", ".join(eng.called(cfg, w) for w in members)
        detail = f"--only task {no} ({title}) " + (f"waits for {names}" if names else "has no eligible member")
        if mismatch:
            level_fallback = level_fallback or detail
        else:
            return detail
    if level_fallback:
        return level_fallback
    if "its level is" in joined:
        return "level"
    if "waits for task" in joined:
        return next((w.strip().split(": ", 1)[1] for w in why if "waits for task" in w), "waits")
    return f"{len(why)} READY don't fit"


def plain(db, cfg, who, s, now=None):
    return member_status(db, cfg, who, s, now)[0]


def member_status(db, cfg, who, s, now=None):
    """A member's status in plain words and the timestamp to display beside it."""
    m = cfg["members"][who]
    if m.get("out"):
        return f"out: {m['out']}", None
    mine = eng.running(db, who) or eng.side_running(db, who)
    task = f" on task {mine['id']}" if mine else ""
    state = s["state"] if s else None
    at = s.get("since") if s else None
    since = eng.hm(at) or "?"
    if state == "busy":
        return "works" + task, at
    if state == "waiting":
        return f"waits for an open dialog, since {since}", at
    if state not in (None, "idle", "shell"):
        return f"waits, its window shows {state}, since {since}", at
    asks = db.execute("SELECT * FROM task WHERE member = ? AND state IN ('WAITS','RED') AND hold = '' "
                      f"AND NOT (state = 'RED' AND {eng.LOOK}) ORDER BY id", (who,)).fetchone()
    if asks and not (mine and mine["state"] == "RUNNING"):
        return f"waits for the lead's answer on task {asks['id']}, since {eng.hm(asks['changed'])}", at
    stopped = db.execute("SELECT * FROM task WHERE member = ? AND hold <> '' ORDER BY id", (who,)).fetchone()
    if stopped:
        return f"waits, task {stopped['id']} is stopped: {stopped['hold']}, since {eng.hm(stopped['changed'])}", at
    if mine and state in ("idle", "shell"):
        u = (value(db, "untils") or {}).get(str(mine["id"]))
        if u and not u.get("ended"):
            return f"waits for {os.path.basename(u['file'])} until {eng.hm(u['by'])}, task {mine['id']}", at
    if mine and state == "shell":
        return f"waits for a command of its own, task {mine['id']}, since {since}", at
    now_ts = time.time() if now is None else now
    if mine and state == "idle":
        starts = eng.col(db, "SELECT at FROM log WHERE task = ? AND who = ? AND act = 'started' ORDER BY id DESC LIMIT 1",
                         mine["id"], who)
        start = starts[0] if starts else mine["changed"]
        at = max(at, start) if at is not None else start
        if now_ts - at < REMIND:
            return f"works{task}, since {eng.hm(at)}", at
        return f"waits, idle with task {mine['id']}, since {eng.hm(at)}", at
    if mine:
        return "works" + task, at
    t, why = eng.pick(db, cfg, who)
    until = eng.rest_until(db, cfg, who, now_ts)
    if until:
        if t:
            return f"rests until {eng.hm(until)}, task {t['id']} fits and is not handed out yet", at
        return f"rests until {eng.hm(until)}", at
    head = f"free since {since}, "
    active, _ = idle_ok_state(db, cfg, now_ts)
    q = active.get(who)
    q_note = f" (idle-ok since {eng.hm(q['since'])} until {eng.hm(q['until'])}: {q['why']})" if q else ""
    if t:
        return head + f"task {t['id']} fits and is not handed out yet" + q_note, at
    return head + (f"no task fits: {no_fit(db, cfg, why, who)}" if why else "no task is READY") + q_note, at


def unblock_hint(db, cfg, free_list):
    """What single lead action would unblock most work, or None."""
    rows = db.execute(f"""SELECT after, count(*) AS c FROM needs JOIN task ON task = id
                          WHERE {eng.OPEN} GROUP BY after ORDER BY c DESC, after""").fetchall()
    for r in rows:
        t = eng.get(db, r["after"])
        if t["state"] in ("WAITS", "RED"):                  # only a task that waits for the lead: a running one can't be sped up
            return f"unblock task {t['id']} ({r['c']} wait)"
    if free_list:
        levels = cfg["levels"]
        low = min((lvl for f in free_list for lvl in f["levels"]), key=lambda x: levels.index(x))
        return f"add a task of level {low}"
    return None


def assignable_ready_count(db, cfg):
    """Number of unblocked READY tasks that fit at least one active (non-out) member."""
    ready = 0
    for t in db.execute("SELECT * FROM task WHERE state = 'READY'").fetchall():
        if eng.blocked(db, cfg, t) is None and any(
                not m.get("out") and eng.misfit(db, cfg, t, w) is None for w, m in cfg["members"].items()):
            ready += 1
    return ready


def thin_list_info(db, cfg, states, now=None):
    """(assignable READY count, free member count) when READY < free, else None."""
    now_ts = time.time() if now is None else now
    idle_ok, _ = idle_ok_state(db, cfg, now_ts)
    free_count = sum(1 for who, s in states.items()
                     if not cfg["members"][who].get("out") and who not in idle_ok
                     and not eng.rest_until(db, cfg, who, now_ts)
                     and s["state"] in ("idle", "shell") and not busy_with_work(db, who))
    if not free_count:
        return None
    ready = assignable_ready_count(db, cfg)
    return (ready, free_count) if ready < free_count else None


def free_lacks_decision(db, cfg, states, free_cands, now, free_again):
    """Members in free_cands who could work right now and only lack a lead decision (unheld WAITS/RED not just
    alerted, or unblocked P1 task whose eligible members are not free within ONLY_SOON)."""
    if not free_cands:
        return []
    who_list = [f["who"] for f in free_cands]
    found = set()
    # 1. Free member owns (or can take) an unheld WAITS or non-look RED task not already alerted within free_again.
    for t in db.execute(
        f"SELECT * FROM task WHERE state IN ('WAITS', 'RED') AND hold = '' AND NOT (state = 'RED' AND {eng.LOOK}) ORDER BY priority, id"
    ).fetchall():
        if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            continue
        last_rep = db.execute("SELECT state, at, line FROM report WHERE task = ? ORDER BY id DESC LIMIT 1", (t["id"],)).fetchone()
        if last_rep and now - last_rep["at"] < free_again:
            if last_rep["state"] == "QUESTION" and not wait_time(last_rep["line"] or ""):
                continue
            if last_rep["state"] == "RED" and t["priority"] == 1:
                continue
        for w in who_list:
            if t["member"] == w or (t["member"] is None and eng.misfit(db, cfg, t, w) is None):
                found.add(w)
    # 2. Unblocked P1 READY task that a free member could take after one lead decision, when no eligible member is free soon.
    for t, fit, _ in actionable_tasks(db, cfg, who_list, now):
        if t["state"] != "READY" or t["priority"] != 1 or eng.blocked(db, cfg, t) is not None:
            continue
        only = eng.names(db, t["id"], "only")
        if only:
            elig = [w for w, m in cfg["members"].items() if not m.get("out") and {w, m["group"]} & set(only) and eng.misfit(db, cfg, t, w) is None]
            if any(member_free_within(db, states, w, now) for w in elig):
                continue
        elif t["member"]:
            if not cfg["members"].get(t["member"], {}).get("out") and member_free_within(db, states, t["member"], now):
                continue
        else:
            elig = [w for w, m in cfg["members"].items() if not m.get("out") and eng.misfit(db, cfg, t, w) is None]
            if any(member_free_within(db, states, w, now) for w in elig):
                continue
        found.update(fit)
    return [w for w in who_list if w in found]


def collect_batch(db, notices, now):
    """Splits ACT notices from lead notices; stores new lead notices in the pending batch. Returns ACT notices."""
    acts, batch, seen = [], list(value(db, "batch") or []), set(value(db, "seen") or ())
    existing = set(eng.col(db, "SELECT key FROM notice"))
    changed = False
    for n in notices:
        if n["types"]:
            acts.append(n)
            continue
        if n["key"] in seen or n["key"] in existing:
            continue
        seen.add(n["key"])
        batch.append(dict(at=now, mark=n["mark"], key=n["key"], member=n["member"],
                          task=n["task"], text=n["text"], helper=n["helper"]))
        log(now, line_of(n))
        changed = True
    if changed:
        value(db, "batch", batch)
        value(db, "seen", sorted(seen))
    return acts


def decide_notify(db, cfg, states, now):
    """One decision function: can the lead change something NOW that eng can't do itself, or is a 30m summary due?"""
    batch = list(value(db, "batch") or [])
    urgent = [b for b in batch if b["mark"] == "NOW"]
    collected = [b for b in batch if b["mark"] != "NOW"]
    free_wait, free_again = free_timings(cfg)
    idle_ok, expired = idle_ok_state(db, cfg, now)
    free_list, free_skipped = free_members_info(db, cfg, states, now)
    thin = thin_list_info(db, cfg, states, now)
    free_ids = {f["who"] for f in free_list}
    # Drop expired idle-ok marks for members that are no longer free.
    still_expired = expired & free_ids
    if sorted(still_expired) != sorted(expired):
        value(db, "idle_ok_expired", sorted(still_expired))
    p1_waits = []
    for b in collected:
        if b["task"] and b["text"].startswith(("DONE:", "GO:", "RED:", "NO GO:")):
            p1 = eng.col(
                db,
                "SELECT id FROM task JOIN task_after ON task = id WHERE after = ? AND priority = 1 "
                "AND state IN ('READY','WAITS','RED')",
                b["task"],
            )
            if p1:
                p1_waits.append((b, p1, now - b["at"]))
    raw_free_told = value(db, "free_told") or {}
    free_told = {}
    for w, at in raw_free_told.items():
        if w in free_ids:
            free_told[w] = at
        elif w in cfg["members"] and not busy_with_work(db, w):
            ctx_at = eng.col(
                db,
                "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types IN (?, ?)",
                w, SAVE, CLEAR,
            )[0]
            if ctx_at and now - ctx_at <= SETTLE:
                free_told[w] = at
    fresh = [f for f in free_list if f["who"] in still_expired or now - free_told.get(f["who"], -free_again) >= free_again]
    fresh_ids = {f["who"] for f in fresh}
    free_long = [f for f in free_list if f["idle"] >= free_wait or f["who"] in still_expired]
    active_members = [w for w, m in cfg["members"].items() if not m.get("out")]
    ready_count = assignable_ready_count(db, cfg)
    half_team_free = (
        bool(active_members)
        and len(free_long) * 2 >= len(active_members)
        and any(f["who"] in fresh_ids for f in free_long)
        and ready_count == 0
        and not in_quiet_time(cfg, now)
    )
    thin_queue = (
        bool(thin)
        and bool(free_long)
        and any(f["who"] in fresh_ids for f in free_long)
        and not in_quiet_time(cfg, now)
    )
    decision_free = free_lacks_decision(db, cfg, states, [f for f in free_long if f["who"] in fresh_ids], now, free_again)
    free_urgent = half_team_free or thin_queue or bool(decision_free)
    prev_last = value(db, "checkin_last") or {}
    prev_free = set((prev_last.get("free") or {}).keys())
    new_free = [f for f in free_long if f["who"] not in prev_free]
    free_out = sorted(free_list if free_urgent else free_long, key=lambda f: (-f["idle"], f["who"]))
    cur_free = {f["who"]: f["idle"] for f in free_out}
    cur_ready = eng.col(db, "SELECT id FROM task WHERE state = 'READY' ORDER BY id")
    cur_done = eng.col(db, "SELECT id FROM task WHERE state = 'DONE' ORDER BY id")
    snapshot = dict(at=now, free=cur_free, ready=cur_ready, done=cur_done)
    if free_told != (value(db, "free_told") or {}):
        value(db, "free_told", free_told)                   # a member that was not free for a round is new again
    ages = [now - b["at"] for b in batch] + [f["idle"] for f in free_out]
    oldest = max(ages) if ages else 0
    count = len(batch) + len(free_out) + (1 if (thin and free_urgent) else 0)
    expired_told = [f["who"] for f in free_out if f["who"] in still_expired]
    base = dict(notify=False, reason=None, skip_reason=None, wait_key=None, urgent=urgent,
                collected=collected, free=free_out, free_urgent=free_urgent, told=free_told,
                idle_ok=idle_ok, expired_told=expired_told,
                idle_ok_tasks=of_idle_ok_tasks(db, cfg, states, now),
                thin=thin, oldest=oldest, count=count, snapshot=snapshot)
    if urgent:
        return {**base, "notify": True, "reason": urgent[0]["text"]}
    old_p1 = [x for x in p1_waits if x[2] >= P1_WAIT]
    oldest_collected = max((now - b["at"] for b in collected), default=0)
    oldest_new_free = max((f["idle"] for f in new_free), default=0)
    oldest_change = max(oldest_collected, oldest_new_free)
    last_at = prev_last.get("at", 0)
    since_last = (now - last_at) if last_at else oldest_change
    summary_wait = min(oldest_change, since_last)
    has_change = bool(collected) or bool(new_free)
    trigger = None
    if half_team_free:
        names = ", ".join(eng.called(cfg, f["who"]) for f in free_out)
        trigger = f"half team free ({len(free_long)}/{len(active_members)}, nothing READY: {names})"
    elif decision_free:
        names = ", ".join(eng.called(cfg, w) for w in decision_free)
        trigger = f"free member lacks decision ({names})"
    elif thin_queue:
        names = ", ".join(eng.called(cfg, f["who"]) for f in free_out)
        trigger = f"fewer READY tasks ({thin[0]}) than free members ({thin[1]}): {names}"
    elif old_p1:
        trigger = f"priority 1 task {old_p1[0][1][0]} waits for result ({mins(old_p1[0][2])})"
    elif has_change and summary_wait >= LATER:
        trigger = f"summary ({mins(summary_wait)} since change)"
    if not trigger:
        if free_skipped:
            skip = f"{eng.called(cfg, free_skipped[0][0])} has {free_skipped[0][1]}"
        elif has_change:
            skip = f"collecting ({len(collected)} items, {len(new_free)} new free, oldest {mins(oldest_change)})"
        elif free_list:
            skip = f"free member {eng.called(cfg, free_list[0]['who'])} (summary only)"
        else:
            skip = None
        return {**base, "skip_reason": skip}
    leads = cfg["meta"]["lead"]
    q = ",".join("?" * len(leads))
    last_lead = eng.col(db, f"SELECT max(at) FROM log WHERE who IN ({q}) AND (act = 'added' OR act LIKE 'edited:%') AND at > ?",
                        *leads, now - LEAD_QUIET)[0]
    if last_lead:
        return {**base, "skip_reason": f"lead changed tasks {mins(now - last_lead)} ago"}
    soon = db.execute("SELECT id, due FROM task WHERE state = 'RUNNING' AND due > ? AND due <= ? ORDER BY due",
                      (now, now + SOON)).fetchone()
    waited = value(db, "checkin_waited") or {}
    if soon and f"{soon['id']}:{int(soon['due'])}" not in waited:
        key = f"{soon['id']}:{int(soon['due'])}"
        return {**base, "skip_reason": f"task {soon['id']} due in {mins(soon['due'] - now)}, waiting once", "wait_key": key}
    return {**base, "notify": True, "reason": trigger}


def format_checkin(db, cfg, d, now):
    """One consolidated notice, at most CHECKIN_LINES short lines, grouped: decide, give work, know, idle-ok/out, self."""
    def item_line(b):
        who = eng.called(cfg, b["member"]) if b["member"] else ""
        task = f"task {b['task']}:" if b["task"] else ""
        return " ".join(x for x in (who, task, b["text"]) if x)

    decide = [item_line(b) for b in d["urgent"]] + [item_line(b) for b in d["collected"] if b["text"].startswith(("RED:", "RED ("))]
    give = []
    if d["free"] and d.get("free_urgent"):
        give = [f"{eng.called(cfg, f['who'])} free {mins(f['idle'])} ({f['why']}, levels: {', '.join(f['levels'])})"
                for f in d["free"]]
        for t, _, why in actionable_tasks(db, cfg, [f["who"] for f in d["free"]], now)[:5]:
            give.append(f"task {t['id']} (P{t['priority']}, {t['level']}): {t['title'][:50]} ({why})")
        deferred = deferred_tasks_summary(db, now)
        if deferred:
            give.append(deferred)
        hint = unblock_hint(db, cfg, d["free"])
        if hint:
            give.append(hint)
        if d["thin"]:
            give.append(f"thin list: {d['thin'][0]} READY for {d['thin'][1]} free")
    elif d["free"]:
        summary = ", ".join(f"{eng.called(cfg, f['who'])} ({mins(f['idle'])}, {f['why']})" for f in d["free"])
        give.append(f"free: {summary}")
    for hint_line in d.get("idle_ok_tasks", [])[:3]:
        give.append(hint_line)
    know = [item_line(b) for b in d["collected"] if not b["text"].startswith(("RED:", "RED ("))]
    since = (value(db, "checkin_last") or {}).get("at", 0)
    done_self = db.execute("SELECT types, count(*) FROM notice WHERE typed > ? AND types IS NOT NULL GROUP BY types ORDER BY types",
                           (since,)).fetchall()
    total_self = sum(r[1] for r in done_self)
    parts = ", ".join(f"{r[1]} {r[0]}" for r in done_self)
    self_line = f"self: eng did {total_self} acts" + (f" ({parts})" if parts else "")
    away = away_line(cfg, d.get("idle_ok", {}))
    tail = ([away] if away else []) + [self_line]
    lines = []
    for head, group in (("decide", decide), ("give work", give), ("know", know)):
        for i, text in enumerate(group):
            lines.append(f"{head}: {text}" if i == 0 else f"  {text}")
    if len(lines) + len(tail) > CHECKIN_LINES:
        keep_n = max(1, CHECKIN_LINES - len(tail) - 1)
        more = len(lines) - keep_n
        lines = lines[:keep_n] + [f"... and {more} more in loop.log"]
    lines.extend(tail)
    return "\n".join(lines)


def checkin(db, cfg, states, now):
    """Applies decide_notify: logs skips once, or emits one consolidated check-in notice and logs the batch."""
    d = decide_notify(db, cfg, states, now)
    if not d["notify"]:
        if d["wait_key"]:
            waited = dict(value(db, "checkin_waited") or {})
            waited[d["wait_key"]] = now
            value(db, "checkin_waited", waited)
        if d["skip_reason"] and value(db, "checkin_skip") != d["skip_reason"]:
            value(db, "checkin_skip", d["skip_reason"])
            log(now, f"SKIP checkin: {d['skip_reason']}")
        return None, d
    text = format_checkin(db, cfg, d, now)
    seq = (value(db, "checkin_seq") or 0) + 1
    value(db, "checkin_seq", seq)
    value(db, "batch", [])
    value(db, "free_told", {**d["told"], **{f["who"]: now for f in d["free"]}})
    if d.get("expired_told"):
        rem = [w for w in (value(db, "idle_ok_expired") or []) if w not in d["expired_told"]]
        value(db, "idle_ok_expired", rem)
    value(db, "checkin_skip", "")
    value(db, "checkin_last", d["snapshot"])
    log(now, f"BATCH {d['count']} items, oldest {mins(d['oldest'])}, reason: {d['reason']}")
    return notice("NOW", f"checkin {seq}", None, None, text, "lead"), d


def log_round(db, cfg, states, acts_found, d, out, now):
    """Writes one short line per round to rounds.log and keeps the last ROUNDS_KEEP lines."""
    free_who, work, wait = [], 0, 0
    for who, s in states.items():
        if cfg["members"][who].get("out"):
            continue
        mine = eng.running(db, who)
        if s["state"] == "busy":
            work += 1
        elif mine or s["state"] == "waiting":
            wait += 1
        elif s["state"] in ("idle", "shell") and not eng.rest_until(db, cfg, who, now):
            free_who.append(who)
    unfit = 0
    for t in db.execute("SELECT * FROM task WHERE state = 'READY'").fetchall():
        if not any(eng.blocked(db, cfg, t) is None and eng.misfit(db, cfg, t, w) is None for w in free_who):
            unfit += 1
    free_s = f"{len(free_who)}({','.join(eng.called(cfg, w) for w in free_who)})" if free_who else "0"
    def fmt_act(n):
        head = f"{eng.called(cfg, n['member'])}:{n['types']}"
        return f"{head}({n['text']})" if n["types"] in (CLEAR, SAVE) else head

    typed_s = ",".join(fmt_act(n) for n in acts_found) or "none"
    note_s = f"sent: {d['reason']}" if out else (f"skip: {d['skip_reason']}" if d["skip_reason"] else "quiet")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    line_s = f"{stamp} free={free_s} work={work} wait={wait} unfit_ready={unfit} typed={typed_s} {note_s}\n"
    path = os.path.join(eng.folder(), "rounds.log")
    with open(path, "a", encoding="utf-8") as f:
        f.write(line_s)
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    if len(lines) > ROUNDS_KEEP:
        with open(path + ".new", "w", encoding="utf-8") as f:
            f.writelines(lines[-ROUNDS_KEEP:])
        os.replace(path + ".new", path)


def last_rounds(minutes):
    """Lines from rounds.log in the last N minutes."""
    path = os.path.join(eng.folder(), "rounds.log")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return f"no rounds in the last {minutes} min"
    cutoff = time.time() - minutes * 60
    kept = []
    for ln in lines:
        try:
            ts = datetime.strptime(ln[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        if ts >= cutoff:
            kept.append(ln)
    return "\n".join(kept) if kept else f"no rounds in the last {minutes} min"


def shown(m, s, shuffled):
    """A member's name in status. After eng team apply it is still both, until its session has the new one."""
    old = s and s.get("name")
    return f"{old}, will be {m['name']}" if shuffled and old and old != m["name"] else m["name"]


def line_of(n):
    cfg = eng.team()
    who = n["member"] and eng.called(cfg, n["member"])
    task, helper = f"task {n['task']}:" if n["task"] else "", f"[{n['helper']}]" if n["helper"] else ""
    if n["types"]:
        what = "restart" if n["types"] == RESTART else describe_line(n["types"], n["member"])
        text = f"\"{what}\": {n['text']}"
        sends = bool(n["member"] and uses_send(cfg["members"].get(n["member"], {}), n["types"]))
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
    db.execute("DELETE FROM loop WHERE name = 'had_env'")           # the lead looked at the numbers: they count again
    value(db, "lead_context", {})
    srv = window.server(cfg) if cfg["meta"].get("lead_panes") or any(numbered(m) or is_agy(m) for m in cfg["members"].values()) else None
    if srv:
        value(db, "tmux", srv)
    else:
        db.execute("DELETE FROM loop WHERE name = 'tmux'")


def apply_untils(db, scanned, now):
    """Updates active waits from scanned log results, marks matches or timeouts, and drops waits of ended tasks."""
    untils = dict(value(db, "untils") or {})
    if not untils:
        return
    changed = False
    for key in list(untils):
        u = untils[key]
        t = db.execute("SELECT state, member FROM task WHERE id = ?", (u["task"],)).fetchone()
        if not t or t["state"] != "RUNNING" or t["member"] != u["member"]:
            untils.pop(key)
            changed = True
            continue
        if u.get("ended"):
            continue
        hit = scanned.get(key)
        if hit and hit[:3] == (u["id"], u["pos"], u.get("anchor")):
            new_pos, matched_text, matched_line, anchor = hit[3:]
            if new_pos != u["pos"]:
                u["pos"], changed = new_pos, True
            if anchor != u.get("anchor"):
                u["anchor"], changed = anchor, True
            if matched_text is not None:
                u["ended"], u["ended_at"], u["matched"], u["line"] = "matched", now, matched_text, matched_line
                changed = True
        if not u.get("ended") and now >= u["by"]:
            u["ended"], u["ended_at"] = "timeout", now
            changed = True
    if changed:
        value(db, "untils", untils)


def timed_notice(db, item, now, why, uncertain):
    who = item["owner"]
    text = terminal_text(f"{item['kind']} {item['id']} {item['name']}: {why}")
    if who in eng.team()["members"] and not uncertain:
        eng.message(db, who, text)
        if item["kind"] in ("job", "monitor"):
            # One fixed next reads all results waiting for this owner.
            wakes = value(db, "timed_wakes") or {}
            if who not in wakes:
                value(db, "timed_wakes", {**wakes, who: TIMED_WAKE + item["last"]["token"]})
    else:
        keep(db, [notice("NOW", f"timed {item['last']['token']}", None, None, text, "lead")], now)


def machine_blocked(db, cfg, machine):
    return machine not in cfg.get("machines", {}) or eng.no_machine(db, cfg, -1, [machine])


def run_timed(now, runner=None):
    runner = runner or JobRunner(eng.folder(), timed_notice, machine_blocked)
    if not runner.pending(now, scan_log):
        return
    with eng.data() as db:
        live = value(db, "mode") == "live"
        runner.tick(db, eng.team(), now, live)


def read_timer(cfg, m, s, now):
    """A readable footer without a timer cancels it. A missing observation cannot."""
    if "timer_end" in s:
        return timer_deadline(s, now), None
    state = s.get("state")
    if state == "shell" or (state == "idle" and m.get("state")):
        try:
            return window.screen_timer(cfg, m.get("pane"), now, details=True)
        except (OSError, subprocess.TimeoutExpired, ValueError, OverflowError):
            return None
    if state in ("idle", "busy"):
        return None, None
    return None


def record_timers(states, before, readings, now):
    """Only observed timers enter the rules. Save unconfirmed deadlines separately for the dashboard."""
    saved = states.copy()
    for who, reading in readings.items():
        s = states.get(who, dict(state="unreadable", since=now, used=0))
        old = before.get(who, {})
        session = old.get("timer_session") or old.get("session")
        if session and s.get("session") and session != s["session"]:
            old = {}
        last = timer_deadline(old, now)
        previous = old.get("timer_duration")
        s.pop("timer_end", None)
        if reading is None:
            if last or previous:
                saved[who] = dict(s, timer_session=session or s.get("session"))
                if last:
                    saved[who]["last_timer_end"] = last
                if previous:
                    saved[who]["timer_duration"] = previous
            continue
        end, duration = reading
        if duration and duration == previous:
            # Remember the duration even after expiry so a frozen footer cannot restart it.
            end = min(last, end) if last else None
        if end:
            s["timer_end"] = end
        if duration:
            saved[who] = dict(s, timer_duration=duration)
    return saved


def one_round():
    cfg = eng.team()
    configured = cfg
    with eng.data() as db:
        if value(db, "mode") == "off":
            return value(db, "beat", time.time())
        active_untils = {k: dict(u) for k, u in (value(db, "untils") or {}).items() if not u.get("ended")}
        lead_server = value(db, "tmux")
        model_epochs = value(db, "claude_model_epochs") or {}
    lead_context = read_lead_context(cfg, lead_server)
    srv = window.server(cfg) if any(numbered(m) or is_agy(m) for m in cfg["members"].values()) else None
    cfg = placed(cfg)
    seat = window.seats(cfg)
    lost = {who: dict(state="gone", since=None, used=0, why=why) for who, why in cfg["lost"].items()}
    for who, member in cfg["members"].items():
        if is_agy(member) and (not lead_server or srv != lead_server):
            lost[who] = dict(state="gone", since=None, used=0, why="tmux server is not pinned")
    states = {who: dict(s) for who, m in cfg["members"].items() if (s := lost.get(who) or look(m, seat))}     # slow, so outside of the lock
    for who, s in states.items():
        if is_codex(cfg["members"][who]) or is_agy(cfg["members"][who]):
            s["agent"] = cfg["members"][who]["agent"]
    now = time.time()
    readings = {who: read_timer(cfg, m, states.get(who, {}), now) for who, m in cfg["members"].items()}
    scanned = {k: (u["id"], u["pos"], u.get("anchor"), *scan_tracked(u["file"], u["pos"], u["matches"], u.get("anchor"))) for k, u in active_untils.items()}
    checks = cfg.get("checks", [])
    check_results = []
    plugin_saved, plugin_results = {}, []
    if cfg.get("machine_plugins"):
        with eng.data() as db:
            plugin_saved = value(db, "machine_plugins") or {}
        plugin_results = machine_plugins.collect(eng.folder(), cfg, plugin_saved, now)
    if checks:
        with eng.data() as db:
            due = due_checks(checks, value(db, "checks") or {}, now)
            payload = check_input(db, cfg, states, now) if due else None
        if due:
            check_results = run_checks(due, payload)
    with eng.data() as db:
        if not 0 <= now - (value(db, "beat") or now) <= DEAD:       # the computer slept, or the clock was set
            value(db, "awake", now)
        before = value(db, "states") or {}
        models = value(db, "claude_models") or {}
        current_members = eng.team()["members"]
        current_epochs = value(db, "claude_model_epochs") or {}
        for who, state in states.items():
            if (model_config(configured["members"].get(who)) != model_config(current_members.get(who))
                    or model_epochs.get(who, 0) != current_epochs.get(who, 0)):
                state.pop("model", None)
                state.pop("_model_identity", None)
        saved_models = retain_models({"members": current_members}, states, models)
        if saved_models != models:
            value(db, "claude_models", saved_models)
        busy_after = dict(value(db, "busy_after_idle") or {})
        ew_seen = dict(value(db, "end_wait_busy") or {})
        busy_changed = ew_changed = False
        for who, s in states.items():
            old = before.get(who, {})
            if s["since"] is None:
                s["since"] = old["since"] if old.get("state") == s["state"] else now
            if s["state"] == "busy" and old.get("state") in ("idle", "shell"):
                ew_at = _end_wait_at(db, who, max(ew_seen.get(who, 0), now - SETTLE))
                if ew_at and ew_at > ew_seen.get(who, 0):
                    ew_seen[who] = ew_at
                    ew_changed = True
                else:
                    busy_after[who] = now
                    busy_changed = True
        if busy_changed:
            value(db, "busy_after_idle", busy_after)
        if ew_changed:
            value(db, "end_wait_busy", ew_seen)
        value(db, "states", record_timers(states, before, readings, now))
        observe_clear_contexts(db, states)
        value(db, "lead_context", lead_context)
        apply_untils(db, scanned, now)
        check_notices = apply_checks(db, cfg, check_results, now)
        if cfg.get("machine_plugins") or plugin_saved:
            current = {p["name"]: p for p in eng.team().get("machine_plugins", [])}
            configured = {name for name, p in current.items() if p.get("enabled", False)}
            before_plugins = value(db, "machine_plugins") or {}
            saved = {name: item for name, item in before_plugins.items() if name in current}
            original = {p["name"]: p for p in cfg.get("machine_plugins", [])}
            for name, result in plugin_results:
                if name not in configured or current[name] != original[name]:
                    continue
                old = saved.get(name, {})
                summary = f"{len(result['machines'])} machines" if result["ok"] else result["error"]
                history = old.get("history", [])[-4:] + [dict(at=now, ok=result["ok"], summary=summary)]
                saved[name] = dict(last_run=now, ok=result["ok"], ok_at=now if result["ok"] else old.get("ok_at"),
                                   err_seq=None if result["ok"] else 1, history=history,
                                   machines=result.get("machines", []), observed_at=result.get("observed_at"), config=current[name])
            if saved != before_plugins:
                value(db, "machine_plugins", saved)
        fok = sorted(i for i, m in cfg["members"].items() if "free_ok" in m)
        if fok != (value(db, "warned_free_ok") or []):
            value(db, "warned_free_ok", fok)
            if fok:
                log(now, f"WARNING: free_ok ({', '.join(fok)}) is removed and has no effect; use eng idle-ok")
        want = value(db, "tmux")
        by_number = {i for i in cfg["numbered"] if numbered(cfg["members"][i]) or needs_pane(eng.team()["members"].get(i, {}))}
        restarted = by_number if want and srv and srv != want else set()
        value(db, "had_env", sorted({*(value(db, "had_env") or []), *cfg["env"]}))
        pins = value(db, "pins") or {}
        left = {i: p for i, p in pins.items() if i in cfg["members"] and states.get(i, {}).get("name") != cfg["members"][i]["name"]}
        if left != pins:
            value(db, "pins", left)
        found = judge(db, cfg, states, now) + of_jams(db, cfg, states, seat, now) + check_notices
        if restarted:
            found.append(notice("NOW", f"tmux {srv[0]} {srv[1]}", None, None,
                                f"tmux restarted, the panes of {', '.join(eng.called(cfg, i) for i in sorted(restarted))} may have changed. "
                                "Confirm them: eng config or eng team apply", "lead"))
        acts_found = collect_batch(db, found, now)
        out, decision = checkin(db, cfg, states, now)
        keep(db, acts_found + ([out] if out else []), now)
        value(db, "beat", now)
    acts_by_member = {}
    for n in acts_found:
        if n["types"]:
            acts_by_member.setdefault(n["member"], []).append(n)
    typed_acts, send_jobs, claimed = [], [], set()
    seen = signs(cfg) if acts_by_member else None
    for who, cands in acts_by_member.items():
        m = cfg["members"].get(who, {})
        if who in restarted:
            continue
        for n in cands:
            if not uses_send(m, n["types"]):
                continue
            if n["task"] and n["task"] in claimed:
                continue
            with eng.data() as db:
                if value(db, "mode") != "live":
                    break
                cur = placed(eng.team(), db, seen)
                current = cur["members"].get(who, {})
                if current.get("pane") != m.get("pane"):        # it moved since the round began
                    break
                if (is_codex(m) or is_codex(current) or is_agy(m) or is_agy(current)) and (m != current or cfg["meta"].get("tmux") != cur["meta"].get("tmux")):
                    break
                is_out = bool(cur["members"].get(who, {}).get("out"))
                if who in cur["members"] and (not is_out or n["types"] in (SAVE, CLEAR, END_WAIT, RESTART)):
                    job, notices = prepare_send(db, cur, states[who], n["key"])
                    keep(db, notices, now)
                    if job:
                        if n["task"]:
                            claimed.add(n["task"])
                        send_jobs.append(job)
                        break
            if not n["key"].startswith("remind "):
                break
    threads = []
    for job in send_jobs:
        t = threading.Thread(target=run_send, args=(job, now, typed_acts))
        t.start()
        threads.append(t)
    try:
        for who, cands in acts_by_member.items():
            m = cfg["members"].get(who, {})
            if who in restarted or is_codex(m) or is_agy(m):
                continue
            for n in cands:
                if uses_send(m, n["types"]):
                    continue
                seen = signs(cfg)
                with eng.data() as db:                      # it holds the lock while it types: after a switch nothing comes
                    if value(db, "mode") != "live":
                        break
                    cur = placed(eng.team(), db, seen)      # as it is now: eng out waits for the same lock
                    if cur["members"].get(who, {}).get("pane") != m.get("pane"):
                        break
                    is_out = bool(cur["members"].get(who, {}).get("out"))
                    if who not in cur["members"] or (is_out and n["types"] not in (SAVE, CLEAR, END_WAIT)):
                        break
                    was_typed = eng.col(db, "SELECT typed FROM notice WHERE key = ?", n["key"])[0]
                    keep(db, act(db, cur, seat, states[who], n["key"]), now)
                    now_typed = eng.col(db, "SELECT typed FROM notice WHERE key = ?", n["key"])[0]
                if not was_typed and now_typed:
                    typed_acts.append(n)
                    break
                if not n["key"].startswith("remind "):
                    break
    finally:
        for t in threads:
            t.join()
    lead_wake.LeadWake().step(cfg, seat, now)
    with eng.data() as db:
        log_round(db, cfg, states, typed_acts, decision, out, now)


# --- sending via a member's send command
def prepare_send(db, cfg, s, key):
    """Checks all guards for a send command under the DB lock. Returns (job_dict or None, notices)."""
    n, now = dict(db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone()), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(TIMED_WAKE)
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or not m.get("answer_send")):
        return None, []

    def trouble(why, tkey=None):
        cmd_desc = " ".join(m["restart"]) if what == RESTART else describe_line(what, who)
        text = f"{why}. It should get \"{cmd_desc}\": {n['text']}"
        return None, [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if n["key"].startswith(("answer ", "remind ")):  # the idle alert of of_member covers a member that does nothing
            return None, []
        if now - n["typed"] < TELL or (what == CLEAR and clear_completed(db, n)):
            return None, []
        return trouble(f"sent at {eng.hm(n['typed'])}, and nothing came of it")
    if eng.col(db, "SELECT 1 FROM notice WHERE key = ?", f"not typed {key}"):
        return None, []
    if not uses_send(m, what):
        return trouble("eng types only to Claude Code")
    if is_codex(m) and (who not in cfg.get("env", ()) or not m.get("pane") or s["state"] != "idle"):
        return None, []
    if is_agy(m) and (who not in (*cfg.get("env", ()), *cfg.get("numbered", ())) or not m.get("pane")
                      or not value(db, "tmux") or s["state"] != "idle"):
        return None, []
    cleared = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types IN (?, ?)", who, CLEAR, RESTART)[0]
    answered = eng.col(db, "SELECT coalesce(max(at), 0) FROM report WHERE task = ? AND state = 'ANSWER'",
                       n["task"])[0] if n["task"] else 0
    returned = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act LIKE 'back to %'",
                       n["task"])[0] if n["task"] else 0
    u = (value(db, "untils") or {}).get(str(n["task"])) if n["task"] else None
    until_at = u["ended_at"] if (n["key"].startswith("until ") and u and u.get("ended_at")) else 0
    key_filter = "AND key NOT LIKE 'next %'" if n["key"].startswith("remind ") else ""
    before = eng.col(db, f"SELECT max(typed) FROM notice WHERE member = ? AND types = ? AND task IS ? {key_filter} AND typed > ?",
                     who, what, n["task"], max(cleared, answered, returned, until_at))[0]
    stop_key = key if what == STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key:
        tkey = f"not typed save {who} {int(before)}" if what == SAVE else None
        return trouble(f"not sent again, it came at {eng.hm(before)}", tkey=tkey)
    if what != RESTART and not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
        return trouble("path has unsupported characters")
    allow_shell = s["state"] == "shell" and (n["key"].startswith("side ") or what in (LATER_CMD, END_WAIT, RESTART))
    if never_type(db, who, s["state"], allow_shell=allow_shell, what=what, answer=timed or key.startswith("answer "), stop_key=stop_key):
        return None, []
    defer_timer = s.get("timer_end") if (s.get("timer_end") and s["timer_end"] - now > TIMER_MIN) else None
    if what == RESTART:
        if s["state"] not in ("idle", "shell"):
            return None, []
        if n["key"].startswith("restart-direct "):
            rep_file = direct_clear_report(db, who, s, now)
            if not rep_file:
                return None, []
            clear_info = ("report", rep_file)
        else:
            saved = (value(db, "saved") or {}).get(who)
            if not may_clear(saved, s, now, db, who):
                return None, []
            clear_info = ("handoff", saved["file"])
        return dict(cmd=list(m["restart"]), text="", notice=n, who=who, key=key,
                    clear_info=clear_info, defer_timer=defer_timer), []
    no_clear = key.startswith(("answer ", "until ", "remind ", TIMED_WAKE)) or what in (SAVE, CLEAR, STOP, LATER_CMD, END_WAIT)
    if no_clear and (not m.get("answer_send") or (s["state"] != "idle" and not allow_shell)):
        return None, []
    if not no_clear and not n["key"].startswith("side ") and external_clear_blocked(m, s):
        return None, []
    if not no_clear and not n["key"].startswith("side ") and eng.running(db, who):
        return None, []
    clear_info = None
    if what == CLEAR:
        if external_clear_blocked(m, s):
            return None, []
        if n["key"].startswith("clear-direct "):
            rep_file = direct_clear_report(db, who, s, now)
            if not rep_file:
                return None, []
            clear_info = ("report", rep_file)
        else:
            saved = (value(db, "saved") or {}).get(who)
            if not may_clear(saved, s, now, db, who):
                return None, []
            clear_info = ("handoff", saved["file"])
    if n["task"] and not stop_key:
        t = db.execute("SELECT state, member, side FROM task WHERE id = ?", (n["task"],)).fetchone()
        if no_clear and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return None, []
        if not no_clear and (not t or t["state"] != "READY"):
            return None, []
        if n["key"].startswith("side ") and (not t["side"] or eng.side_running(db, who)):
            return None, []
    job = dict(cmd=list(m["answer_send" if no_clear else "send"]), text=line(what, who), notice=n,
               who=who, key=key, clear_info=clear_info, defer_timer=defer_timer)
    if what == CLEAR:
        job["clear_used"] = measured_context(s)
    if is_codex(m):
        job["codex"] = (cfg["meta"].get("tmux"), m)
    if is_agy(m):
        job["agy"] = (cfg, m)
    return job, []


def _run_cmd(cmd, stdin_text, timeout):
    """Runs cmd (list of args, never via a shell) with stdin_text on stdin, bounded by timeout.
    Kills the process group on timeout. Returns (returncode, stdout, stderr, error)."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as e:
        return None, "", "", f"failed: {e}"
    try:
        out, err = p.communicate(stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        for sig, wait in ((signal.SIGTERM, 0.2), (signal.SIGKILL, None)):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                p.wait()
                break
            try:
                p.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        return None, "", "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", "", f"failed: {e}"
    return p.returncode, out, err, None


# --- project checks
def due_checks(checks, saved, now):
    """Checks in team.json that are due to run at now."""
    due = []
    for c in checks:
        if not c.get("enabled", True):
            continue
        last = (saved.get(c["name"]) or {}).get("last_run")
        every = c.get("every", CHECK_EVERY)
        if last is None or now - last >= every or now < last:
            due.append(c)
    return due


def check_input(db, cfg, states, now):
    """JSON payload sent on stdin to each project check."""
    use = eng.in_use(db)
    held_m, _ = machine_holds_state(db, cfg, now)
    members = []
    for who, m in cfg["members"].items():
        mine = eng.running(db, who) or eng.side_running(db, who)
        members.append(dict(id=who, name=m["name"],
                            state=states[who]["state"] if who in states else None,
                            task=mine["id"] if mine else None))
    resources = []
    for rname in cfg.get("machines", {}):
        held_by = use.get(rname)
        if held_by is not None:
            holder = eng.get(db, held_by)["member"] if isinstance(held_by, int) else None
        elif rname in held_m:
            held_by = "lead"
            holder = held_m[rname].get("by")
        else:
            holder = None
        resources.append(dict(name=rname, held_by_task=held_by, member=holder))
    return dict(project=cfg["meta"]["project"], now=now, members=members, resources=resources)


def run_one_check(check, stdin_text):
    """Runs one project check command with list args (never a shell) and timeout."""
    timeout = check.get("timeout", CHECK_TIMEOUT)
    rc, out, err, fail = _run_cmd(list(check["run"]), stdin_text, timeout)
    if fail:
        return dict(name=check["name"], ok=False, error=fail)
    if rc != 0:
        detail = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
        return dict(name=check["name"], ok=False, error=f"exited {rc}" + (f": {detail}" if detail else ""))
    return dict(name=check["name"], ok=True, stdout=out)


def run_checks(due, payload):
    """Runs all due checks outside the DB lock, preserving config order."""
    stdin_text = json.dumps(payload, ensure_ascii=False)
    if len(due) == 1:
        return [run_one_check(due[0], stdin_text)]
    results = [None] * len(due)

    def worker(i, check):
        results[i] = run_one_check(check, stdin_text)

    threads = [threading.Thread(target=worker, args=(i, c)) for i, c in enumerate(due)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def parse_check_output(raw, known_resources):
    """Parses and validates a check's stdout JSON. Returns (busy_dict, tell_list, error_or_None)."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, None, f"broken JSON: {e}"
    if not isinstance(data, dict):
        return None, None, "broken JSON: top level must be an object"
    busy = {}
    if "busy" in data:
        if not isinstance(data["busy"], dict):
            return None, None, "broken JSON: busy must be an object"
        for res, why in data["busy"].items():
            if not isinstance(res, str) or res not in known_resources:
                return None, None, f"unknown resource: {res}"
            if not isinstance(why, str) or not why.strip():
                return None, None, f"broken JSON: busy.{res} must be non-empty text"
            busy[res] = " ".join(why.split())
    tell = []
    if "tell" in data:
        if not isinstance(data["tell"], list):
            return None, None, "broken JSON: tell must be a list"
        for i, item in enumerate(data["tell"]):
            if not isinstance(item, dict):
                return None, None, f"broken JSON: tell[{i}] must be an object"
            key, text, is_now = item.get("key"), item.get("text"), item.get("now", False)
            if not isinstance(key, str) or not key.strip():
                return None, None, f"broken JSON: tell[{i}].key must be non-empty text"
            if not isinstance(text, str) or not text.strip():
                return None, None, f"broken JSON: tell[{i}].text must be non-empty text"
            if not isinstance(is_now, bool):
                return None, None, f"broken JSON: tell[{i}].now must be true or false"
            tell.append(dict(key=key.strip(), text=" ".join(text.split()), now=is_now))
    return busy, tell, None


def busy_resources(db, cfg, now=None):
    """{resource: {"why": text, "checks": [names]}} from fresh (<= CHECK_TTL) check answers."""
    checks = cfg.get("checks", [])
    if not checks:
        return {}
    now = time.time() if now is None else now
    known = set(cfg.get("machines", {}))
    saved = value(db, "checks") or {}
    out = {}
    for c in checks:
        if not c.get("enabled", True):
            continue
        name = c["name"]
        st = saved.get(name)
        if not st or st.get("ok_at") is None or now - st["ok_at"] > CHECK_TTL:
            continue
        for res, why in (st.get("busy") or {}).items():
            if res not in known:
                continue
            entry = out.setdefault(res, dict(reasons=[], checks=[]))
            if why not in entry["reasons"]:
                entry["reasons"].append(why)
            entry["checks"].append(name)
    return {res: dict(why="; ".join(e["reasons"]), checks=e["checks"]) for res, e in out.items()}


def apply_checks(db, cfg, results, now):
    """Stores check results, drops expired busy answers, and returns lead notices only (never ACT)."""
    checks = cfg.get("checks", [])
    orig = value(db, "checks") or {}
    configured = {c["name"] for c in checks}
    active_names = [c["name"] for c in checks if c.get("enabled", True)]
    saved = {k: json.loads(json.dumps(v)) for k, v in orig.items() if k in configured}
    if not active_names:
        if saved != orig:
            value(db, "checks", saved)
        return []
    known = set(cfg.get("machines", {}))
    held_m, _ = machine_holds_state(db, cfg, now)
    notices = []
    for res in results:
        name = res["name"]
        if name not in active_names:
            continue
        st = saved.setdefault(name, dict(seq=0, ok_at=None, busy={}, tell_active={}, busy_seen={}, err_seq=None))
        st["last_run"] = now
        if not res["ok"]:
            busy, tell, err = None, None, res["error"]
        else:
            busy, tell, err = parse_check_output(res["stdout"], known)
        if err:
            # Validation errors can quote stdout. Keep only their category.
            summary = err.partition(":")[0] if res["ok"] else " ".join(terminal_text(err).split())[:120]
        else:
            summary = f"{len(busy)} busy, {len(tell)} notice{'s' if len(tell) != 1 else ''}"
        st["history"] = st.get("history", [])[-4:] + [dict(at=now, ok=not err, summary=summary)]
        if err:
            if st.get("err_seq") is None:
                st["seq"] = st.get("seq", 0) + 1
                st["err_seq"] = st["seq"]
            notices.append(notice("NOW", f"check-err {name} {st['err_seq']}", None, None,
                                  f"check {name}: {err}", "lead"))
        else:
            st["ok_at"] = now
            st["busy"] = busy
            st["err_seq"] = None
            tell_lines = st.setdefault("tell_lines", {})
            pending_texts = {b["text"] for b in (value(db, "batch") or [])}
            cur_keys, cur_texts = set(), set()
            for item in tell:
                k, text = item["key"], item["text"]
                if k in cur_keys or k in held_m:
                    continue
                cur_keys.add(k)
                cur_texts.add(text)
                full_text = f"check {name}: {text}"
                prev = tell_lines.get(text)
                if (prev is None or now - prev >= CHECK_REPEAT) and full_text not in pending_texts:
                    st["seq"] = st.get("seq", 0) + 1
                    ep = st["seq"]
                    mark = "NOW" if item["now"] else "LATER"
                    notices.append(notice(mark, f"check-tell {name} {ep} {k}", None, None,
                                          full_text, "lead"))
                    tell_lines[text] = now
                    pending_texts.add(full_text)
            st["tell_lines"] = {t: at for t, at in tell_lines.items() if t in cur_texts or now - at < CHECK_REPEAT}
            st["tell_active"] = {k: v for k, v in st.get("tell_active", {}).items() if k in cur_keys}
    use = eng.in_use(db)
    unheld_tasks = [t for t in db.execute("SELECT * FROM task WHERE state = 'RUNNING' ORDER BY id").fetchall()
                    if not eng.held(db, t["id"])]
    who_s = ", ".join(f"task {t['id']} ({eng.called(cfg, t['member'])})" for t in unheld_tasks[:3])
    if len(unheld_tasks) > 3:
        who_s += f" and {len(unheld_tasks) - 3} more"
    drop_busy_batch = set()
    for name in active_names:
        st = saved.get(name)
        if not st:
            continue
        if st.get("ok_at") is None or now - st["ok_at"] > CHECK_TTL:
            st["busy"] = {}
        busy_seen = st.setdefault("busy_seen", {})
        cur_busy = {rname: why for rname, why in (st.get("busy") or {}).items()
                    if rname in known and rname not in use and rname not in held_m}
        for rname in list(busy_seen):
            if rname not in cur_busy:
                if rname in held_m:
                    busy_seen.pop(rname)
                    drop_busy_batch.add((name, rname))
                    continue
                if rname in use:
                    drop_busy_batch.add((name, rname))
                entry = busy_seen[rname]
                if entry.get("free_since") is None:
                    entry["free_since"] = now
                elif now - entry["free_since"] >= CHECK_BUSY_FREE:
                    busy_seen.pop(rname)
                    drop_busy_batch.add((name, rname))
        for rname, why in cur_busy.items():
            entry = busy_seen.get(rname)
            if entry and entry.get("free_since") is not None:
                if now - entry["free_since"] >= CHECK_BUSY_FREE:
                    busy_seen.pop(rname)
                    entry = None
                else:
                    entry["free_since"] = None
            if not unheld_tasks:
                continue
            full_text = f"check {name}: {rname} is busy ({why}), not held; running without resources: {who_s}"
            if entry is None:
                st["seq"] = st.get("seq", 0) + 1
                ep = st["seq"]
                notices.append(notice("LATER", f"check-busy {name} {ep} {rname}", None, None,
                                      full_text, "lead"))
                busy_seen[rname] = {"told_at": now, "free_since": None}
                drop_busy_batch.add((name, rname))
        st.pop("busy_lines", None)
        st.pop("busy_active", None)
    _drop_busy_batch(db, drop_busy_batch)
    if saved != orig:
        value(db, "checks", saved)
    return notices


def invoke_send(cmd, text, timeout=None, retry_busy=False):
    """Run the send command. With retry_busy, a guarded exit 2 returns (None, detail)."""
    bound = SEND_TIMEOUT if timeout is None else timeout
    rc, out, err, fail = _run_cmd(cmd, text + "\n", bound)
    if fail:
        return False, f"send {fail}"
    msg = next((x.strip() for x in (out + "\n" + err).splitlines() if x.strip()), "")
    if rc == 0:
        return True, msg or "started"
    if retry_busy and rc == 2:
        return None, msg
    return False, msg or f"send exited {rc}"


def run_send(job, now, typed_acts=None):
    """Runs one prepared send outside the DB lock, then records its outcome."""
    if "codex" in job:
        server, member = job["codex"]
        cfg = placed(eng.team())
        if cfg["meta"].get("tmux") != server or cfg["members"].get(job["who"]) != member:
            return
        if codex_state(cfg, member["pane"])["state"] != "idle":
            return
    if "agy" in job:
        with eng.data() as db:
            live = value(db, "mode") == "live"
        if not live or not agy_ready(job["who"], *job["agy"]):
            return
    who, key = job["who"], job["key"]
    timed = key.startswith(TIMED_WAKE)
    if timed:
        # Claim before invoking the external command. An interrupted send may already have typed.
        with eng.data() as db:
            wakes = value(db, "timed_wakes") or {}
            member = eng.team()["members"].get(who, {})
            if value(db, "mode") != "live" or wakes.get(who) != key or not member.get("answer_send") or member.get("out"):
                return
            value(db, "timed_wakes", {**wakes, who: None})
    ok, detail = invoke_send(job["cmd"], job["text"], retry_busy=timed)
    n = dict(job["notice"])
    with eng.data() as db:
        if ok is None:
            wakes = value(db, "timed_wakes") or {}
            if who in wakes and wakes[who] is None:
                value(db, "timed_wakes", {**wakes, who: key})
        elif ok:
            n["typed"] = time.time()
            db.execute("UPDATE notice SET typed = ?, told = ? WHERE id = ?", (n["typed"], n["typed"], n["id"]))
            if n["types"] == CLEAR:
                record_clear_context(db, n, job.get("clear_used"))
            if n["types"] in (CLEAR, RESTART):
                saved = dict(value(db, "saved") or {})
                entry = saved.pop(job["who"], None)
                value(db, "saved", saved)
                out_clear = dict(value(db, "out_clear") or {})
                if job["who"] in out_clear or eng.team()["members"].get(job["who"], {}).get("out"):
                    out_clear[job["who"]] = {**(out_clear.get(job["who"]) or {}), "done": True}
                    value(db, "out_clear", out_clear)
                kind, path = job["clear_info"] or (None, None)
                deferred_now = False
                if job.get("defer_timer") and entry and not entry.get("deferred_task"):
                    mine = eng.running(db, job["who"])
                    if mine:
                        _defer_task(db, job["who"], mine["id"], job["defer_timer"], entry["file"], n["typed"])
                        deferred_now = True
                if deferred_now or (entry and entry.get("deferred_task")):
                    eng.message(db, job["who"], "Your context was cleared.")
                elif kind == "report" and path:
                    eng.message(db, job["who"], f"Your context was cleared. Your last report: {path}")
                elif entry or path:
                    eng.message(db, job["who"], f"Your context was cleared. Read your handoff first: {(entry or {}).get('file') or path}")
            if n["types"] == NEXT and n["key"].startswith("next "):
                clear_idle_ok(db, job["who"])
            db.execute("COMMIT")
            if typed_acts is not None:
                typed_acts.append(n)
            try:
                log(n["typed"], line_of(n))
            except OSError:
                pass
        else:
            cmd_desc = " ".join(job["cmd"]) if n["types"] == RESTART else job["text"]
            text = f"{detail}. It should get \"{cmd_desc}\": {n['text']}"
            keep(db, [notice("NOW", f"not typed {job['key']}", job["who"], n["task"], text, "lead")], now)


# --- typing
def act(db, cfg, seat, s, key):
    """Types what this notice says, once. Returns what the lead must know about it: a list of notices."""
    n, now = dict(db.execute("SELECT * FROM notice WHERE key = ?", (key,)).fetchone()), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(TIMED_WAKE)
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or m.get("send")):
        return []

    def trouble(why, tkey=None):
        text = f"{why}. It should get \"{describe_line(what, who)}\": {n['text']}"
        return [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if what == COMPACT or n["key"].startswith("remind "):
            return []
        if now - n["typed"] < TELL or (what == CLEAR and clear_completed(db, n)):
            return []
        return trouble(f"typed at {eng.hm(n['typed'])}, and nothing came of it")
    if external(m):
        return trouble("eng types only to Claude Code")
    # One line for a member and a task. A clear or a new answer to that task makes it new.
    cleared = eng.col(db, "SELECT coalesce(max(typed), 0) FROM notice WHERE member = ? AND types = ?", who, CLEAR)[0]
    answered = eng.col(db, "SELECT coalesce(max(at), 0) FROM report WHERE task = ? AND state = 'ANSWER'",
                       n["task"])[0] if n["task"] else 0
    returned = eng.col(db, "SELECT coalesce(max(at), 0) FROM log WHERE task = ? AND act LIKE 'back to %'",
                       n["task"])[0] if n["task"] else 0
    u = (value(db, "untils") or {}).get(str(n["task"])) if n["task"] else None
    until_at = u["ended_at"] if (n["key"].startswith("until ") and u and u.get("ended_at")) else 0
    key_filter = "AND key NOT LIKE 'next %'" if n["key"].startswith("remind ") else ""
    before = eng.col(db, f"SELECT max(typed) FROM notice WHERE member = ? AND types = ? AND task IS ? {key_filter} AND typed > ?",
                     who, what, n["task"], max(cleared, answered, returned, until_at))[0]
    stop_key = key if what == STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key and what not in (RENAME, COMPACT):
        tkey = f"not typed save {who} {int(before)}" if what == SAVE else None
        return trouble(f"not typed again, it came at {eng.hm(before)}", tkey=tkey)
    if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
        return trouble("path has unsupported characters")
    srv, want = window.server(cfg), value(db, "tmux")
    if who in cfg.get("numbered", [who]) and (not srv or srv != want):
        return trouble("tmux restarted, confirm the panes with eng config or eng team apply")
    allow_shell = (s.get("state") == "shell"
                   and (what in (COMPACT, LATER_CMD, END_WAIT)
                        or (what == NEXT
                            and ((n["key"].startswith("next ") and not eng.running(db, who) and now - s["since"] >= TELL)
                                 or n["key"].startswith(("side ", "until "))))))
    again = look(m, window.seats(cfg))
    want_state = "shell" if allow_shell else "idle"
    if (not again.get("session") or [again.get(k) for k in ("state", "session")] != [want_state, s.get("session")]
            or again["since"] != s["since"]):
        return []                                       # it does something now
    others = ({o["name"] for i, o in cfg["members"].items() if i != who}
              | {i for i in cfg["members"] if i != who} | set(cfg["meta"].get("lead", [])))
    mine_old = set(eng.col(db, "SELECT name FROM old_name WHERE member = ?", who))
    if again.get("name") and again["name"] != m["name"] and again["name"] in others - mine_old:
        return trouble(f"pane has {again['name']}'s session")
    if never_type(db, who, again["state"], allow_shell=allow_shell, what=what, answer=timed or key.startswith("answer "), stop_key=stop_key):
        return []
    direct_file = None
    if what == CLEAR:
        if n["key"].startswith("clear-direct "):
            direct_file = direct_clear_report(db, who, again, now)
            if not direct_file:
                return []
        elif not may_clear((value(db, "saved") or {}).get(who), again, now, db, who):
            return []
    if what == COMPACT and not (again["used"] >= WORTH and 0 < again.get("cache_ends", 0) - now <= CACHE_ENDS):
        return []
    if what in (NEXT, STOP, LATER_CMD) and n["task"] and not stop_key:
        t = db.execute("SELECT state, member, side FROM task WHERE id = ?", (n["task"],)).fetchone()
        if (what in (STOP, LATER_CMD) or n["key"].startswith(("remind ", "until "))) and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return []
        if what == NEXT and n["key"].startswith("next ") and (not t or t["state"] != "READY" or eng.running(db, who)):
            return []
        if what == NEXT and n["key"].startswith("side ") and (not t or t["state"] != "READY" or not t["side"] or eng.side_running(db, who)):
            return []
    recorded = []

    def record():
        n["typed"] = time.time()
        db.execute("UPDATE notice SET typed = ?, told = ? WHERE id = ?", (n["typed"], n["typed"], n["id"]))
        if what == CLEAR:
            record_clear_context(db, n, measured_context(again))
            saved = dict(value(db, "saved") or {})
            entry = saved.pop(who, None)
            value(db, "saved", saved)
            out_clear = dict(value(db, "out_clear") or {})
            if who in out_clear or eng.team()["members"].get(who, {}).get("out"):
                out_clear[who] = {**(out_clear.get(who) or {}), "done": True}
                value(db, "out_clear", out_clear)
            deferred_now = False
            if s.get("timer_end") and s["timer_end"] - now > TIMER_MIN and entry and not entry.get("deferred_task"):
                mine = eng.running(db, who)
                if mine:
                    _defer_task(db, who, mine["id"], s["timer_end"], entry["file"], n["typed"])
                    deferred_now = True
            if deferred_now or (entry and entry.get("deferred_task")):
                eng.message(db, who, "Your context was cleared.")
            elif direct_file:
                eng.message(db, who, f"Your context was cleared. Your last report: {direct_file}")
            elif entry:
                eng.message(db, who, f"Your context was cleared. Read your handoff first: {entry['file']}")
        if what == NEXT and n["key"].startswith("next "):
            clear_idle_ok(db, who)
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
    cur = session_of(cfg, who)
    entry = dict(at=time.time(), file=file, **({"session": cur["session"]} if cur.get("session") else {}))
    with eng.data() as db:
        mine = eng.running(db, who)
        value(db, "saved", {**(value(db, "saved") or {}), who: entry})
        eng.note(db, who, mine and mine["id"], f"saved: {file}")
    return "saved. End your turn now. If anybody asks you something before the clear, save again"


def run(rounds=None, every=EVERY, *, lock=None, progress=None):
    """Until it is stopped, or for so many rounds. A round that fails is written down, and the next one comes."""
    eng.team()
    with (lock if lock is not None else supervisor.team_lock(eng.folder())) as active:
        runner = JobRunner(eng.folder(), timed_notice, machine_blocked)
        if rounds is None:
            return run_events(active, runner, every, progress)
        next_round = 0
        for _ in range(rounds):
            time.sleep(max(0, next_round - time.monotonic()))
            next_round = time.monotonic() + every
            check_loop_lock(active)
            try:
                one_round()
                run_timed(time.time(), runner)
            except Exception as e:
                round_failed(e)
            if progress:
                progress()


def check_loop_lock(lock):
    folder = eng.folder()
    if os.path.isdir(folder) and not supervisor.same_lock(folder, lock.fileno()):
        raise eng.No("loop.lock is another file now, so a second loop could run. This one ends")


def round_failed(error):
    text = f"{type(error).__name__}: {error}"
    for say in (lambda: log(time.time(), f"FAILED {text}"),
                lambda: print(time.strftime("%H:%M:%S"), "the round failed:", text, flush=True)):
        try:
            say()
        except (OSError, eng.No):
            pass


def run_events(lock, runner, every, progress):
    queue = EventQueue()
    start = time.monotonic()
    queue.set("round", start)
    queue.set("probe", start)
    with closing(TimedEvents(runner.folder, eng.team, CHECK_TTL)) as timed:
        while True:
            event = queue.wait()
            check_loop_lock(lock)
            mono = time.monotonic()
            try:
                if event == "round":
                    queue.set("round", mono + every)
                    one_round()
                    queue.sooner("probe", time.monotonic())
                elif event == "probe":
                    queue.set("probe", mono + PROBE_EVERY)
                    timed.probe(queue, runner, mono, time.time())
                else:
                    timed.last_attempt = time.time()
                    run_timed(timed.last_attempt, runner)
                    timed.retry_after = 0
                    queue.sooner("probe", time.monotonic())
            except Exception as e:
                if event == "timed":
                    timed.retry_after = time.monotonic() + PROBE_EVERY
                round_failed(e)
            if progress:
                progress()


def engine_child(lock_fd, beat, recovery):
    """Run under the supervisor's inherited lock and report progress after each poll."""
    def progress():
        nonlocal recovery
        pulse = b"."
        if recovery:
            key, reason = recovery
            now = time.time()
            when = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now))
            try:
                with eng.data() as db:
                    keep(db, [notice("NOW", "engine restart " + key, None, None,
                                     f"Engine restarted at {when}. {reason.capitalize()}.", "lead")], now)
            except (OSError, eng.No, eng.DatabaseError):
                pass  # keep trying until the notice commits
            else:
                recovery, pulse = None, b"R"
        os.write(beat, pulse)

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        with os.fdopen(lock_fd, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(lock=lock, progress=progress)
    except (KeyboardInterrupt, BrokenPipeError):
        return
    finally:
        os.close(beat)


def mode(who, new):
    cfg, more = eng.team(), ""
    eng.lead_only(cfg, who, "switch the loop")
    if new == "live":
        if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
            raise eng.No("eng types its own path and the team's folder: they can have only letters, digits and ._-/")
        cfg = placed(cfg)
        seat = window.seats(cfg)
        sits = {w: w not in cfg["lost"] and look(m, seat)["state"] != "gone" for w, m in cfg["members"].items()
                if (w in cfg["lost"] or m.get("pane") and not external(m)) and not m.get("out")}
        sends = [eng.called(cfg, w) for w, m in cfg["members"].items() if m.get("send") and not m.get("out")]
        more = f". It types to {', '.join(eng.called(cfg, w) for w in sits if sits[w]) or 'nobody'}"
        more += f". It sends to {', '.join(sends)}" if sends else ""
        lost = [eng.called(cfg, w) + (f" ({cfg['lost'][w]})" if w in cfg["lost"] else "") for w in sits if not sits[w]]
        more += f". Not found: {', '.join(lost)}" if lost else ""
        more += ". The way back: eng mode dry"
    with eng.data() as db:
        if new == "live":
            lead_panes = cfg["meta"].get("lead_panes")
            srv = window.server(cfg) if lead_panes or any(numbered(m) or is_agy(m) for m in eng.team()["members"].values()) else None
            want = value(db, "tmux")
            if want and srv and srv != want and (cfg["numbered"] or lead_panes or any(map(is_agy, cfg["members"].values()))):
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
    now, first = time.time(), True
    with eng.data() as db:
        value(db, "waiter", ME)
        value(db, "waiter_live", {"id": ME, "pid": os.getpid(), "at": now, "every": every})
    began = moved = time.monotonic()                    # this clock stands still in sleep, and nobody sets it
    seen = None
    problem = dict(mark="NOW", member=None, task=None, helper="lead", types=None,
                   text="the loop doesn't run, or its rounds fail: eng run, and see loop.log")
    try:
        while True:
            with eng.data() as db:
                if value(db, "waiter") != ME:
                    raise eng.No("another eng wait of this team has taken over")
                value(db, "waiter_live", {"id": ME, "pid": os.getpid(), "at": now, "every": every})
                beat = value(db, "beat") or 0
                if not (beat and abs(now - beat) <= DEAD and value(db, "mode") != "off"):
                    keep(db, of_reports(db, cfg, now), now)
                mine = "told IS NULL" + (" AND types IS NULL" if value(db, "mode") == "live" else "")
                new = [dict(r) for r in db.execute(
                    f"SELECT * FROM notice WHERE {mine} ORDER BY mark = 'LATER', mark = 'ACT', id")]
                if new and (first or new[0]["mark"] != "LATER" or min(n["at"] for n in new) <= now - LATER):
                    return new
            tick = time.monotonic()
            if first and now - beat > DEAD:                 # a loop that starts now gets a moment
                moved = tick - DEAD + 70              # preserve the startup grace period
            elif beat != seen:
                moved = tick
            seen = beat
            if tick - moved > DEAD:
                return [problem]
            if tick >= began + hours * 3600:
                return [dict(mark="LATER", member=None, task=None, text=f"nothing in {hours} hours", helper="", types=None)]
            time.sleep(every)
            now, first = time.time(), False
    finally:
        try:
            with eng.data() as db:
                if value(db, "waiter") == ME:
                    value(db, "waiter_live", {})
        except Exception:
            pass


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
    if not any("idle-ok/out:" in ln for ln in lines):
        cfg = eng.team()
        with eng.data() as db:
            idle_ok, _ = idle_ok_state(db, cfg, time.time())
        away = away_line(cfg, idle_ok)
        if away:
            lines.append(away)
    return "\n".join(lines + [f"All: {os.path.join(eng.folder(), 'loop.log')}"]), shown


def dead(db):
    """A line for all when the loop had rounds and has none now."""
    beat = value(db, "beat")
    if not beat or value(db, "mode") == "off" or abs(time.time() - beat) <= DEAD:
        return []
    return [f"WARNING: no round of the loop for {mins(abs(time.time() - beat))}. The lead starts it: eng run"]
