"""Batch lead notices and decide when to emit a check-in."""
from collections.abc import Callable
from dataclasses import dataclass

from domain.clock import mins
from domain.notice import notice
from domain.team import called
from engine.free_members import busy_with_work
from engine.idle_holds import idle_ok_state
from engine.lead_items import link_checkin
from store import loop_activity, loop_notices, loop_tasks, reviews
from store.state import value


@dataclass(frozen=True)
class Checkins:
    """Collect notices and deliver lead check-ins on the existing cadence."""

    log: Callable
    line_of: Callable
    in_quiet_time: Callable
    free_members_info: Callable
    thin_list_info: Callable
    assignable_ready_count: Callable
    free_lacks_decision: Callable
    actionable_tasks: Callable
    of_idle_ok_tasks: Callable
    deferred_tasks_summary: Callable
    unblock_hint: Callable
    away_line: Callable
    decide: Callable
    format: Callable
    free_wait: int
    free_again: int
    p1_wait: int
    later: int
    lead_quiet: int
    soon: int
    settle: int
    max_lines: int
    save_line: str
    clear_line: str

    def free_timings(self, cfg):
        """(first_notice_seconds, repeat_seconds) for free members, from config or defaults."""
        lim = cfg.get("limits", {})
        wait = lim["free_wait_minutes"] * 60 if "free_wait_minutes" in lim else self.free_wait
        again = lim["free_again_minutes"] * 60 if "free_again_minutes" in lim else self.free_again
        return wait, again

    def collect_batch(self, db, notices, now):
        """Splits ACT notices from lead notices; stores new lead notices in the pending batch. Returns ACT notices."""
        acts, batch, seen = [], list(value(db, "batch") or []), set(value(db, "seen") or ())
        existing = set(loop_notices.keys(db))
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
            self.log(now, self.line_of(n))
            changed = True
        if changed:
            value(db, "batch", batch)
            value(db, "seen", sorted(seen))
        return acts

    def decide_notify(self, db, cfg, states, now):
        """Decide whether action is urgent or a summary is due."""
        batch = list(value(db, "batch") or [])
        urgent = [b for b in batch if b["mark"] == "NOW"]
        collected = [b for b in batch if b["mark"] != "NOW"]
        free_wait, free_again = self.free_timings(cfg)
        idle_ok, expired = idle_ok_state(db, cfg, now)
        free_list, free_skipped = self.free_members_info(db, cfg, states, now)
        thin = self.thin_list_info(db, cfg, states, now)
        free_ids = {f["who"] for f in free_list}
        still_expired = expired & free_ids
        if still_expired != expired:
            value(db, "idle_ok_expired", sorted(still_expired))
        raw_free_told = value(db, "free_told") or {}
        free_told = self._retained_free_told(db, cfg, now, free_ids, raw_free_told)
        free_long = [f for f in free_list if f["idle"] >= free_wait or f["who"] in still_expired]
        fresh = [f for f in free_long if f["who"] in still_expired or now - free_told.get(f["who"], -free_again) >= free_again]
        free_trigger = self._free_trigger(db, cfg, states, now, free_list, free_long, fresh, thin, free_again)
        prev_last = value(db, "checkin_last") or {}
        prev_free = set((prev_last.get("free") or {}).keys())
        new_free = [f for f in free_long if f["who"] not in prev_free]
        free_out = sorted(free_list if free_trigger else free_long, key=lambda f: (-f["idle"], f["who"]))
        snapshot = dict(at=now, free={f["who"]: f["idle"] for f in free_out},
                        ready=loop_tasks.ids_in_state(db, "READY"), done=loop_tasks.ids_in_state(db, "DONE"))
        if free_told != raw_free_told:
            value(db, "free_told", free_told)
        ages = [now - b["at"] for b in batch] + [f["idle"] for f in free_out]
        base = dict(notify=False, reason=None, skip_reason=None, wait_key=None, urgent=urgent,
                    collected=collected, free=free_out, free_urgent=bool(free_trigger), told=free_told,
                    idle_ok=idle_ok, expired_told=[f["who"] for f in free_out if f["who"] in still_expired],
                    idle_ok_tasks=self.of_idle_ok_tasks(db, cfg, states, now), thin=thin, oldest=max(ages, default=0),
                    count=len(batch) + len(free_out) + bool(thin and free_trigger), snapshot=snapshot)
        if urgent:
            return {**base, "notify": True, "reason": urgent[0]["text"]}
        trigger, skip = self._summary_trigger(db, cfg, now, collected, new_free, prev_last,
                                              free_trigger, free_list, free_skipped)
        if not trigger:
            return {**base, "skip_reason": skip}
        return {**base, **self._schedule_checkin(db, cfg, now, trigger)}

    def _retained_free_told(self, db, cfg, now, free_ids, raw_free_told):
        """A context clear can briefly hide a free member from the current observations."""
        free_told = {}
        for who, at in raw_free_told.items():
            if who in free_ids:
                free_told[who] = at
            elif who in cfg["members"] and not busy_with_work(db, who):
                ctx_at = loop_notices.latest_typed(db, who, self.save_line, self.clear_line)
                if ctx_at and now - ctx_at <= self.settle:
                    free_told[who] = at
        return free_told

    def _free_trigger(self, db, cfg, states, now, free_list, free_long, fresh, thin, free_again):
        active_count = sum(not m.get("out") for m in cfg["members"].values())
        ready_count = self.assignable_ready_count(db, cfg)
        half_team_free = (
            active_count and len(free_long) * 2 >= active_count and fresh and ready_count == 0
            and not self.in_quiet_time(cfg, now)
        )
        thin_queue = bool(thin) and bool(fresh) and not self.in_quiet_time(cfg, now)
        decision_free = self.free_lacks_decision(db, cfg, states, fresh, now, free_again)
        if half_team_free or thin_queue:
            ordered = sorted(free_list, key=lambda f: (-f["idle"], f["who"]))
            names = ", ".join(called(cfg, f["who"]) for f in ordered)
        if half_team_free:
            return f"half team free ({len(free_long)}/{active_count}, nothing READY: {names})"
        if decision_free:
            waiting = ", ".join(called(cfg, w) for w in decision_free)
            return f"free member lacks decision ({waiting})"
        if thin_queue:
            return f"fewer READY tasks ({thin[0]}) than free members ({thin[1]}): {names}"
        return None

    def _summary_trigger(self, db, cfg, now, collected, new_free, prev_last, free_trigger, free_list, free_skipped):
        if free_trigger:
            return free_trigger, None
        for item in collected:
            age = now - item["at"]
            if age >= self.p1_wait and item["task"] and item["text"].startswith(("DONE:", "GO:", "RED:", "NO GO:")):
                p1 = loop_tasks.priority_dependents(db, item["task"])
                if p1:
                    return f"priority 1 task {p1[0]} waits for result ({mins(age)})", None
        oldest_collected = max((now - b["at"] for b in collected), default=0)
        oldest_new_free = max((f["idle"] for f in new_free), default=0)
        oldest_change = max(oldest_collected, oldest_new_free)
        last_at = prev_last.get("at", 0)
        since_last = (now - last_at) if last_at else oldest_change
        summary_wait = min(oldest_change, since_last)
        has_change = bool(collected) or bool(new_free)
        if has_change and summary_wait >= self.later:
            return f"summary ({mins(summary_wait)} since change)", None
        if free_skipped:
            who, reason = free_skipped[0]
            return None, f"{called(cfg, who)} has {reason}"
        if has_change:
            return None, f"collecting ({len(collected)} items, {len(new_free)} new free, oldest {mins(oldest_change)})"
        if free_list:
            return None, f"free member {called(cfg, free_list[0]['who'])} (summary only)"
        return None, None

    def _schedule_checkin(self, db, cfg, now, trigger):
        last_lead = loop_activity.recent_lead_edit(db, cfg["meta"]["lead"], now - self.lead_quiet)
        if last_lead:
            return {"skip_reason": f"lead changed tasks {mins(now - last_lead)} ago"}
        soon = loop_tasks.next_running_deadline(db, now, now + self.soon)
        waited = value(db, "checkin_waited") or {}
        if soon and f"{soon['id']}:{int(soon['due'])}" not in waited:
            key = f"{soon['id']}:{int(soon['due'])}"
            return {"skip_reason": f"task {soon['id']} due in {mins(soon['due'] - now)}, waiting once", "wait_key": key}
        return {"notify": True, "reason": trigger}

    def format_checkin(self, db, cfg, d, now):
        """One consolidated notice, at most CHECKIN_LINES short lines, grouped: decide, give work, know, idle-ok/out, self."""
        def item_line(b):
            who = called(cfg, b["member"]) if b["member"] else ""
            task = f"task {b['task']}:" if b["task"] else ""
            return " ".join(x for x in (who, task, b["text"]) if x)

        pending = reviews.pending(db)
        def needs_decision(b):
            return b["text"].startswith(("RED:", "RED (")) or b.get("key") in pending

        decisions = d["urgent"] + [b for b in d["collected"] if needs_decision(b)]
        decide = [item_line(b) for b in decisions]
        give = []
        if d["free"] and d.get("free_urgent"):
            give = [f"{called(cfg, f['who'])} free {mins(f['idle'])} ({f['why']}, levels: {', '.join(f['levels'])})"
                    for f in d["free"]]
            for t, _, why in self.actionable_tasks(db, cfg, [f["who"] for f in d["free"]], now)[:5]:
                give.append(f"task {t['id']} (P{t['priority']}, {t['level']}): {t['title'][:50]} ({why})")
            deferred = self.deferred_tasks_summary(db, now)
            if deferred:
                give.append(deferred)
            hint = self.unblock_hint(db, cfg, d["free"])
            if hint:
                give.append(hint)
            if d["thin"]:
                give.append(f"thin list: {d['thin'][0]} READY for {d['thin'][1]} free")
        elif d["free"]:
            summary = ", ".join(f"{called(cfg, f['who'])} ({mins(f['idle'])}, {f['why']})" for f in d["free"])
            give.append(f"free: {summary}")
        for hint_line in d.get("idle_ok_tasks", [])[:3]:
            give.append(hint_line)
        know = [item_line(b) for b in d["collected"] if not needs_decision(b)]
        away = None if d.get("superseded") else self.away_line(cfg, d.get("idle_ok", {}))
        tail = ([away] if away else []) + [d.get("activity") or self._activity(db)]
        lines = []
        for head, group in (("decide", decide), ("give work", give), ("know", know)):
            for i, text in enumerate(group):
                lines.append(f"{head}: {text}" if i == 0 else f"  {text}")
        if len(lines) + len(tail) > self.max_lines:
            keep_n = max(1, self.max_lines - len(tail) - 1)
            more = len(lines) - keep_n
            lines = lines[:keep_n] + [f"... and {more} more in loop.log"]
            decisions = decisions[:keep_n]
        d["visible_decisions"] = decisions
        lines.extend(tail)
        return "\n".join(lines)

    @staticmethod
    def _activity(db):
        since = (value(db, "checkin_last") or {}).get("at", 0)
        done_self = loop_notices.delivery_counts(db, since)
        total_self = sum(r[1] for r in done_self)
        parts = ", ".join(f"{r[1]} {r[0]}" for r in done_self)
        return f"self: AEM did {total_self} acts" + (f" ({parts})" if parts else "")

    def refresh(self, db, cfg, now, *, superseded=False, delivering=False):
        """Only the latest unread check-in carries availability. Keep independent events and act counts."""
        last = value(db, "checkin_last") or {}
        pending = last.get("pending")
        if not pending:
            return
        row = loop_notices.by_key(db, pending["key"])
        if not row or row["told"] is not None:
            return
        events = pending["urgent"] or pending["collected"]
        if events and not (superseded or delivering):
            return  # These events still warrant a wake. Rebuild the text only at delivery.
        d = dict(pending, free=[], superseded=superseded)
        if not superseded:
            states = {w: s for w, s in (value(db, "states") or {}).items() if w in cfg["members"]}
            d["idle_ok"], expired = idle_ok_state(db, cfg, now)
            free, _ = self.free_members_info(db, cfg, states, now)
            wait, _ = self.free_timings(cfg)
            d["free"] = sorted((f for f in free if d["free_urgent"] or f["idle"] >= wait or f["who"] in expired),
                               key=lambda f: (-f["idle"], f["who"]))
        if not d["free"] and not events:
            loop_notices.mark_told(db, row["id"], now)
            return
        if not superseded:
            if not delivering:
                return
            d["thin"] = self.thin_list_info(db, cfg, states, now)
            d["idle_ok_tasks"] = self.of_idle_ok_tasks(db, cfg, states, now)
        text = self.format(db, cfg, d, now)
        if text != row["text"]:
            link_checkin(db, pending["key"], d["visible_decisions"])
            loop_notices.revise(db, row["id"], text)
        if d["free"]:
            current = {f["who"]: f["idle"] for f in d["free"]}
            value(db, "free_told", {**(value(db, "free_told") or {}), **dict.fromkeys(current, now)})
            value(db, "checkin_last", {**last, "free": current})
            if expired.intersection(current):
                value(db, "idle_ok_expired", sorted(expired.difference(current)))

    def checkin(self, db, cfg, states, now):
        """Applies decide_notify: logs skips once, or emits one consolidated check-in notice and logs the batch."""
        d = self.decide(db, cfg, states, now)
        if not d["notify"]:
            if d["wait_key"]:
                waited = dict(value(db, "checkin_waited") or {})
                waited[d["wait_key"]] = now
                value(db, "checkin_waited", waited)
            if d["skip_reason"] and value(db, "checkin_skip") != d["skip_reason"]:
                value(db, "checkin_skip", d["skip_reason"])
                self.log(now, f"SKIP checkin: {d['skip_reason']}")
            return None, d
        self.refresh(db, cfg, now, superseded=True)
        d["activity"] = self._activity(db)
        text = self.format(db, cfg, d, now)
        seq = (value(db, "checkin_seq") or 0) + 1
        key = f"checkin {seq}"
        link_checkin(db, key, d["visible_decisions"])
        value(db, "checkin_seq", seq)
        value(db, "batch", [])
        value(db, "free_told", {**d["told"], **{f["who"]: now for f in d["free"]}})
        if d.get("expired_told"):
            rem = [w for w in (value(db, "idle_ok_expired") or []) if w not in d["expired_told"]]
            value(db, "idle_ok_expired", rem)
        value(db, "checkin_skip", "")
        if d["free"] or d["idle_ok"] or any(m.get("out") for m in cfg["members"].values()):
            d["snapshot"]["pending"] = dict(key=key, urgent=d["urgent"], collected=d["collected"],
                                             free_urgent=d["free_urgent"], activity=d["activity"])
        value(db, "checkin_last", d["snapshot"])
        self.log(now, f"BATCH {d['count']} items, oldest {mins(d['oldest'])}, reason: {d['reason']}")
        return notice("NOW", key, None, None, text, "lead"), d
