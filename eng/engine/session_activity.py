"""Load session history, evaluate observations and persist the round's evidence."""
from dataclasses import asdict
import time

from domain.session import Reading, SessionEvidence
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.state import value
from . import codex_reset

KEY = "session_work"


def _saved(db):
    return value(db, KEY) or {"members": {}, "worked": []}


def _evaluate(db, saved, who, s, now):
    item = SessionEvidence(**saved["members"].get(who, {}))
    reading = Reading(now, s.get("session"), s.get("agent"), s.get("session_started_at"), s.get("user_prompt"))
    rotation = (value(db, "idle_rotation") or {}).get(who, {})
    clear = (value(db, "clear_contexts") or {}).get(who, {})
    reset = max(clear.get("confirmed", 0), loop_notices.latest_typed(db, who, Action.RESTART))
    if rotation.get("phase") == "cleared" and rotation.get("key"):
        reset = max(reset, rotation["epoch"])
    sent = loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART)
    if codex_reset.pending(rotation, reading.agent):
        sent = max(sent, rotation.get("claimed", rotation["at"]))
        if s.get("_codex_start") and reading.prompt is not True:
            reading = Reading(now, reading.session, reading.agent, s["_codex_start"], False)
        # Don't attach old anonymous work to a first, as yet undated, footer.
        if not item.session and reading.started is None and reading.prompt is not True:
            reading = Reading(now, agent=reading.agent, prompt=reading.prompt)
    elif rotation.get("phase") == "clearing":
        sent = max(sent, rotation["at"])
    return item.observe(reading, latest=loop_activity.latest_member_work(db, who),
                        reset=reset, sent=sent, worked=saved["worked"])


def fresh(db, who, s):
    """True for fresh, False for used and None for unknown history."""
    _, status, _ = _evaluate(db, _saved(db), who, s, time.time())
    return status.value


def worked(db, who):
    """Record that AEM gave this member a task, new or already running."""
    saved = _saved(db)
    saved["members"][who] = {**saved["members"].get(who, {}), "work": time.time()}
    value(db, KEY, saved)


def observe(db, states, now):
    """Keep the evidence of this round. Prompts themselves never reach the runtime state."""
    saved = _saved(db)
    codex_reset.preserve_legacy(db, states, saved, now)
    for who, s in states.items():
        if type(s.get("user_prompt")) is not bool:
            s.pop("user_prompt", None)
        item, _, worked_ids = _evaluate(db, saved, who, s, now)
        saved["members"][who] = asdict(item)
        saved["worked"] = list(worked_ids)
    value(db, KEY, saved)
