"""Durable one-way fence around a round sender's external effect."""
import time

from domain.notice import notice
from store.loop_notices import by_id, mark_typed
from store.state import value


KEY = "round_send_claims"


def claimed(db, notice):
    return str(notice["id"]) in (value(db, KEY) or {})


def arm(db, notice, generation):
    claims = value(db, KEY) or {}
    key = str(notice["id"])
    if key in claims:
        return False
    value(db, KEY, {**claims, key: generation})
    mark_typed(db, notice["id"], time.time())
    return True


def release(db, notice, generation):
    claims = value(db, KEY) or {}
    key = str(notice["id"])
    if claims.get(key) != generation:
        return False
    del claims[key]
    value(db, KEY, claims)
    return True


def recover(db, generation, keep, now):
    for key, armed_generation in (value(db, KEY) or {}).items():
        if armed_generation != generation and (row := by_id(db, key)):
            uncertain(db, row, keep, now)


def uncertain(db, action, keep, now):
    keep(db, [notice("NOW", "uncertain delivery " + action["key"], action["member"], action["task"],
                     "Delivery may have arrived. AEM will not send the same command again.", "lead")], now)
