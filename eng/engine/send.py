"""Prepare guarded command jobs, invoke unlocked, then persist the outcome."""
import time

from domain.assistants import member as assistant
from domain.idle_cache import request_deadline
from domain.notice import notice
from domain.terminal import endpoint
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.notices import retire_key
from store.queue import running, side_running
from store.state import SERVER_PIN, value
from . import remote_members, idle_rotation, ready_assignment, side_wait, undelivered
from .delivery import previous, reopen_boundary
from .eligibility import external_send_allowed, target_paused, uses_send, wake_target
from .member_context import external_clear_blocked


def prepare_send(db, cfg, s, key, flow):
    """Checks all guards for a send command under the DB lock. Returns (job_dict or None, notices)."""
    n, now = dict(loop_notices.by_key(db, key)), time.time()
    who, what, m = n["member"], n["types"], cfg["members"][n["member"]]
    timed = key.startswith(flow.timed_wake)
    waiting_side = key.startswith(side_wait.PREFIX)
    if n["id"] <= reopen_boundary(db, n) or not idle_rotation.permits(db, cfg, who, s, now, what, key):
        return None, []
    if not ready_assignment.matches(db, cfg, n, flow.pick):
        return None, []
    if waiting_side and (m.get("manage_context") or side_wait.claimed(db, key)):
        return None, []
    if timed and ((value(db, "timed_wakes") or {}).get(who) != key or not m.get("answer_send")):
        return None, []
    if key.startswith("answer ") and not loop_activity.answer_unread(db, n):
        return None, []

    def trouble(why, tkey=None):
        cmd_desc = " ".join(m["restart"]) if what == Action.RESTART else flow.describe(what, who)
        text = f"{why}. It should get \"{cmd_desc}\": {n['text']}"
        return None, [notice("NOW", tkey or f"not typed {key}", who, n["task"], text, "lead")]
    if n["typed"]:
        if what == Action.COMPACT or n["key"].startswith(("answer ", "remind ", side_wait.PREFIX, idle_rotation.RESUME)):
            return None, []
        if now - n["typed"] < flow.tell or (what == Action.CLEAR and flow.clear.progressed(db, n)):
            return None, []
        return trouble(f"sent at {flow.hm(n['typed'])}, and nothing came of it")
    if loop_notices.exists(db, f"not typed {key}"):
        return None, []
    if not uses_send(m, what):
        return trouble("AEM types only to Claude Code")
    if not external_send_allowed(db, cfg, who, m, s):
        return None, []
    before = None if waiting_side or what == Action.COMPACT or key.startswith((idle_rotation.SAVE, idle_rotation.CLEAR, idle_rotation.RESUME)) else previous(db, n, Action.CLEAR, Action.RESTART)
    stop_key = key if what == Action.STOP and key.startswith("hold-stop ") else None
    if before and not timed and not stop_key:
        tkey = f"not typed save {who} {int(before)}" if what == Action.SAVE else None
        return trouble(f"not sent again, it came at {flow.hm(before)}", tkey=tkey)
    if key.startswith(("next ", "side ")) and previous(db, n, Action.CLEAR, Action.RESTART, failed_handout=True):
        return None, []
    if "remote" not in m and what != Action.RESTART and not flow.safe_path():
        return trouble("path has unsupported characters")
    allow_shell = s["state"] == "shell" and (n["key"].startswith("side ") or what in (Action.LATER_CMD, Action.END_WAIT, Action.RESTART))
    answer = timed or waiting_side or key.startswith("answer ") or (m.get("manage_context") and what == Action.NEXT)
    if flow.never_type(db, who, s["state"], allow_shell=allow_shell, what=what, answer=answer, stop_key=stop_key, target=wake_target(key, n["task"])):
        return None, []
    if waiting_side and not side_wait.matches(db, cfg, s, n, now, flow.pick):
        return None, []
    job, notices = _job(db, cfg, s, n, flow, now, stop_key, allow_shell)
    if job and not m.get("manage_context") and what in idle_rotation.RESET_ACTIONS:
        job["reset"] = (endpoint(cfg), m, dict(s), value(db, SERVER_PIN))
    return job, notices


def _job(db, cfg, s, n, flow, now, stop_key, allow_shell):
    who, what, key = n["member"], n["types"], n["key"]
    m = cfg["members"][who]
    if "remote" in m:
        if s["state"] != "idle" or s.get("session") != m["remote"].get("session"):
            return None, []
        return dict(remote=cfg["remotes"], session=s.get("session"), text=what, notice=n, who=who, key=key), []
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
    no_clear = m.get("manage_context") or waiting_side or key.startswith(("answer ", "until ", "remind ", flow.timed_wake)) or what in (Action.SAVE, Action.CLEAR, Action.STOP, Action.LATER_CMD, Action.END_WAIT)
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
        clear_info = (flow.rotation_source(db, who, s, now) if key.startswith(idle_rotation.CLEAR)
                      else flow.clear.source(db, who, s, now, key.startswith("clear-direct ")))
        if not clear_info:
            return None, []
    if not _task_current(db, n, no_clear and not (m.get("manage_context") and key.startswith(("next ", "side "))), stop_key):
        return None, []
    job = dict(cmd=list(m["answer_send" if no_clear else "send"]), text=flow.line(what, who), notice=n,
               who=who, key=key, clear_info=clear_info, defer_timer=defer_timer)
    if (end := request_deadline(cfg, who, s, what, key)) is not None:
        job["cache_deadline"] = end
    if assistant(m).external:
        job["external"] = (cfg, m)
    if waiting_side:
        job["side_wait_state"] = (s.get("since"), s.get("session"))
        job["side_wait_target"] = (endpoint(cfg), m)
    if m.get("manage_context"):
        job["managed"] = (endpoint(cfg), m, s)
        job["rotation_seen"] = idle_rotation.entry(db, who)
    return job, []


def _task_current(db, n, must_run, stop_key):
    who, key = n["member"], n["key"]
    preparing = n["types"] != Action.NEXT and ready_assignment.MARKER in key
    if not n["task"] or stop_key or preparing or key.startswith((side_wait.PREFIX, idle_rotation.RESUME)):
        return True
    t = loop_tasks.dispatch_target(db, n["task"])
    if must_run:
        if not t or t["state"] != "RUNNING" or t["member"] != who:
            return False
    elif not t or t["state"] != "READY":
        return False
    return not key.startswith("side ") or (t["side"] and not side_running(db, who) and not side_wait.main_wait(db, who)[1])


def invoke_send(cmd, text, bound, retry_busy, run_cmd):
    """Run the send command. With retry_busy, a guarded exit 2 returns (None, detail).
    A detail of the type Refusal says that a built-in sender pressed no Enter."""
    rc, out, err, fail = run_cmd(cmd, text + "\n", bound)
    if fail:
        return False, f"send {fail}"
    msg = next((x.strip() for x in (out + "\n" + err).splitlines() if x.strip()), "")
    if rc == 0:
        return True, msg or "started"
    if retry_busy and rc == 2:
        return None, msg
    return False, undelivered.refusal(cmd, rc, out, msg) or msg or f"send exited {rc}"


def _ready(job, flow, data, placed, pinned_ready, look, pane_look):
    who, key = job["who"], job["key"]
    answering = key.startswith("answer ")
    waiting_side = key.startswith(side_wait.PREFIX)
    if answering or waiting_side or "external" in job or "managed" in job or "reset" in job:
        configured = flow.team()
        cfg = placed(configured)
    if "reset" in job:
        return _reset_ready(job, flow, data, cfg, configured, look)
    if "external" in job:
        original, member = job["external"]
        policy = assistant(member)
        if endpoint(cfg) != endpoint(original) or cfg["members"].get(who) != member:
            return False
        if policy.numbered:
            with data() as db:
                live = value(db, "mode") == "live"
            if not live or not pinned_ready(who, original, member):
                return False
        else:
            state = pane_look({"agent": policy.name, "pane": member["pane"]}, None)
            if not state or state["state"] != "idle":
                return False
    timed = key.startswith(flow.timed_wake)
    if "managed" in job:
        if not _claim_managed(job, flow, data, cfg, configured, look, timed):
            return False
        if not answering:
            return True
    if answering and "remote" not in job:
        return _answer_waits(job, flow, data, cfg, configured)
    if waiting_side:
        return side_wait.ready_to_send(job, flow, data, cfg, configured, look)
    if timed:
        # Claim before invoking the external command. An interrupted send may already have typed.
        with data() as db:
            member = flow.team()["members"].get(who, {})
            return _claim_timed(db, who, key, member)
    return True


def _reset_ready(job, flow, data, cfg, configured, look):
    """Probe unlocked, then apply the same policy as preparation to the current target."""
    who, key = job["who"], job["key"]
    server, member, observed, pin = job["reset"]
    if (endpoint(cfg), cfg["members"].get(who)) != (server, member):
        return False
    probe = look(member, None) or {}
    identity = ("state", "session", "session_started_at", "asked")
    if (probe.get("draft") or probe.get("dialog") or probe.get("since") not in (None, observed.get("since"))
            or (probe.get("_model_identity") or [])[:4] != (observed.get("_rotation_process") or [])
            or any(probe.get(k) != observed.get(k) for k in identity)):
        return False
    state = {**observed, **{k: v for k, v in probe.items() if v is not None}}
    with data() as db:
        current = flow.team()
        latest = (value(db, "states") or {}).get(who, {})
        fields = identity + ("since", "user_prompt", "timer_end", "draft", "dialog", "_rotation_process")
        if (value(db, "mode") != "live" or value(db, SERVER_PIN) != pin
                or current["members"].get(who) != configured["members"].get(who)
                or endpoint(current) != server or not loop_notices.by_key(db, key)
                or any(latest.get(k) != observed.get(k) for k in fields)):
            return False
        checked, _ = prepare_send(db, cfg, state, key, flow)
        return bool(checked and all(checked[k] == job[k] for k in ("cmd", "notice", "clear_info", "defer_timer")))


def _answer_waits(job, flow, data, cfg, configured):
    """The member may have read the answer, or lost the task, after this job was prepared."""
    who = job["who"]
    member = cfg["members"].get(who, {})
    with data() as db:
        current = flow.team()
        return (value(db, "mode") == "live" and not member.get("out") and member.get("answer_send") == job["cmd"]
                and current["members"].get(who) == configured["members"].get(who)
                and endpoint(current) == endpoint(configured)
                and not loop_notices.was_typed(db, job["key"]) and loop_activity.answer_unread(db, job["notice"]))


def _claim_timed(db, who, key, member):
    wakes = value(db, "timed_wakes") or {}
    if value(db, "mode") != "live" or wakes.get(who) != key or not member.get("answer_send") or member.get("out"):
        return False
    value(db, "timed_wakes", {**wakes, who: None})
    return True


def _claim_managed(job, flow, data, cfg, configured, look, timed):
    who, key, n = job["who"], job["key"], job["notice"]
    server, member, observed = job["managed"]
    if (endpoint(cfg), cfg["members"].get(who)) != (server, member):
        return False
    fresh = look(member, None) or {}
    process = fresh.get("_model_identity") or fresh.get("_rotation_process")
    if (not idle_rotation.screen_idle(fresh) or fresh.get("session") not in (None, observed.get("session"))
            or (process and observed.get("_rotation_process") not in (None, process[:4]))
            or fresh.get("since") not in (None, observed.get("since"))):
        return False
    state = {**observed, **{k: v for k, v in fresh.items() if v is not None}}
    what = n["types"]
    stop_key = key if what == Action.STOP and key.startswith("hold-stop ") else None
    with data() as db:
        now = time.time()
        current = flow.team()
        if (value(db, "mode") != "live" or current["members"].get(who) != configured["members"].get(who)
                or endpoint(current) != server or loop_notices.was_typed(db, key)
                or idle_rotation.entry(db, who) != job["rotation_seen"]):
            return False
        if (not idle_rotation.permits(db, cfg, who, state, now, what, key)
                or flow.never_type(db, who, state["state"], what=what, answer=what == Action.NEXT, stop_key=stop_key, target=wake_target(key, n["task"]))
                or not _task_current(db, n, not key.startswith(("next ", "side ")), stop_key)):
            return False
        if timed:
            return _claim_timed(db, who, key, member)
        if key.startswith(idle_rotation.RESUME):
            return not idle_rotation.waiting_on_log(db, who) and idle_rotation.resume_matches(db, cfg, n, flow.pick)
        if key.startswith((idle_rotation.SAVE, idle_rotation.CLEAR)):
            info = flow.rotation_source(db, who, state, now) if what == Action.CLEAR else None
            if what == Action.CLEAR and not info:
                return False
            job["rotation"] = idle_rotation.claim(db, cfg, who, state, now, key, info)
            return bool(job["rotation"])
        if what == Action.COMPACT:
            if "cache_deadline" in job and now >= job["cache_deadline"]:
                return False
            loop_notices.mark_typed(db, n["id"], now)   # before sending, so a restart cannot send it again
    return True


def run_send(job, now, typed_acts, flow, data, placed, pinned_ready, look, pane_look, invoke_send, keep):
    """Claim wakes before sending. Only a guarded busy result releases a claim."""
    if not _ready(job, flow, data, placed, pinned_ready, look, pane_look):
        return
    n = dict(job["notice"])
    if (n["types"] == Action.NEXT and n["task"]) or ready_assignment.MARKER in n["key"]:
        with data() as db:
            if (n["id"] <= reopen_boundary(db, n) or target_paused(db, n, flow.never_type)
                    or not ready_assignment.matches(db, flow.team(), n, flow.pick)):
                return
            if n["key"].startswith("side ") and not _task_current(db, n, False, None):
                return
    if "cache_deadline" in job and time.time() >= job["cache_deadline"]:
        return
    who, key = job["who"], job["key"]
    timed, waiting_side = key.startswith(flow.timed_wake), key.startswith(side_wait.PREFIX)
    retried = undelivered.retried(n, flow.timed_wake)
    if retried and not undelivered.claim(data, n):
        return
    ok, detail = (remote_members.deliver(data, flow.team, job["remote"], who, n["types"], job["session"]) if "remote" in job
                  else invoke_send(job["cmd"], job["text"], retry_busy=timed or waiting_side or n["types"] == Action.COMPACT))
    with data() as db:
        if retried and not ok and "remote" not in job:
            loop_notices.mark_typed(db, n["id"], None)
        if retried and isinstance(detail, undelivered.Refusal):
            undelivered.refuse(db, n, job["text"], detail, keep, now)
        elif ok is None and waiting_side:
            side_wait.release(db, key)
        elif ok is None and n["types"] == Action.COMPACT:
            loop_notices.mark_typed(db, n["id"], None)
        elif ok is None:
            wakes = value(db, "timed_wakes") or {}
            if who in wakes and wakes[who] is None:
                value(db, "timed_wakes", {**wakes, who: key})
        elif key.startswith(idle_rotation.CLEAR):
            _finish_rotation(db, job, n, flow, ok, typed_acts)
        elif ok:
            loop_notices.settle(db, undelivered.REFUSED, time.time(), key=key)
            flow.record(db, n, job.get("clear_info"), job.get("defer_timer"))
            if typed_acts is not None:
                typed_acts.append(n)
            try:
                flow.log_delivery(n)
            except OSError:
                pass
        else:
            cmd_desc = " ".join(job["cmd"]) if n["types"] == Action.RESTART else job["text"]
            text = f"{detail}. It should get \"{cmd_desc}\": {n['text']}"
            if key.startswith(idle_rotation.SAVE):
                text += ". Not sent again. Check the member's session and resend manually only if the command never arrived."
            retire_key(db, undelivered.REFUSED + key, time.time())      # it says that AEM tries again
            keep(db, [notice("NOW", f"not typed {job['key']}", job["who"], n["task"], text, "lead")], now)


def _finish_rotation(db, job, n, flow, ok, typed_acts):
    who, attempt = job["who"], job["rotation"]
    if idle_rotation.entry(db, who) != attempt:
        return
    if not ok:
        if job["managed"][1].get("agent") == "codex" and attempt["info"][0] == "report":
            return  # Keep the claim fenced while the loop looks for a verified replacement.
        idle_rotation.blocked(db, who, attempt, "the reset command did not verify a context reset", time.time())
        return
    state = {**job["managed"][2], "session": None}      # seen before the reset, so its session is over
    result = idle_rotation.verified(db, who, attempt, state, time.time(), n, flow.clear, flow.team)
    if result["phase"] == "cleared":
        if typed_acts is not None:
            typed_acts.append(n)
        try:
            flow.log_delivery(n)
        except OSError:
            pass
