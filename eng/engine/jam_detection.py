"""Observe lock queues and members waiting for work to progress."""
from collections.abc import Callable
from dataclasses import dataclass
import fnmatch
import os
import subprocess

from domain.clock import mins
from domain.notice import notice
from domain.team import called
from store.queue import running
from store.state import value
from . import ready_assignment, task_activity


def ps_secs(text):
    d, _, rest = text.rpartition("-")
    parts = [int(x) for x in rest.split(":")]
    return int(d or 0) * 86400 + sum(x * 60 ** i for i, x in enumerate(reversed(parts)))


def find_queues(cfg, min_age, parse_age):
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
            secs = parse_age(age)
        except ValueError:
            continue
        if secs < min_age:
            continue
        entry = by_lock.setdefault(lock, dict(lock=lock, pids=[], longest=0))
        entry["pids"].append(int(pid))
        entry["longest"] = max(entry["longest"], secs)
    return list(by_lock.values())


@dataclass(frozen=True)
class JamDetection:
    """Observe wait history and report jams to the lead."""

    find_queues: Callable
    pick: Callable
    assign_side: Callable
    log: Callable
    external: Callable
    never_type: Callable
    next_line: str
    wait_rounds: int
    wait_mostly: int
    worth: int
    spin_turns: int
    spin_turn: int
    spin_window: int

    def of_jams(self, db, cfg, states, seat, now, *, queues=None):
        """Detects lockf queues, mostly-waiting members, and short-turn spinning. Returns LATER notices for the batch."""
        queues = self.find_queues(cfg) if queues is None else queues
        pane_lock = self._queue_panes(db, queues, seat)
        out, combined_locks = self._member_notices(db, cfg, states, now, pane_lock)
        if combined_locks:
            batch = [b for b in (value(db, "batch") or [])
                     if not (b["key"].startswith("queue ") and b["key"].split(" ", 2)[1] in combined_locks)]
            value(db, "batch", batch)
        return out + self._queue_notices(db, queues, combined_locks, now)

    def _queue_panes(self, db, queues, seat):
        active_locks = {q["lock"] for q in queues}
        # Drop stale queue items from pending batch if their queue is gone
        batch = list(value(db, "batch") or [])
        trimmed = [b for b in batch if not b["key"].startswith("queue ") or b["key"].split(" ", 2)[1] in active_locks]
        if len(trimmed) != len(batch):
            value(db, "batch", trimmed)
        pane_lock = {}
        if seat:
            for q in queues:
                for pid in q["pids"]:
                    at, _ = seat(pid)
                    if at:
                        pane_lock[at] = q["lock"]
        return pane_lock

    def _sample_history(self, db, now):
        hist = dict(value(db, "wait_hist") or {})
        last_sample = value(db, "wait_sample_at")
        sample = last_sample is None or not 0 <= now - last_sample < 60
        if sample:
            if last_sample is not None and now < last_sample:
                hist = {}
            value(db, "wait_sample_at", now)
        return hist, sample

    def _member_notices(self, db, cfg, states, now, pane_lock):
        untils = value(db, "untils") or {}
        escalated = {item["member"] for item in (value(db, task_activity.KEY) or {}).values() if item.get("shell")}
        hist, sample = self._sample_history(db, now)
        out = []
        combined_locks = set()
        for who, s in states.items():
            m = cfg["members"][who]
            if m.get("out"):
                continue
            mine = running(db, who)
            waiting_known = bool(
                mine and (
                    untils.get(str(mine["id"]))
                    or (mine["not_before"] and mine["not_before"] > now)
                    or (s.get("timer_end") and s["timer_end"] > now)
                )
            )
            h = (hist.get(who) or []) + ([1 if (mine and not waiting_known and s["state"] != "busy") else 0] if sample else [])
            h = h[-self.wait_rounds:]
            hist[who] = h
            if mine and len(h) == self.wait_rounds and sum(h) >= self.wait_mostly:
                lock = pane_lock.get(m.get("pane"))
                msg = f"mostly waits ({sum(h)}/{self.wait_rounds} rounds) on task {mine['id']}"
                if lock:
                    msg += f", in queue at {os.path.basename(lock)}"
                active_log_wait = str(mine["id"]) in untils
                if self._mostly_waits(db, cfg, who, m, s, mine, msg, now, out,
                                      offer_side=not active_log_wait, escalated=who in escalated) and lock:
                    combined_locks.add(lock)
            if s.get("used", 0) >= self.worth and s.get("short_turns", 0) > self.spin_turns and s.get("all_short"):
                out.append(notice("LATER", f"spin {who} {int(now // 3600)}", who, mine and mine["id"],
                                  f"{s['short_turns']} short turns (<{self.spin_turn}s) in {mins(self.spin_window)} with {s['used'] // 1000}k context",
                                  "lead"))
        value(db, "wait_hist", hist)
        return out, combined_locks

    def _mostly_waits(self, db, cfg, who, m, s, mine, msg, now, out, *, offer_side, escalated):
        if m.get("waits_ok"):
            key = f"waits_ok {who} {mine['id']} {int(now // 3600)}"
            prev_waits = value(db, "jam_log_waits")
            waits_logged = dict(prev_waits) if isinstance(prev_waits, dict) else {}
            if waits_logged.get(who) != key:
                waits_logged[who] = key
                value(db, "jam_log_waits", waits_logged)
                self.log(now, f"WAITS ok: {called(cfg, who)} {msg}")
        elif not escalated:
            out.append(notice("LATER", f"mostly_waits {who} {mine['id']} {int(now // 3600)}",
                              who, mine["id"], msg, "lead"))
        # Offer a fitting READY side task (without machine conflict) to a mostly-waiting member
        side = self.pick(db, cfg, who, side_only=True)[0] if offer_side else None
        if side and s["state"] in ("idle", "shell"):
            allow_shell = s["state"] == "shell"
            if not self.never_type(db, who, s["state"], allow_shell=allow_shell, what=self.next_line):
                if not self.external(m) or m.get("send"):
                    side = self.assign_side(db, cfg, who, now) if value(db, "mode") == "live" else side
                    if side and not any(n["types"] and n["task"] == side["id"] for n in out):
                        base = f"side {who} {side['id']}"
                        key = ready_assignment.key(db, who, side["id"], base)
                        if key == base:
                            key = f"{base} {int(now // 3600)}"
                        out.append(notice("ACT", key, who, side["id"],
                                          f"mostly waits on task {mine['id']}, side task {side['id']} fits", "", self.next_line))
        return not escalated and not m.get("waits_ok")

    def _queue_notices(self, db, queues, combined_locks, now):
        out = []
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
                        self.log(now, f"QUEUE ok: {summary}")
                else:
                    out.append(notice("LATER", f"queue {q['lock']} {int(now // 3600)}", None, None,
                                      f"{summary}; low load, can open a second lane", "lead"))
        return out
