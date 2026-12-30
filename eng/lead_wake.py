"""Reaching the lead directly from the loop: types one fixed command into the lead's idle pane when notices wait."""
import os, re, time

from domain.values import ActionKind, FixedLine, PLAIN

import eng, window

RETRY_FIRST = 300               # 5 min after first try if still unread
RETRY_AGAIN = 600               # 10 min between later tries
ALARM_TRIES = 3                 # after 3 unread tries, dashboard shows red
BLOCKED_ALARM = 600             # after 10 min unable to type, dashboard shows red with reason
WAIT_ALIVE = 60                 # max seconds since eng wait's last heartbeat before it counts as dead


class LeadWake:
    """Delivers waiting lead notices by typing one fixed command into an idle lead pane."""

    @staticmethod
    def pid_alive(pid):
        """True when a process with this PID exists."""
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    @classmethod
    def waiter_alive(cls, db, now=None):
        """True only when the current eng wait has a fresh heartbeat and a living process."""
        import loop
        now = time.time() if now is None else now
        w = loop.value(db, "waiter_live")
        if not isinstance(w, dict) or not w.get("id") or w.get("id") != loop.value(db, "waiter"):
            return False
        at = w.get("at")
        if not isinstance(at, (int, float)):
            return False
        ttl = max(WAIT_ALIVE, (w.get("every") or 5) * 4)
        if not -5 <= now - at <= ttl:
            return False
        return cls.pid_alive(w.get("pid"))

    @staticmethod
    def waiting_notices(db, now=None):
        """(count, oldest_at) of unread notices waiting for the lead right now."""
        import loop
        now = time.time() if now is None else now
        mine = "told IS NULL" + (" AND types IS NULL" if loop.value(db, "mode") == "live" else "")
        rows = eng.col(db, f"SELECT at FROM notice WHERE {mine} AND (mark <> 'LATER' OR at <= ?)", now - loop.LATER)
        return (len(rows), min(rows)) if rows else (0, None)

    @staticmethod
    def due(state, now):
        """True when the next wake attempt is due (immediate on try 1, 5m after try 1, 10m after try 2+)."""
        tries = state.get("tries") or 0
        if tries == 0:
            return True
        gap = RETRY_FIRST if tries == 1 else RETRY_AGAIN
        return now - (state.get("last_at") or 0) >= gap

    @classmethod
    def status(cls, db, now=None):
        """Snapshot of lead-wake state for eng status and the dashboard."""
        import loop
        now = time.time() if now is None else now
        st = dict(loop.value(db, "lead_wake") or {})
        count, oldest = cls.waiting_notices(db, now)
        tries = st.get("tries") or 0
        gone = bool(st.get("gone"))
        alive = cls.waiter_alive(db, now)
        blocked_since = st.get("blocked_since") or 0
        blocked_why = st.get("blocked_why") or ""
        blocked = bool(blocked_since and count and not alive and now - blocked_since >= BLOCKED_ALARM)
        return {
            "tries": tries,
            "last_at": st.get("last_at") or 0,
            "gone": gone,
            "pane": st.get("pane") or "",
            "count": count,
            "oldest": oldest,
            "unanswered": bool(tries >= ALARM_TRIES and count and not alive),
            "lead_gone": gone,
            "blocked": blocked,
            "blocked_since": blocked_since,
            "blocked_why": blocked_why,
        }

    @classmethod
    def read_notices(cls, who):
        """Returns unread lead notices immediately without waiting or taking over eng wait."""
        import loop
        cfg = eng.team()
        eng.lead_only(cfg, who, "read notices")
        now = time.time()
        with eng.data() as db:
            beat = loop.value(db, "beat") or 0
            if not (beat and abs(now - beat) <= loop.DEAD and loop.value(db, "mode") != "off"):
                loop.keep(db, loop.of_reports(db, cfg, now), now)
            mine = "told IS NULL" + (" AND types IS NULL" if loop.value(db, "mode") == "live" else "")
            return [dict(r) for r in db.execute(
                f"SELECT * FROM notice WHERE {mine} ORDER BY mark = 'LATER', mark = 'ACT', id")]

    @classmethod
    def mark_read(cls, notices):
        """Marks notices as told and resets wake retries once the lead reads them."""
        import loop
        now = time.time()
        with eng.data() as db:
            for n in notices:
                db.execute("UPDATE notice SET told = ? WHERE id = ?", (now, n.get("id")))
            st = dict(loop.value(db, "lead_wake") or {})
            if st.get("tries") or st.get("last_at") or st.get("blocked_since") or st.get("blocked_why"):
                st["tries"], st["last_at"] = 0, 0
                st["blocked_since"], st["blocked_why"] = 0, ""
                loop.value(db, "lead_wake", st)

    def _record_blocked(self, now, reason):
        import loop
        with eng.data() as db:
            cur = dict(loop.value(db, "lead_wake") or {})
            if not cur.get("blocked_since"):
                cur["blocked_since"] = now
            cur["blocked_why"] = reason
            loop.value(db, "lead_wake", cur)

    def _lead_order(self, cfg, lead_panes):
        leads = [n for n in cfg["meta"].get("lead", []) if n in lead_panes]
        leads += [n for n in lead_panes if n not in leads]
        return leads

    def step(self, cfg, seat, now):
        """One loop round: track lead pane availability and type the fixed notices command when due."""
        import loop
        lead_panes = cfg["meta"].get("lead_panes") or {}
        if not lead_panes:
            return False
        with eng.data() as db:
            if loop.value(db, "mode") != "live":
                return False
            want = loop.value(db, "tmux")
            st = dict(loop.value(db, "lead_wake") or {})
        srv = window.server(cfg)
        members = {o["name"] for o in cfg["members"].values()} | set(cfg["members"])
        leads = self._lead_order(cfg, lead_panes)
        probed = []
        for name in leads:
            pane = lead_panes.get(name)
            if not pane or not PLAIN.fullmatch(name):
                continue
            probed.append((name, pane, loop.claude(pane, seat)))
        if not probed:
            return False

        # Track whether all configured lead panes are gone or their agent has ended.
        if all(info.get("state") == "gone" for _, _, info in probed):
            name, pane, _ = probed[0]
            if not st.get("gone") or st.get("pane") != pane:
                st["gone"], st["pane"] = True, pane
                with eng.data() as db:
                    loop.value(db, "lead_wake", st)
                loop.log(now, f"LEAD-GONE {name} ({pane}): lead pane is gone or its agent has ended")
            return False
        if st.get("gone"):
            back_name, back_pane, _ = next((n, p, i) for n, p, i in probed if i.get("state") != "gone")
            st["gone"], st["pane"] = False, back_pane
            with eng.data() as db:
                loop.value(db, "lead_wake", st)
            loop.log(now, f"LEAD-BACK {back_name} ({back_pane}): lead pane is back")

        with eng.data() as db:
            alive = self.waiter_alive(db, now)
            count, _ = self.waiting_notices(db, now)
            if alive or not count:
                if st.get("tries") or st.get("last_at") or st.get("blocked_since") or st.get("blocked_why"):
                    st["tries"], st["last_at"] = 0, 0
                    st["blocked_since"], st["blocked_why"] = 0, ""
                    loop.value(db, "lead_wake", st)
                return False
            if not self.due(st, now):
                return False

        if not re.fullmatch(r"[\w./-]+", eng.folder() + eng.__file__):
            self._record_blocked(now, "path has unsupported characters")
            return False
        if not srv or srv != want:
            self._record_blocked(now, "tmux restarted")
            return False

        last_why = ""
        for name, pane, info in probed:
            if info.get("state") == "gone":
                last_why = f"lead pane {pane} is gone"
                continue
            if info.get("state") == "waiting":
                last_why = f"lead pane {pane} has an open dialog"
                continue
            if info.get("name") and info["name"] in members:
                last_why = f"pane {pane} has {info['name']}'s session"
                continue
            with eng.data() as db:
                if loop.value(db, "mode") != "live" or self.waiter_alive(db, now):
                    return False
                count, _ = self.waiting_notices(db, now)
                cur = dict(loop.value(db, "lead_wake") or {})
                if not count or not self.due(cur, now):
                    return False
                current = eng.team()
                if current["meta"] != cfg["meta"] or name not in current["meta"]["lead"]:
                    last_why = "lead settings changed"
                    break
                if loop.value(db, "tmux") != want or window.server(current) != want:
                    last_why = "tmux restarted"
                    break
                members = set(current["members"]) | {m["name"] for m in current["members"].values()}
                again = loop.claude(pane, window.seats(cfg))
                if again.get("state") == "gone":
                    last_why = f"lead pane {pane} is gone"
                    continue
                if again.get("state") == "waiting":
                    last_why = f"lead pane {pane} has an open dialog"
                    continue
                if not again.get("session") or again["session"] != info.get("session"):
                    last_why = f"lead session in {pane} changed"
                    continue
                if again.get("name") and again["name"] in members:
                    last_why = f"pane {pane} has {again['name']}'s session"
                    continue
                text = FixedLine(ActionKind.WAKE_LEAD, name, program=os.path.abspath(eng.__file__), folder=eng.folder())
                recorded = []

                def record():
                    cur["tries"] = (cur.get("tries") or 0) + 1
                    cur["last_at"] = now
                    cur["gone"] = False
                    cur["pane"] = pane
                    cur["blocked_since"] = 0
                    cur["blocked_why"] = ""
                    loop.value(db, "lead_wake", cur)
                    db.execute("COMMIT")
                    recorded.append(cur["tries"])

                why = window.type_line(cfg, pane, text, before_enter=record)
                if why:
                    last_why = why
                    continue
                if not recorded:
                    record()
            loop.log(now, f"WAKE-LEAD {name} ({pane}) try {recorded[0]}: {text}")
            return True
        self._record_blocked(now, last_why or "no lead pane ready")
        return False
