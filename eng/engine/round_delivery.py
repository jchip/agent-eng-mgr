"""Schedule checked sends and direct typing for a round."""

import threading

from store import loop_notices
from store.state import value
from . import idle_rotation


def deliver(data, team, signs, placed, is_codex, is_agy, uses_send, prepare_send, keep, run_send, act, /,
            cfg, states, seat, restarted, acts_found, now):
    acts_by_member = {}
    for n in acts_found:
        if n["types"]:
            acts_by_member.setdefault(n["member"], []).append(n)
    for who, cands in acts_by_member.items():
        if cfg["members"].get(who, {}).get("manage_context"):
            cands.sort(key=lambda n: (n["types"] != "stop", not n["key"].startswith("hold-stop "),
                                      not n["key"].startswith((idle_rotation.SAVE, idle_rotation.CLEAR))))
    typed_acts = []
    send_jobs = collect_jobs(data, team, signs, placed, is_codex, is_agy, uses_send, prepare_send, keep,
                             cfg, states, restarted, acts_by_member, now)
    threads = []
    for job in send_jobs:
        t = threading.Thread(target=run_send, args=(job, now, typed_acts))
        t.start()
        threads.append(t)
    try:
        perform_direct(data, team, signs, placed, is_codex, is_agy, uses_send, keep, act,
                       cfg, states, seat, restarted, acts_by_member, typed_acts, now)
    finally:
        for t in threads:
            t.join()
    return typed_acts


def collect_jobs(data, team, signs, placed, is_codex, is_agy, uses_send, prepare_send, keep,
                 cfg, states, restarted, acts_by_member, now):
    send_jobs, claimed = [], set()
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
            with data() as db:
                if value(db, "mode") != "live":
                    break
                cur = placed(team(), db, seen)
                current = cur["members"].get(who, {})
                if current.get("pane") != m.get("pane"):        # it moved since the round began
                    break
                if (is_codex(m) or is_codex(current) or is_agy(m) or is_agy(current)) and (m != current or cfg["meta"].get("tmux") != cur["meta"].get("tmux")):
                    break
                is_out = bool(cur["members"].get(who, {}).get("out"))
                if who in cur["members"] and (not is_out or n["types"] in ("save", "clear", "end-wait", "restart")):
                    job, notices = prepare_send(db, cur, states[who], n["key"])
                    keep(db, notices, now)
                    if job:
                        if n["task"]:
                            claimed.add(n["task"])
                        send_jobs.append(job)
                        break
            if not (n["key"].startswith("remind ") or (m.get("manage_context") and n["types"] == "stop")):
                break
    return send_jobs


def perform_direct(data, team, signs, placed, is_codex, is_agy, uses_send, keep, act,
                   cfg, states, seat, restarted, acts_by_member, typed_acts, now):
    for who, cands in acts_by_member.items():
        m = cfg["members"].get(who, {})
        if who in restarted or is_codex(m) or is_agy(m):
            continue
        for n in cands:
            if uses_send(m, n["types"]):
                continue
            seen = signs(cfg)
            with data() as db:                      # it holds the lock while it types: after a switch nothing comes
                if value(db, "mode") != "live":
                    break
                cur = placed(team(), db, seen)      # as it is now: eng out waits for the same lock
                if cur["members"].get(who, {}).get("pane") != m.get("pane"):
                    break
                is_out = bool(cur["members"].get(who, {}).get("out"))
                if who not in cur["members"] or (is_out and n["types"] not in ("save", "clear", "end-wait")):
                    break
                was_typed = loop_notices.typed_at(db, n["key"])
                keep(db, act(db, cur, seat, states[who], n["key"]), now)
                now_typed = loop_notices.typed_at(db, n["key"])
            if not was_typed and now_typed:
                typed_acts.append(n)
                break
            if not (n["key"].startswith("remind ") or (m.get("manage_context") and n["types"] == "stop")):
                break
