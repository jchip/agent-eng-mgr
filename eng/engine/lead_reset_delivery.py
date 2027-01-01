"""Execute a claimed lead checkpoint without retaining the writer lock."""
from domain.team import lead_pane
from domain.values import ActionKind as Action
from store.state import SERVER_PIN, read, value
from .delivery_workers import inline, transaction
from .lead_reset_state import guard, identity, recent, valid_file


def deliver(reset, who, seen, now, claim, owner):
    cfg, previous, action, item, active = claim

    def authorized(db):
        current_guard = guard(db, who)
        permit = (not current_guard.get("active") if action == Action.LEAD_RESTORE
                  else current_guard == item["guard"] and recent(item, now()))
        return (permit and read(db, "mode") == "live" and read(db, "lead_send_active") == active
                and now() < active["until"] and reset.team() == cfg and lead_pane(cfg, who) == seen["pane"]
                and (action == Action.LEAD_SAVE or valid_file(item)))

    def ready():
        pin = transaction(reset.data, owner, lambda db: read(db, SERVER_PIN) if authorized(db) else None)
        if not pin or reset.server(cfg) != pin:
            return False
        current = reset.observe(cfg, who, seen["pane"], reset.seats(cfg), pin)

        def check(db):
            return (authorized(db) and read(db, SERVER_PIN) == pin and identity(current) == identity(seen)
                    and reset._action(db, cfg, who, current, previous, now()) == action)

        return transaction(reset.data, owner, check)

    try:
        line = reset.line(action, who)
        verify = lambda: transaction(reset.data, owner, authorized)
        result = reset.send(cfg, who, seen, line, ready, verify) if ready() else "blocked"
    except Exception:
        if owner is inline:
            raise
        result = "uncertain"

    def finish(db):
        if read(db, "lead_send_active") != active:
            return False
        if now() < active["until"] or result != "blocked":
            reset._finish(db, who, previous, item, action, result, now())
        value(db, "lead_send_active", {})
        return result != "blocked"

    return transaction(reset.data, owner, finish)
