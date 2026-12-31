"""Add a single window to the verified lead's current team session."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
from types import ModuleType
from typing import Callable
import uuid

from agents.adapters import adapter
from agents.terminal_launch import lifecycle
from domain.assistants import profile
from domain.config import ConfigValidator
from domain.errors import No
from domain.model_roles import MODEL_ID, assign_roles, blocked
from domain.team import lead_only
from domain.values import ActionKind, FixedLine, PANE, PLAIN
from store import shuffle as roster
from store.db import folder, note, snapshot_db
from store.state import SERVER_PIN, read
from . import lead_cache


@dataclass(frozen=True)
class TeamAddIO:
    launch: ModuleType
    window: ModuleType
    caller: Callable
    tops: Callable
    observe_lead: Callable


def add(io, team, data, write, who, member, agent, model, apply=False, lead_pane=None):
    if not isinstance(member, str) or not PLAIN.fullmatch(member):
        raise No("invalid member id")
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model) or blocked(model):
        raise No("invalid or reserved model")
    chosen = adapter(agent)
    if not callable(chosen.launch):
        raise No(f"{agent} has no launch adapter")
    cfg = team(raw=True)
    transaction = data() if apply else snapshot_db(folder(), cfg.get("machines_db"))
    with transaction as db:
        if apply:
            cfg = team(raw=True)
            lead_cache.require_unfenced(db)
        return _add(io, db, cfg, who, member, chosen, model, write if apply else None, lead_pane)


def _caller(io, db, cfg, who, lead_pane):
    lead_only(cfg, who, "add a member")
    configured = cfg["meta"].get("lead_panes", {}).get(who)
    if lead_pane is not None and (not isinstance(lead_pane, str) or not PANE.fullmatch(lead_pane) or lead_pane != configured):
        raise No("--lead-pane must match the configured lead pane")
    here = io.caller(cfg, pane=lead_pane)
    pin = read(db, SERVER_PIN)
    if not here or not pin or here[:2] != pin or configured != here[4]:
        raise No("caller must be in the pinned lead pane on the recorded team server")
    seat = io.window.seats(cfg)
    actual = seat(os.getpid())[0]
    if lead_pane is None and actual != here[4]:
        raise No("caller is outside the pinned lead pane")
    if lead_pane is not None:
        _check_detached(io, cfg, here, actual)
    sessions, carried = io.tops(seat), io.window.carriers(seat)
    member_names = set(cfg["members"]) | {m.get("name") for m in cfg["members"].values()}
    name = sessions.get(here[4], {}).get("name")
    if here[4] in carried or name and name in member_names:
        raise No("caller pane also identifies a member")
    if lead_pane is not None:
        _verify_lead(io, db, cfg, who, here, seat, pin)
    return here, sessions, carried


def _check_detached(io, cfg, here, actual):
    hint = lifecycle(cfg, io.window).hint()
    if actual not in (None, here[4]) or (hint != here[4] and any(
            row[4] == hint and row[6] == "0" for row in io.launch.panes(cfg))):
        raise No("a different live caller pane conflicts with --lead-pane")
    if os.environ.get("ENG_MEMBER"):
        raise No("a member identity conflicts with --lead-pane")


def _verify_lead(io, db, cfg, who, here, seat, server):
    episodes = read(db, "lead_cache_episodes")
    episode = episodes.get(who) if isinstance(episodes, dict) else None
    expected = episode.get("pin") if isinstance(episode, dict) else None
    pane = here[4]
    agent = profile(cfg["meta"].get("lead_agents", {}).get(who)).name
    if (not isinstance(expected, list) or len(expected) != 5 or expected[:3] != [server, pane, here[5]]
            or not expected[3] or not expected[4] or episode.get("agent", agent) != agent):
        raise No("no matching lead cache pin for --lead-pane")
    seen = io.observe_lead(cfg, who, pane, seat, server)
    if (not seen or seen.get("state") not in ("idle", "busy") or seen.get("agent") != agent
            or seen.get("pane") != pane or seen.get("pin") != expected):
        raise No("fresh lead observation does not match the lead cache pin")


def _member(launch, cfg, member, chosen, model):
    agent = chosen.profile.name
    existing = cfg["members"]
    donor = next((m for m in existing.values() if m.get("agent", "claude") == agent),
                 next(iter(existing.values()), {}))
    names = set(existing) | set(cfg["meta"]["lead"]) | {m.get("name") for m in existing.values()} | {member}
    groups = ("workers" if n == 0 else f"workers-{n}" for n in range(len(names) + 1))
    group = donor.get("group") or next(g for g in groups if g not in names)
    item = dict(model=model, group=group, levels=donor.get("levels") or cfg["levels"])
    if agent != "claude":
        item["agent"] = agent
    if chosen.member_sender:
        script, *options = chosen.member_sender
        command = [sys.executable, str(Path(launch.PROGRAM).parent / script), "--dir", folder(), "--from", member, *options]
        item.update(send=command, answer_send=command, manage_context=True)
    elif not chosen.profile.external:
        item["manage_context"] = True
    FixedLine(ActionKind.NEXT, member, program=launch.PROGRAM, folder=folder())
    cfg["members"][member] = item
    cfg["members"][member] = assign_roles(cfg)["members"][member]
    wrong = ConfigValidator.validate(cfg)
    if wrong:
        raise No("\n  ".join(wrong))
    return cfg["members"][member]


def _launched(io, cfg, state, member, token):
    launch = io.launch
    previous = state["additions"][member]
    saved = previous.get("pending") or state["panes"].get(member)
    if "waiting" in previous:
        waiting = previous["waiting"]
        if saved or not isinstance(waiting, dict) or not isinstance(waiting.get("shell"), dict):
            raise No("cannot verify the waiting shell")
        parent = waiting["shell"]
        rows = launch.panes(cfg)
        matches = [r for r in rows if r[4] == parent.get("pane") or r[3] == parent.get("window")]
        if not matches and rows and waiting.get("phase") == "failed":
            return None
        if (len(matches) != 1 or waiting.get("phase") not in ("waiting", "retry")
                or not launch.same_session(cfg, state, matches[0]) or launch.identity(matches[0]) != parent
                or os.path.basename(parent["image"]) not in ("bash", "zsh")):
            raise No(f"cannot recover the waiting shell of {member}")
        return matches[0]
    if saved and "shell" in saved:
        rows = launch.panes(cfg)
        matches = [row for row in rows if row[4] == saved["pane"]]
        check = dict(state, panes={member: saved})
        if matches and (not launch.verified(cfg, check, member, saved["pane"], rows)
                        or sum(r[3] == saved["window"] for r in rows) != 1):
            raise No(f"cannot recover the earlier launch of {member}")
        return matches[0] if matches else None
    candidates = lifecycle(cfg, io.window).earlier(token)
    if not candidates:
        return None
    rows = launch.panes(cfg)
    matches = [r for r in rows if r[4] in candidates]
    if (len(matches) != 1 or not launch.same_session(cfg, state, matches[0]) or matches[0][6] != "0"
            or sum(r[3] == matches[0][3] for r in rows) != 1):
        raise No(f"cannot recover the earlier launch of {member}")
    return matches[0]


def _previous(state, member, request):
    additions = state.setdefault("additions", {})
    if not isinstance(additions, dict):
        raise No("cannot verify earlier member launches")
    previous = additions.get(member)
    if previous is not None:
        if (not isinstance(previous, dict) or not isinstance(previous.get("token"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", previous["token"])):
            raise No("cannot verify the previous launch token")
        if any(previous.get(k) != v for k, v in request.items()):
            raise No(f"{member} already has a different launch request")
    return previous


def _add(io, db, cfg, who, member, chosen, model, write, lead_pane):
    launch = io.launch
    here, sessions, carried = _caller(io, db, cfg, who, lead_pane)
    state = launch.records() or launch.session_record(cfg, here)
    if not launch.same_session(cfg, state, here):
        raise No("caller is outside the recorded team session")
    request = dict(agent=chosen.profile.name, model=model)
    previous = _previous(state, member, request)
    if member in cfg["members"]:
        existing = cfg["members"][member]
        pane = existing.get("pane")
        if (previous and pane and existing.get("model") == model and existing.get("agent", "claude") == chosen.profile.name
                and launch.verified(cfg, state, member, pane, launch.panes(cfg))):
            return f"{member} is already added in {pane}"
        raise No(f"{member} is already a member")
    members = assign_roles(cfg)["members"].values()
    if (member in cfg["meta"]["lead"] or any(member in (m["name"], m["group"]) for m in members)
            or (not previous and member in state["panes"])
            or roster.historical_name(db, member)):
        raise No(f"{member} is already a team name")

    item = _member(launch, cfg, member, chosen, model)
    name = item["name"]
    earlier = _launched(io, cfg, state, member, previous["token"]) if previous else None
    target = earlier[4] if earlier else None
    recorded = _recorded(launch, cfg, state, member, target)
    _check_names(io.window, cfg, here[2], {member, name}, target, sessions, carried)
    args = launch.command(cfg, member)
    repo, _ = launch._program(cfg, member, args)
    if earlier and "waiting" in previous:
        waiting = previous["waiting"]
        if target in sessions or target in carried:
            raise No("waiting shell already identifies an assistant")
        if (waiting.get("caller") != here or waiting.get("lead") != who or waiting.get("detached") != bool(lead_pane)
                or waiting.get("repo") != repo or waiting.get("title") != name or waiting.get("token") != previous["token"]
                or (target, name) not in lifecycle(cfg, io.window).titles(here[2])):
            raise No("waiting shell or launch request changed")
    summary = f"{member} ({name}), {chosen.profile.name} {model}, group {item['group']}, levels {', '.join(item['levels'])}"
    if not write:
        return f"PLAN: add {summary}\nUse --apply to add the member."
    pane = _apply(io, db, cfg, who, member, here, args, state, request, previous, earlier, recorded, lead_pane)
    item["pane"] = pane
    note(db, who, None, f"added member {member}")
    write(cfg)
    return f"Added {summary} in {pane}"


def _recorded(launch, cfg, state, member, target):
    recorded = state["panes"].get(member)
    if recorded:
        rows = launch.panes(cfg)
        if target is not None and not launch.verified(cfg, state, member, target, rows):
            raise No(f"ownership of {member}'s new pane changed")
        if target is None and any(r[4] == recorded["pane"] for r in rows):
            raise No(f"ownership of {member}'s previous pane changed")
    return recorded


def _apply(io, db, cfg, who, member, here, args, state, request, previous, earlier, recorded, lead_pane):
    launch = io.launch
    current, _, _ = _caller(io, db, cfg, who, lead_pane)
    if current != here:
        raise No("terminal caller changed before the launch")
    if earlier and "waiting" not in previous:
        pane = earlier[4] if recorded else launch._record(cfg, state, member, earlier)
    else:
        if not earlier:
            token = previous["token"] if previous else uuid.uuid4().hex
            state["additions"][member] = dict(request, token=token)
            launch.save(state)
        pane = _start(io, cfg, state, member, args, here, who, lead_pane, earlier)
    current, _, _ = _caller(io, db, cfg, who, lead_pane)
    if current != here or not launch.owned(cfg, member, pane):
        raise No("caller or new pane changed before saving the member")
    return pane


def _start(io, cfg, state, member, args, here, who, lead_pane, row):
    launch = io.launch
    addition = state["additions"][member]
    repo, line = launch._program(cfg, member, args, addition["token"])
    title = cfg["members"][member]["name"]
    if row is None:
        spec = (state["session"], state["name"], title, repo)
        row = launch._new_window(cfg, here, spec, {member, title})
        if not launch.same_session(cfg, state, row):
            raise No("terminal session changed during launch")
        addition["waiting"] = dict(shell=launch._interactive(row), repo=repo, title=title, caller=here,
                                   lead=who, detached=bool(lead_pane), token=addition["token"], phase="waiting")
        launch.save(state)
    waiting = addition["waiting"]
    parent = waiting["shell"]
    driver = lifecycle(cfg, io.window)
    frame = None
    try:
        driver.verify_shell(row[4], repo, title)
        frame = launch._prompt(cfg, state, row, parent, driver, initial=True)
        # A crash from this point on must never cause a second submission.
        waiting["phase"] = "submitting"
        launch.save(state)
        launch._type(cfg, state, row, parent, driver, line, frame)
    except (No, OSError, subprocess.SubprocessError) as exc:
        if isinstance(exc, launch.PromptTimeout) and waiting["phase"] == "waiting":
            waiting["phase"] = "retry"
            launch.save(state)
            raise No(f"{exc} in {row[4]}. To retry, repeat the same command") from None
        waiting["phase"] = "failed"
        removed = _cleanup(launch, driver, cfg, state, row, waiting, frame)
        if removed:
            del state["additions"][member]
        launch.save(state)
        outcome = "removed the empty shell" if removed else "left the window for inspection"
        raise No(f"final launch failure in {row[4]}: {exc}. {outcome}") from None
    return launch._finish(cfg, state, member, row, parent, driver, line, frame[0], addition=True)


def _cleanup(launch, driver, cfg, state, row, waiting, frame):
    """Only before submission. Never wait for a draft or foreground job to disappear."""
    parent = waiting["shell"]
    try:
        driver.verify_shell(row[4], waiting["repo"], waiting["title"])
        if not launch.same_session(cfg, state, row) or launch.identity(row) != parent:
            return False
        before = frame or driver.prompt(row, parent, "")
        return (before and driver.prompt(row, parent, "") == before and launch.identity(row) == parent
                and driver.remove(row[4], before[1]))
    except (No, OSError, subprocess.SubprocessError):
        return False


def _check_names(window, cfg, session, names, target, sessions, carried):
    for pane, title in lifecycle(cfg, window).titles(session):
        if pane != target and title in names:
            raise No(f"window {title} already exists in the target session")
    for pane in sessions.keys() | carried.keys():
        used = {sessions.get(pane, {}).get("name")} | set(carried.get(pane, ()))
        if pane != target and names & used:
            raise No(f"{min(names & used)} already identifies a pane")
