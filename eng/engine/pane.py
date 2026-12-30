"""Recheck the pane and task under the writer lock before guarded typing."""
from dataclasses import dataclass
import time
from typing import Callable

from domain.idle_cache import request_deadline
from domain.notice import notice
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import value
from . import side_wait
from .delivery import previous


@dataclass(frozen=True)
class Pane:
    server: Callable
    seats: Callable
    look: Callable
    external: Callable
    type_line: Callable
    worth: int
    cache_ends: int


def act(db, cfg, s, key, flow, pane):
    """Types what this notice says, once. Returns what the lead must know about it: a list of notices."""
    n, now = dict(loop_notices.by_key(db, key)), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(flow.timed_wake)
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or m.get("send")):
        return []

    def trouble(why, tkey=None):
        text = f"{why}. It should get \"{flow.describe(what, who)}\": {n['text']}"
        return [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if what == Action.COMPACT or key.startswith(("remind ", side_wait.PREFIX)):
            return []
        if now - n["typed"] < flow.tell or (what == Action.CLEAR and flow.clear.completed(db, n)):
            return []
        return trouble(f"typed at {flow.hm(n['typed'])}, and nothing came of it")
    if pane.external(m):
        return trouble("eng types only to Claude Code")
    before = None if key.startswith(side_wait.PREFIX) else previous(db, n, Action.CLEAR)
    stop_key = key if what == Action.STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key and what not in (Action.RENAME, Action.COMPACT):
        tkey = f"not typed save {who} {int(before)}" if what == Action.SAVE else None
        return trouble(f"not typed again, it came at {flow.hm(before)}", tkey=tkey)
    if not flow.safe_path():
        return trouble("path has unsupported characters")
    srv, want = pane.server(cfg), value(db, "tmux")
    if who in cfg.get("numbered", [who]) and (not srv or srv != want):
        return trouble("tmux restarted, confirm the panes with eng config or eng team apply")
    return _recheck(db, cfg, s, n, now, flow, pane, stop_key, trouble)


def _recheck(db, cfg, s, n, now, flow, pane, stop_key, trouble):
    who, what, key = n["member"], n["types"], n["key"]
    m = cfg["members"][who]
    timed = key.startswith(flow.timed_wake)
    allow_shell = (s.get("state") == "shell"
                   and (what in (Action.COMPACT, Action.LATER_CMD, Action.END_WAIT)
                        or (what == Action.NEXT
                            and ((n["key"].startswith("next ") and not running(db, who) and now - s["since"] >= flow.tell)
                                 or n["key"].startswith(("side ", "until "))))))
    again = pane.look(m, pane.seats(cfg))
    want_state = "shell" if allow_shell else "idle"
    if (not again.get("session") or [again.get(k) for k in ("state", "session")] != [want_state, s.get("session")]
            or again["since"] != s["since"]):
        return []                                       # it does something now
    others = ({o["name"] for i, o in cfg["members"].items() if i != who}
              | {i for i in cfg["members"] if i != who} | set(cfg["meta"].get("lead", [])))
    mine_old = set(loop_activity.old_names(db, who))
    if again.get("name") and again["name"] != m["name"] and again["name"] in others - mine_old:
        return trouble(f"pane has {again['name']}'s session")
    answer = timed or key.startswith(("answer ", side_wait.PREFIX))
    if flow.never_type(db, who, again["state"], allow_shell=allow_shell, what=what, answer=answer, stop_key=stop_key):
        return []
    if key.startswith(side_wait.PREFIX) and not side_wait.matches(db, cfg, again, n, now, flow.pick):
        return []
    info = None
    if what == Action.CLEAR:
        info = flow.clear.source(db, who, again, now, key.startswith("clear-direct "))
        if not info:
            return []
    if what == Action.COMPACT and not (again["used"] >= pane.worth and 0 < again.get("cache_ends", 0) - now <= pane.cache_ends):
        return []
    if what in (Action.NEXT, Action.STOP, Action.LATER_CMD) and n["task"] and not stop_key:
        t = loop_tasks.dispatch_target(db, n["task"])
        if (what in (Action.STOP, Action.LATER_CMD) or n["key"].startswith(("remind ", "until "))) and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return []
        if what == Action.NEXT and n["key"].startswith("next ") and (not t or t["state"] != "READY" or running(db, who)):
            return []
        if what == Action.NEXT and n["key"].startswith("side "):
            if not t or t["state"] != "READY" or not t["side"] or side_running(db, who) or side_wait.main_wait(db, who)[1]:
                return []
    return _type(db, cfg, s, again, n, now, flow, pane, trouble, info)


def _type(db, cfg, s, again, n, now, flow, pane, trouble, info):
    who, what = n["member"], n["types"]
    end = request_deadline(cfg, who, again, what, n["key"])
    if end is not None and time.time() >= end:
        return []
    recorded = False

    def record():
        nonlocal recorded
        timer = flow.clear.timer(s, now) if what == Action.CLEAR else None
        flow.record(db, n, info, timer, observed=again)
        recorded = True

    why = pane.type_line(cfg, cfg["members"][who]["pane"], flow.line(what, who), before_enter=record)
    if why:
        return trouble(f"can't type: {why}") if now - n["at"] >= flow.tell else []
    if not recorded:
        record()
    flow.log_delivery(n)
    return []
