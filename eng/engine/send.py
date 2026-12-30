"""Prepare guarded command jobs, invoke unlocked, then persist the outcome."""
import time

from domain.idle_cache import request_deadline
from domain.notice import notice
from domain.values import ActionKind as Action
from store import loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import value
from . import side_wait
from .delivery import previous


def prepare_send(db, cfg, s, key, flow, uses_send, is_codex, is_agy, external_clear_blocked):
    """Checks all guards for a send command under the DB lock. Returns (job_dict or None, notices)."""
    n, now = dict(loop_notices.by_key(db, key)), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(flow.timed_wake)
    waiting_side = key.startswith(side_wait.PREFIX)
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or not m.get("answer_send")):
        return None, []
    if waiting_side and side_wait.claimed(db, key):
        return None, []

    def trouble(why, tkey=None):
        cmd_desc = " ".join(m["restart"]) if what == Action.RESTART else flow.describe(what, who)
        text = f"{why}. It should get \"{cmd_desc}\": {n['text']}"
        return None, [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if n["key"].startswith(("answer ", "remind ", side_wait.PREFIX)):
            return None, []
        if now - n["typed"] < flow.tell or (what == Action.CLEAR and flow.clear.completed(db, n)):
            return None, []
        return trouble(f"sent at {flow.hm(n['typed'])}, and nothing came of it")
    if loop_notices.exists(db, f"not typed {key}"):
        return None, []
    if not uses_send(m, what):
        return trouble("eng types only to Claude Code")
    if is_codex(m) and (who not in cfg.get("env", ()) or not m.get("pane") or s["state"] != "idle"):
        return None, []
    if is_agy(m) and (who not in (*cfg.get("env", ()), *cfg.get("numbered", ())) or not m.get("pane")
                      or not value(db, "tmux") or s["state"] != "idle"):
        return None, []
    before = None if waiting_side else previous(db, n, Action.CLEAR, Action.RESTART)
    stop_key = key if what == Action.STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key:
        tkey = f"not typed save {who} {int(before)}" if what == Action.SAVE else None
        return trouble(f"not sent again, it came at {flow.hm(before)}", tkey=tkey)
    if what != Action.RESTART and not flow.safe_path():
        return trouble("path has unsupported characters")
    allow_shell = s["state"] == "shell" and (n["key"].startswith("side ") or what in (Action.LATER_CMD, Action.END_WAIT, Action.RESTART))
    answer = timed or waiting_side or key.startswith("answer ")
    if flow.never_type(db, who, s["state"], allow_shell=allow_shell, what=what, answer=answer, stop_key=stop_key):
        return None, []
    if waiting_side and not side_wait.matches(db, cfg, s, n, now, flow.pick):
        return None, []
    return _job(db, cfg, s, n, flow, now, stop_key, allow_shell, is_codex, is_agy, external_clear_blocked)


def _job(db, cfg, s, n, flow, now, stop_key, allow_shell, is_codex, is_agy, external_clear_blocked):
    who, what, key = n["member"], n["types"], n["key"]
    m = cfg["members"][who]
    defer_timer = flow.clear.timer(s, now)
    if what == Action.RESTART:
        if s["state"] not in ("idle", "shell"):
            return None, []
        clear_info = flow.clear.source(db, who, s, now, key.startswith("restart-direct "))
        if not clear_info:
            return None, []
        return dict(cmd=list(m["restart"]), text="", notice=n, who=who, key=key,
                    clear_info=clear_info, defer_timer=defer_timer), []
    waiting_side = key.startswith(side_wait.PREFIX)
    no_clear = waiting_side or key.startswith(("answer ", "until ", "remind ", flow.timed_wake)) or what in (Action.SAVE, Action.CLEAR, Action.STOP, Action.LATER_CMD, Action.END_WAIT)
    if no_clear and (not m.get("answer_send") or (s["state"] != "idle" and not allow_shell)):
        return None, []
    if not no_clear and not n["key"].startswith("side ") and external_clear_blocked(m, s):
        return None, []
    if not no_clear and not n["key"].startswith("side ") and running(db, who):
        return None, []
    clear_info = None
    if what == Action.CLEAR:
        if external_clear_blocked(m, s):
            return None, []
        clear_info = flow.clear.source(db, who, s, now, key.startswith("clear-direct "))
        if not clear_info:
            return None, []
    if n["task"] and not stop_key and not waiting_side:
        t = loop_tasks.dispatch_target(db, n["task"])
        if no_clear and (not t or t["state"] != "RUNNING" or t["member"] != who):
            return None, []
        if not no_clear and (not t or t["state"] != "READY"):
            return None, []
        if key.startswith("side ") and (not t["side"] or side_running(db, who) or side_wait.main_wait(db, who)[1]):
            return None, []
    job = dict(cmd=list(m["answer_send" if no_clear else "send"]), text=flow.line(what, who), notice=n,
               who=who, key=key, clear_info=clear_info, defer_timer=defer_timer)
    if (end := request_deadline(cfg, who, s, what, key)) is not None:
        job["cache_deadline"] = end
    if what == Action.CLEAR:
        job["clear_used"] = flow.clear.measured(s)
    if is_codex(m):
        job["codex"] = (cfg["meta"].get("tmux"), m)
    if is_agy(m):
        job["agy"] = (cfg, m)
    if waiting_side:
        job["side_wait_state"] = (s.get("since"), s.get("session"))
        job["side_wait_target"] = (cfg["meta"].get("tmux"), m)
    return job, []


def invoke_send(cmd, text, bound, retry_busy, run_cmd):
    """Run the send command. With retry_busy, a guarded exit 2 returns (None, detail)."""
    rc, out, err, fail = run_cmd(cmd, text + "\n", bound)
    if fail:
        return False, f"send {fail}"
    msg = next((x.strip() for x in (out + "\n" + err).splitlines() if x.strip()), "")
    if rc == 0:
        return True, msg or "started"
    if retry_busy and rc == 2:
        return None, msg
    return False, msg or f"send exited {rc}"


def _ready(job, flow, data, placed, codex_state, agy_ready, look):
    who, key = job["who"], job["key"]
    waiting_side = key.startswith(side_wait.PREFIX)
    if waiting_side or "codex" in job:
        configured = flow.team()
        cfg = placed(configured)
    if "codex" in job:
        server, member = job["codex"]
        if cfg["meta"].get("tmux") != server or cfg["members"].get(who) != member:
            return False
        if codex_state(cfg, member["pane"])["state"] != "idle":
            return False
    if "agy" in job:
        with data() as db:
            live = value(db, "mode") == "live"
        if not live or not agy_ready(job["who"], *job["agy"]):
            return False
    timed = key.startswith(flow.timed_wake)
    if waiting_side:
        member = cfg["members"].get(who, {})
        if (cfg["meta"].get("tmux"), member) != job["side_wait_target"]:
            return False
        if member.get("state"):
            fresh = look(member, None) or {}
            since, session = job["side_wait_state"]
            if fresh.get("state") != "idle" or fresh.get("since") not in (None, since) or fresh.get("session") not in (None, session):
                return False
        with data() as db:
            return _claim_side_wait(db, job, flow, configured)
    if timed:
        # Claim before invoking the external command. An interrupted send may already have typed.
        with data() as db:
            wakes = value(db, "timed_wakes") or {}
            member = flow.team()["members"].get(who, {})
            if value(db, "mode") != "live" or wakes.get(who) != key or not member.get("answer_send") or member.get("out"):
                return False
            value(db, "timed_wakes", {**wakes, who: None})
    return True


def _claim_side_wait(db, job, flow, configured):
    """Fence a non-clearing send before invoking an external command."""
    if value(db, "mode") != "live":
        return False
    who, key = job["who"], job["key"]
    cfg = flow.team()
    member = cfg["members"].get(who, {})
    if member != configured["members"].get(who) or cfg["meta"].get("tmux") != configured["meta"].get("tmux"):
        return False
    observed = (value(db, "states") or {}).get(who, {})
    n = loop_notices.by_key(db, key)
    if not n or n["typed"] is not None:
        return False
    if (observed.get("since"), observed.get("session")) != job["side_wait_state"]:
        return False
    if not side_wait.matches(db, cfg, observed, n, time.time(), flow.pick):
        return False
    if flow.never_type(db, who, observed["state"], what=Action.NEXT, answer=True):
        return False
    return side_wait.claim(db, n, time.time())


def run_send(job, now, typed_acts, flow, data, placed, codex_state, agy_ready, look, invoke_send, keep):
    """Claim wakes before sending. Only a guarded busy result releases a claim."""
    if not _ready(job, flow, data, placed, codex_state, agy_ready, look):
        return
    if "cache_deadline" in job and time.time() >= job["cache_deadline"]:
        return
    who, key = job["who"], job["key"]
    timed = key.startswith(flow.timed_wake)
    waiting_side = key.startswith(side_wait.PREFIX)
    ok, detail = invoke_send(job["cmd"], job["text"], retry_busy=timed or waiting_side)
    n = dict(job["notice"])
    with data() as db:
        if ok is None and waiting_side:
            side_wait.release(db, key)
        elif ok is None:
            wakes = value(db, "timed_wakes") or {}
            if who in wakes and wakes[who] is None:
                value(db, "timed_wakes", {**wakes, who: key})
        elif ok:
            flow.record(db, n, job.get("clear_info"), job.get("defer_timer"), used=job.get("clear_used"))
            if typed_acts is not None:
                typed_acts.append(n)
            try:
                flow.log_delivery(n)
            except OSError:
                pass
        else:
            cmd_desc = " ".join(job["cmd"]) if n["types"] == Action.RESTART else job["text"]
            text = f"{detail}. It should get \"{cmd_desc}\": {n['text']}"
            keep(db, [notice("NOW", f"not typed {job['key']}", job["who"], n["task"], text, "lead")], now)
