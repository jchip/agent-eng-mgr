"""Member handoffs, loop mode and lead notice polling."""

from agents.terminal_observe import name as terminal_name
from domain.assistants import member as assistant

import os
import re
import time

from engine import idle_pause, lead_cache, lead_items, lead_reset_state
from engine.lead_policy import joins
from domain.clock import mins
from domain.errors import No
from domain.team import called, lead_only
from store import loop_notices, notices
from store.db import note
from store.queue import running
from store.state import SERVER_PIN, value


def save(data, team, folder, command, checked, session_of, later, /, who, file):
    """A member's handoff. When its turn ends, the loop clears it."""
    cfg = team()
    if who not in cfg["members"]:
        raise No(f"{who} is not a member in team.json")
    if not file:
        return ("Write a handoff for yourself, for example " + os.path.join(folder(), f"handoff-{who}.md") + "\n"
                "Your task, what is done, what comes next, what runs, and all that you must not forget.\n"
                f"Then, as the last act of your turn: {command('save', who)} --file FILE\n"
                "Your context is cleared after that. aem next then names the file")
    _, file = checked("-", file)
    if time.time() - os.path.getmtime(file) > later:
        raise No(f"this file is older than {mins(later)}. Write down where you are now")
    cur = session_of(cfg, who)
    entry = dict(at=time.time(), file=file, **({"session": cur["session"]} if cur.get("session") else {}))
    with data() as db:
        mine = running(db, who)
        value(db, "saved", {**(value(db, "saved") or {}), who: entry})
        note(db, who, mine and mine["id"], f"saved: {file}")
    return "saved. End your turn now. If anybody asks you something before the clear, save again"


def idle_confirm(data, team, /, who, ident):
    """The lead's word that notice `ident` is right: no work, and all members idle."""
    cfg = team()
    lead_only(cfg, who, "confirm an idle team")
    with data() as db:
        return idle_pause.confirm(db, cfg, who, ident, time.time())


def mode(data, team, folder, program, placed, seats, look, external, server, numbered, /, who, new):
    cfg, more = team(), ""
    lead_only(cfg, who, "switch the loop")
    if new == "live":
        if not re.fullmatch(r"[\w./-]+", folder() + program()):
            raise No("AEM types its own path and the team's folder: they can have only letters, digits and ._-/")
        cfg = placed(cfg)
        seat = seats(cfg)
        sits = {w: w not in cfg["lost"] and look(m, seat)["state"] != "gone" for w, m in cfg["members"].items()
                if (w in cfg["lost"] or m.get("pane") and not external(m)) and not m.get("out")}
        sends = [called(cfg, w) for w, m in cfg["members"].items() if (m.get("send") or m.get("remote")) and not m.get("out")]
        more = f". It types to {', '.join(called(cfg, w) for w in sits if sits[w]) or 'nobody'}"
        more += f". It sends to {', '.join(sends)}" if sends else ""
        lost = [called(cfg, w) + (f" ({cfg['lost'][w]})" if w in cfg["lost"] else "") for w in sits if not sits[w]]
        more += f". Not found: {', '.join(lost)}" if lost else ""
        more += ". The way back: aem mode dry"
    with data() as db:
        lead_cache.require_unfenced(db)
        if new == "live":
            lead_panes = cfg["meta"].get("lead_panes")
            srv = server(cfg) if lead_panes or any(numbered(m) or (assistant(m).external and assistant(m).numbered) for m in team()["members"].values()) else None
            want = value(db, SERVER_PIN)
            if want and srv and srv != want and (cfg["numbered"] or lead_panes or any(assistant(m).external and assistant(m).numbered for m in cfg["members"].values())):
                raise No(f"{terminal_name(cfg)} restarted since the panes were set. Check them and run aem config or aem team apply")
            if not want and srv:
                value(db, SERVER_PIN, srv)
        if value(db, "mode") != new:
            idle_pause.reset(db, time.time())
        value(db, "mode", new)
        loop_notices.mark_actions_told(db, time.time())
        note(db, who, None, f"loop: {new}")
    return f"the loop is {new}{more}"


# --- the lead waits
def _check_wait(db, who, now):
    if lead_reset_state.blocks_wakes(db, who, now):
        raise No("lead clear or restore is pending. Read notices after aem lead-restore")


def wait(data, team, me, dead_after, summary_wait, keep, of_reports, refresh, /, who, hours=10, every=5):
    """What the lead must know: [notices]. They come again until they are told(). What came before comes at once,
    then what is urgent, but not within 90 seconds of the last notices. LATER is collected for the summary interval.
    Reports come also when no loop runs.
    A dry loop types nothing, so the lead gets that too."""
    cfg = team()
    lead_only(cfg, who, "wait")                     # what is told once isn't told again
    now, first = time.time(), True
    with data() as db:
        _check_wait(db, who, now)
        value(db, "waiter", me)
        value(db, "waiter_live", {"id": me, "pid": os.getpid(), "at": now, "every": every, "who": who})
    began = moved = time.monotonic()                    # this clock stands still in sleep, and nobody sets it
    seen = None
    problem = dict(mark="NOW", member=None, task=None, helper="lead", types=None,
                   text="the loop doesn't run, or its rounds fail: aem run, and see loop.log")
    try:
        while True:
            with data() as db:
                if value(db, "waiter") != me:
                    raise No("another aem wait of this team has taken over")
                _check_wait(db, who, now)
                value(db, "waiter_live", {"id": me, "pid": os.getpid(), "at": now, "every": every, "who": who})
                beat = value(db, "beat") or 0
                if not (beat and abs(now - beat) <= dead_after and value(db, "mode") != "off"):
                    keep(db, of_reports(db, cfg, now), now)
                lead_cache.expire_notices(db, now)
                lead_cache.recover_in_db(db, lead_cache.pid_alive)
                new = []
                if not value(db, "lead_send_active"):
                    refresh(db, team(), now, delivering=True)
                    new = notices.unread(db, value(db, "mode") != "live", held=lead_reset_state.held_owners(db, now))
                if new and (first or not joins(value(db, "lead_wake") or {}, now) and (
                        new[0]["mark"] != "LATER" or min(n["at"] for n in new) <= now - summary_wait(cfg))):
                    return new
            tick = time.monotonic()
            if first and now - beat > dead_after:                 # a loop that starts now gets a moment
                moved = tick - dead_after + 70              # preserve the startup grace period
            elif beat != seen:
                moved = tick
            seen = beat
            if tick - moved > dead_after:
                return [problem]
            if tick >= began + hours * 3600:
                return [dict(mark="LATER", member=None, task=None, text=f"nothing in {hours} hours", helper="", types=None)]
            time.sleep(every)
            now, first = time.time(), False
    finally:
        try:
            with data() as db:
                if value(db, "waiter") == me:
                    value(db, "waiter_live", {})
        except Exception:
            pass


def told(data, me, /, notices):
    """The lead has seen these. Only after they were printed, and not when a newer wait took over: twice beats never."""
    with data() as db:
        if value(db, "waiter") != me:
            return
        now = time.time()
        lead_items.record_reads(db, notices, now)
        for n in notices:
            loop_notices.mark_told(db, n.get("id"), now)
        if any(n.get("id") for n in notices):
            value(db, "lead_wake", {**(value(db, "lead_wake") or {}), "woke_at": now})


def short(data, team, folder, line_of, idle_ok_state, away_line, /, notices):
    """Show every open decision before the bounded list of new events."""
    opened = [n for n in notices if n["mark"] == "STILL OPEN"]
    notices = notices[len(opened):]
    shown = notices if len(notices) < 10 else notices[:8]
    lines = ["STILL OPEN"] + [line_of(dict(n, mark="")) for n in opened] if opened else []
    lines.extend(line_of(n) for n in shown)
    if shown != notices:
        lines.append(f"and {len(notices) - 8} more: aem wait again")
    if not any("idle-ok/out:" in ln for ln in lines):
        cfg = team()
        with data() as db:
            idle_ok, _ = idle_ok_state(db, cfg, time.time())
        away = away_line(cfg, idle_ok)
        if away:
            lines.append(away)
    return "\n".join(lines + [f"All: {os.path.join(folder(), 'loop.log')}"]), opened + shown


def dead(dead_after, /, db):
    """A line for all when the loop had rounds and has none now."""
    beat = value(db, "beat")
    if not beat or value(db, "mode") == "off" or abs(time.time() - beat) <= dead_after:
        return []
    return [f"WARNING: no round of the loop for {mins(abs(time.time() - beat))}. The lead starts it: aem run"]
