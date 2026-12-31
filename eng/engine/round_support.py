"""Round logs, notices and observed wait and timer state."""

from domain import agy_quota
from domain.assistants import member as assistant

import os
import subprocess
import time
from datetime import datetime

from domain.notice import notice
from domain.team import called
from store import loop_notices, loop_tasks
from store.queue import running
from store.reports import message
from store.state import SERVER_PIN, discard, value
from views.timed import terminal_text
from views.timers import timer_deadline


def record_quota(db, seen, current, states, before, replaced):
    if not seen.server or seen.server != value(db, SERVER_PIN):
        return
    for who, state in states.items():
        pane = seen.cfg["members"].get(who, {}).get("pane")
        if state.get("agent") == "agy" and current["members"].get(who, {}).get("agent") == "agy" and pane:
            agy_quota.retain(state, before.get(who, {}), [seen.server, pane, replaced.get(who)], seen.now)


def log_round(folder, rest_until, blocked, misfit, rounds_keep, /, db, cfg, states, acts_found, d, out, now):
    """Writes one short line per round to rounds.log and keeps the last ROUNDS_KEEP lines."""
    free_who, work, wait = [], 0, 0
    for who, s in states.items():
        if cfg["members"][who].get("out"):
            continue
        mine = running(db, who)
        if s["state"] == "busy":
            work += 1
        elif mine or s["state"] == "waiting":
            wait += 1
        elif s["state"] in ("idle", "shell") and not rest_until(db, cfg, who, now):
            free_who.append(who)
    unfit = 0
    for t in loop_tasks.ready_tasks(db):
        if not any(blocked(db, cfg, t) is None and misfit(db, cfg, t, w) is None for w in free_who):
            unfit += 1
    free_s = f"{len(free_who)}({','.join(called(cfg, w) for w in free_who)})" if free_who else "0"
    def fmt_act(n):
        head = f"{called(cfg, n['member'])}:{n['types']}"
        return f"{head}({n['text']})" if n["types"] in ("clear", "save") else head

    typed_s = ",".join(fmt_act(n) for n in acts_found) or "none"
    note_s = f"sent: {d['reason']}" if out else (f"skip: {d['skip_reason']}" if d["skip_reason"] else "quiet")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    line_s = f"{stamp} free={free_s} work={work} wait={wait} unfit_ready={unfit} typed={typed_s} {note_s}\n"
    path = os.path.join(folder(), "rounds.log")
    with open(path, "a", encoding="utf-8") as f:
        f.write(line_s)
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    if len(lines) > rounds_keep:
        with open(path + ".new", "w", encoding="utf-8") as f:
            f.writelines(lines[-rounds_keep:])
        os.replace(path + ".new", path)


def last_rounds(folder, /, minutes):
    """Lines from rounds.log in the last N minutes."""
    path = os.path.join(folder(), "rounds.log")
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
    """A member's name in status. After aem team apply it is still both, until its session has the new one."""
    old = s and s.get("name")
    return f"{old}, will be {m['name']}" if shuffled and old and old != m["name"] else m["name"]


def line_of(team, uses_send, describe_line, /, n):
    cfg = team()
    who = n["member"] and called(cfg, n["member"])
    task, helper = f"task {n['task']}:" if n["task"] else "", f"[{n['helper']}]" if n["helper"] else ""
    if n["types"]:
        what = "restart" if n["types"] == "restart" else describe_line(n["types"], n["member"])
        text = f"\"{what}\": {n['text']}"
        sends = bool(n["member"] and uses_send(cfg["members"].get(n["member"], {}), n["types"]))
        verb = ("SENT to" if n.get("typed") else "WOULD send to") if sends else ("TYPED to" if n.get("typed") else "WOULD type to")
        return " ".join(x for x in (verb, who, task, text) if x)
    return " ".join(x for x in (n["mark"], who, task, n["text"], helper) if x)


def log(folder, /, at, text):
    with open(os.path.join(folder(), "loop.log"), "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(at))} {text}\n")


def keep(log, line_of, /, db, notices, now):
    """Keeps and logs those that are new. What a live loop types is logged when it is typed."""
    live = value(db, "mode") == "live"
    for n in notices:
        if loop_notices.insert(db, now, n) and not (live and n["types"]):
            log(now, line_of(n))


def remember_server(server, numbered, /, db, cfg):
    """Keeps the terminal server's pid and start time, so a restart stops typing until the panes are confirmed."""
    discard(db, "had_env")  # the lead looked at the numbers: they count again
    value(db, "lead_context", {})
    srv = server(cfg) if cfg["meta"].get("lead_panes") or any(numbered(m) or (assistant(m).external and assistant(m).numbered) for m in cfg["members"].values()) else None
    if srv:
        value(db, SERVER_PIN, srv)
    else:
        discard(db, SERVER_PIN)


def apply_untils(db, scanned, now):
    """Updates active waits from scanned log results, marks matches or timeouts, and drops waits of ended tasks."""
    untils = dict(value(db, "untils") or {})
    if not untils:
        return
    changed = False
    for key in list(untils):
        u = untils[key]
        t = loop_tasks.dispatch_target(db, u["task"])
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


def timed_notice(team, keep, wake_prefix, /, db, item, now, why, uncertain):
    who = item["owner"]
    text = terminal_text(f"{item['kind']} {item['id']} {item['name']}: {why}")
    if who in team()["members"] and not uncertain:
        message(db, who, text)
        if item["kind"] in ("job", "monitor"):
            _wake(db, who, wake_prefix + item["last"]["token"])
    else:
        keep(db, [notice("NOW", f"timed {item['last']['token']}", None, None, text, "lead")], now)


def process_notice(wake_prefix, /, db, who, text, key):
    """Queued for the owner's next fixed command."""
    message(db, who, text)
    _wake(db, who, wake_prefix + "process " + key)


def _wake(db, who, key):
    # One fixed next reads all pending messages. None means a sender already claimed it.
    wakes = value(db, "timed_wakes") or {}
    if who not in wakes:
        value(db, "timed_wakes", {**wakes, who: key})


def machine_blocked(no_machine, /, db, cfg, machine):
    return machine not in cfg.get("machines", {}) or no_machine(db, cfg, -1, [machine])


def read_timer(screen_timer, /, cfg, m, s, now):
    """A readable footer without a timer cancels it. A missing observation cannot."""
    if "timer_end" in s:
        return timer_deadline(s, now), None
    state = s.get("state")
    if state == "shell" or (state == "idle" and m.get("state")):
        try:
            return screen_timer(cfg, m.get("pane"), now, details=True)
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
