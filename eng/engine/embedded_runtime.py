"""One local adapter per engine, inside the existing team lock."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
import time
import uuid

from agents import embedded, remote_display
from domain.assistants import member as assistant
from domain.errors import No
from store.state import read, value
from . import send_claims, supervisor
from .round_observation import RoundStart

_current = ContextVar("embedded", default=None)
KEY = "embedded"


def lifecycle():
    """Use the same local capability with or without a running dashboard or engine."""
    channel = _current.get()
    # Keep the caller's authorization and database lock through the operation.
    return channel.lifecycle if channel is not None else embedded.local_lifecycle


def owns(db, generation):
    return (read(db, KEY) or {}).get("generation") == generation


def _start(db):
    previous = read(db, KEY) or {}
    state = dict(id=previous.get("id") or uuid.uuid4().hex, generation=uuid.uuid4().hex,
                 started=time.time(), state="connecting")
    # Only the holder of the team lock can replace a generation. A reused pid proves nothing.
    wakes = read(db, "chat_wakes") or {}
    changed = False
    for entry in wakes.values():
        if entry.get("generation") and entry["status"] == "sending":
            entry["status"] = "backoff" if entry.get("phase") == "queued" else "uncertain"
            changed = True
    if changed:
        value(db, "chat_wakes", wakes)
    value(db, KEY, state)
    return state


@contextmanager
def active(data, folder, factory, lock=None):
    channel = _current.get()
    if channel is not None:
        yield channel
        return
    if lock is None:  # A single direct round has the same exclusion as the long-running engine.
        with supervisor.team_lock(folder()) as held, active(data, folder, factory, held) as channel:
            yield channel
        return
    with data() as db:
        state = _start(db)
    try:
        with factory(state["id"], state["generation"]) as channel:
            token = _current.set(channel)
            try:
                yield channel
            finally:
                _current.reset(token)
    finally:
        with data() as db:
            if owns(db, state["generation"]):
                value(db, KEY, dict(read(db, KEY), state="stopped"))


def one_round(service, build_round, sample):
    with service() as channel:
        done = build_round(channel).run()
    sample(time.time())
    return done


def start_observation(build_round, sample, data, keep, /, channel, pulse, workers=None):
    """Start a round on this thread and observe on the adapter's. Returns the future and how to apply it, or two Nones."""
    if workers is not None and not workers.recovered:
        with data() as db:
            send_claims.recover(db, channel.generation, keep, time.time())
        workers.recovered = True
    round_ = build_round(channel) if workers is None else build_round(channel, workers)
    start = round_.start()
    if not isinstance(start, RoundStart):
        sample(time.time())
        return None, None

    def apply(result):
        round_.apply(start, result)
        sample(time.time())

    return channel.submit_observation(partial(round_.observe, start), pulse), apply


def observed(db, now):
    channel = _current.get()
    if channel:
        if not owns(db, channel.generation):
            raise No("embedded adapter replaced")
        value(db, KEY, dict(read(db, KEY), state="connected", updated=now))


def snapshot(db, cfg, states, now):
    """Public projection for the local dashboard. Remote connector names have a separate namespace."""
    saved = read(db, KEY)
    if not saved:
        return {}
    state = saved["state"]
    if state != "stopped" and not 0 <= now - saved.get("updated", saved["started"]) <= remote_display.STALE:
        state = "disconnected"
    remote = {who for binding in cfg.get("remotes", {}).values() for who in binding["members"]}
    members = {}
    live = read(db, "mode") == "live"
    wakes = read(db, "chat_wakes") or {}
    for who, member in cfg["members"].items():
        if who in remote:
            continue
        seen = states.get(who, {}) if state == "connected" else {}
        row = remote_display.member(dict(seen, assistant=member.get("agent", "claude"), percent=seen.get("context_left")))
        for key in ("pane", "terminal", "pid"):
            row.pop(key)
        status = wakes.get(who, {}).get("status")
        row["delivery"] = {"sending": "pending", "uncertain": "uncertain"}.get(status)
        sender = member.get("answer_send") or member.get("send") or not (assistant(member).external or member.get("state"))
        row["actions"] = ["inbox"] if live and sender and not member.get("out") and seen.get("state") == "idle" else []
        members[who] = row
    return dict(saved, state=state, connector="embedded", host="this host", members=members, contact=saved.get("updated"),
                version=remote_display.VERSION, team=cfg["meta"]["project"])
