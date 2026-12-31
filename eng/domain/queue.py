"""Deterministic ordering after eligibility and reservation checks."""


class TaskQueue:
    @staticmethod
    def ordered(fits, cfg, who, deferred, leave_for_first, side_only=False, before=()):
        my_takes = set(cfg["members"][who].get("takes_first", ()))
        hard_levels = {lv for m in cfg["members"].values() for lv in m.get("takes_first", ())}

        def order(t):
            prefer = (deferred.get(str(t["id"])) or {}).get("prefer")
            return (t["member"] != who, t["level"] not in my_takes, t["level"] not in hard_levels,
                    prefer != who, t["priority"], t["id"] in leave_for_first,
                    -cfg["levels"].index(t["level"]), t["id"])

        ranked = sorted((t for t in fits if t["side"] or not side_only), key=order)
        if not before:
            return ranked
        out = {}

        def place(t):
            """The tasks that the lead put before this one come directly ahead of it. The pairs have no cycle."""
            if t["id"] not in out:
                for first in ranked:
                    if (first["id"], t["id"]) in before:
                        place(first)
                out[t["id"]] = t

        for t in ranked:
            place(t)
        return list(out.values())

    @staticmethod
    def pick_for(fits, cfg, who, deferred, leave_for_first, side_only=False):
        return next(iter(TaskQueue.ordered(fits, cfg, who, deferred, leave_for_first, side_only)), None)
