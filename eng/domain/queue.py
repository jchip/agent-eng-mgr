"""Deterministic ordering after eligibility and reservation checks."""


class TaskQueue:
    @staticmethod
    def ordered(fits, cfg, who, deferred, leave_for_first, side_only=False):
        my_takes = set(cfg["members"][who].get("takes_first", ()))
        hard_levels = {lv for m in cfg["members"].values() for lv in m.get("takes_first", ())}

        def order(t):
            prefer = (deferred.get(str(t["id"])) or {}).get("prefer")
            return (t["member"] != who, t["level"] not in my_takes, t["level"] not in hard_levels,
                    prefer != who, t["priority"], t["id"] in leave_for_first,
                    -cfg["levels"].index(t["level"]), t["id"])

        return sorted((t for t in fits if t["side"] or not side_only), key=order)

    @staticmethod
    def pick_for(fits, cfg, who, deferred, leave_for_first, side_only=False):
        return next(iter(TaskQueue.ordered(fits, cfg, who, deferred, leave_for_first, side_only)), None)
