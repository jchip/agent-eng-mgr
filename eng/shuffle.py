"""New names, windows, members: aem team plan, apply and back. Everything in the database hangs on a member's fixed id,
the key in team.json, so a new name moves nothing. The loop then types /rename where a session has another name."""
import json, os, time
from dataclasses import dataclass
from typing import Callable

from engine import chat, lead_cache, remote_hub
from agents.terminal_observe import name as terminal_name
from domain.errors import No
from domain.idle_cache import compact_notes
from domain.model_roles import assign_roles
from domain.shuffle_plan import member, heard_of
from domain.team import called, lead_only
from domain.terminal import endpoint
from store import shuffle as roster_store
from store.db import folder, get, note, put
from store.machines import MachineRepo
from store.state import SERVER_PIN, read, value

import team_windows, window

BEFORE = "team.before.json"


@dataclass(frozen=True)
class ShuffleSource:
    data: Callable
    faults: Callable
    missed: Callable
    team: Callable
    write: Callable
    invalidate_models: Callable
    placed: Callable
    remember_server: Callable
    external: Callable
    pin: Callable
    tops: Callable
    clear_messages: Callable
    misfit: Callable


_source = None


def bind(source):
    global _source
    _source = source


def _configured():
    if _source is None:
        raise No("changing the team needs AEM startup")
    return _source


class Planned(Exception):
    """Ends the transaction of a plan: nothing was changed."""


def plan(who, text): return shuffle(who, text, False)
def apply(who, text): return shuffle(who, text, True)


def back(who):
    """The team before the last apply. Who is out now stays out."""
    try:
        with open(os.path.join(folder(), BEFORE), encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        raise No("there was no aem team apply yet") from None
    now = _configured().team()["members"]
    for i, m in cfg["members"].items():
        if i in now:
            m.pop("out", None)
            m.update({"out": now[i]["out"]} if now[i].get("out") else {})
    return shuffle(who, json.dumps(cfg), True)


def shuffle(who, text, do):
    source = _configured()
    cfg, hands = _parse(text)
    lead_only(source.team(), who, "change the team")
    wrong = source.faults(cfg)
    _check(wrong)
    try:
        with source.data() as db:
            old = source.team()
            lead_only(old, who, "change the team")
            cfg = assign_roles(cfg, previous=old["members"])
            out, moves = _plan(source, db, old, cfg, hands, wrong)
            if not do:
                raise Planned
            _save(source, db, old, cfg, who, out)
    except Planned:
        return "\n".join(["PLAN, nothing was changed"] + (out or ["the team is the same"]) + compact_notes(cfg))
    pin = window.server(cfg)
    window.move(cfg, moves)
    now = source.placed(cfg)
    window.title(now, pin=pin)
    left = [f"NOT MOVED: window of {called(cfg, i)}" for i in window.wanted(now)[0]]
    left += [f"NOT FOUND: {called(cfg, i)}: {why}" for i, why in now["lost"].items() if not cfg["members"][i].get("out")]
    return "\n".join(["DONE. The way back: aem team back"] + (out or ["the team is the same"]) + left + compact_notes(cfg))


def reshuffle(who, do=False, loop_pane=None):
    """Puts the team's windows first, in one order, and keeps their numbers in team.json."""
    source = _configured()
    lead_only(source.team(), who, "change the team")
    cfg = source.team()
    now = source.placed(cfg)
    if loop_pane:
        saved = cfg["meta"].get("loop_pane")
        if saved and saved != loop_pane:
            raise No(f"meta.loop_pane is {saved}, not {loop_pane}. If the loop moved, change it first: aem config")
        now["meta"]["loop_pane"] = loop_pane
    with source.data() as db:
        pin = read(db, SERVER_PIN)
        if pin and pin != window.server(cfg):
            raise No(f"{terminal_name(cfg)} restarted, so the panes may be others now. Confirm them first: aem config")
        if do:
            lead_cache.require_free(db)
        if source.team() != cfg:
            raise No("the settings changed meanwhile. Run it again")
        new, lines = team_windows.reshuffle(now, do)
        changed = [line for line in lines if not line.endswith(", left out")]
        if do and changed:
            _numbers(cfg, new)
            source.write(cfg)
            _renumber_back(source, new)
            note(db, who, None, "windows in order: " + "; ".join(changed))
    head = "DONE" if do else "PLAN, nothing was changed. To do it: --apply"
    return "\n".join([head, *lines] + ([] if changed else ["the windows are in order"]))


def _numbers(cfg, new):
    for i, m in cfg["members"].items():
        if i in new["members"]:
            m.pop("window", None)
            m.update({"window": new["members"][i]["window"]} if "window" in new["members"][i] else {})


def _renumber_back(source, new):
    """aem team back brings the old names and members, but not numbers that other windows have now."""
    try:
        with open(os.path.join(folder(), BEFORE), encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return
    _numbers(cfg, new)
    source.write(cfg, BEFORE)


def _parse(text):
    try:
        cfg = json.loads(text)
        hands = cfg.pop("hands", {})
        return cfg, {i: hands[i] for i in hands}
    except (ValueError, AttributeError, TypeError) as e:
        raise No(f"this is not a team as JSON: {e}") from None


def _check(wrong):
    if wrong:
        raise No("nothing was changed\n  " + "\n  ".join(wrong))


def _plan(source, db, old, cfg, hands, wrong):
    was, new = old["members"], cfg["members"]
    for i, to in hands.items():
        if i not in was or i in new or to not in new:
            wrong.append(f"hands.{i}: must be the id of a member that leaves, to one that stays")
    _check(wrong)
    out = [line for i in {**was, **new} for line in member(i, was.get(i), new.get(i))]
    rest = {k for k in {**old, **cfg} if k != "members" and old.get(k) != cfg.get(k)}
    if rest:
        out.append(f"changed too: {', '.join(sorted(rest))}")
    for i in was:
        if i not in new:
            out += leaves(db, cfg, i, was[i]["name"], hands.get(i), wrong)
    value(db, "pins", pins(db, old, cfg))
    moves, taken = window.moves(source.placed(cfg, db))
    wrong += source.missed(db, old, cfg) + taken
    _check(wrong)
    return out, moves


def _save(source, db, old, cfg, who, out):
    lead_cache.require_free(db)
    source.invalidate_models(db, old, cfg)
    chat.remove_dropped(db, old, cfg)
    roster_store.remember_names(db, old, cfg, time.time())
    note(db, who, None, "new team: " + "; ".join(out))
    source.remember_server(db, cfg)
    source.write(old, BEFORE)
    remote_hub.rebind(db, old, cfg)
    source.write(cfg)


def pins(db, old, cfg):
    """{member: its session} for each session that has another name than its member will have. A new pane number in the
    plan says which session it is, otherwise it is the one that the member has now."""
    source = _configured()
    before, seat = source.placed(old, db)["members"], window.seats(cfg)
    here, out = source.tops(seat), {}
    moved = endpoint(old) != endpoint(cfg)
    for i, m in cfg["members"].items():
        fresh = moved or i not in before or old["members"][i].get("pane") != m.get("pane")
        pane = m["pane"] if fresh and m.get("pane") else None if moved else before.get(i, {}).get("pane")
        s = here.get(pane)
        if s and not source.external(m) and s.get("name") != m["name"]:
            out[i] = source.pin(s)
    return out


def leaves(db, cfg, i, name, to, wrong):
    """The open tasks of a member that leaves go to the member of the plan, or to anybody. A stop stays a stop."""
    source = _configured()
    out = []
    if to:
        roster_store.transfer_rules(db, i, to)
    else:
        nevers = roster_store.remove_open_exclusions(db, i)
        if nevers:
            out.append(f"{name} taken out of --never on task {', '.join(map(str, nevers))}")
    machines = MachineRepo(db)
    for t in roster_store.open_tasks(db, i):
        held = machines.held(t["id"])
        if held:
            wrong.append(f"task {t['id']} of {name} holds {', '.join(held)}: first aem free --force")
        if get(db, t["id"])["state"] == "NOGO":
            put(db, t["id"], member=None)  # The decision belongs to the lead, not a new reviewer.
            continue
        ready = dict(state="READY", due=None, note=f"{name} left. {t['note']}".strip())
        new = dict(member=to) if t["hold"] else dict(member=to, **ready)
        put(db, t["id"], **new)
        why = to and source.misfit(db, cfg, get(db, t["id"]), to)
        if why:
            wrong.append(f"task {t['id']} can't go to {called(cfg, to)}: {why}")
        out.append(f"task {t['id']} of {name} goes to {called(cfg, to) if to else 'anybody'}"
                   + (", still stopped" if t["hold"] else ""))
        note(db, "eng", t["id"], out[-1])
    source.clear_messages(db, i)
    return out


# --- what a member hears of it
def news(db, i):
    """Its own new name or the lead's, in one line, once. Nothing before the first aem team apply."""
    heard, cfg = read(db, "heard"), _configured().team()
    if heard is None or i not in cfg["members"] or heard.get(i) == heard_of(cfg, i):
        return []
    before, (name, lead) = (heard.get(i) or [None])[0], heard_of(cfg, i)
    value(db, "heard", {**heard, i: [name, lead]})
    changed = f" now (before: {before})" if before not in (None, name) else ""
    return [f"Your name is {name}{changed}. The lead is {lead}"]
