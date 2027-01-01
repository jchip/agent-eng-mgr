"""Start the project team, preserving existing assistants and a detached supervisor."""
import fcntl
import os
from pathlib import Path
import time

from domain.errors import No
from domain.team import called, lead_only
from domain.terminal import endpoint
from agents.terminal_launch import lifecycle
from engine import embedded_runtime, lead_cache, lead_reset_state, start_adoption, supervisor, team_add
from store.db import folder, note
from store.state import SERVER_PIN
import lead_wake
import loop
import team_launch as launch
from team_launch import LOOP
import window


CLOSING = 5         # the dashboard of a stopped loop gets 3 seconds to end


def supervised():
    with open(Path(folder(), "loop.lock"), "a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            for _ in range(10):  # The supervisor writes its token just after taking the lock.
                lock.seek(0)
                if lock.readline(64).startswith(b"supervisor "):
                    return True
                time.sleep(.02)
            raise No("the loop is starting or runs without a supervisor")
        return False


def configured(cfg):
    meta = cfg["meta"]
    return {**{who: meta.get("lead_panes", {}).get(who) for who in meta["lead"]},
            **{who: m.get("pane") for who, m in cfg["members"].items()}, LOOP: meta.get("loop_pane")}


def caller(cfg, *, pane=None):
    """Only a unique live pane on this socket, server and session can choose the launch target."""
    return lifecycle(cfg, window).caller(pane)


def add_member(team, data, write, *args, **kwargs):
    io = team_add.TeamAddIO(launch, window, caller, loop.tops, lead_wake._observe)
    return team_add.add(io, team, data, write, *args, **kwargs)


def _check_scope(cfg, state):
    if state and (state.get("server") != endpoint(cfg) or state.get("project") != cfg["meta"]["project"]):
        raise No("cannot verify ownership after changing project or terminal server")


def _verified(cfg, state, who, pane, rows):
    return launch.verified(cfg, state, who, pane, rows) or start_adoption.verified(launch, cfg, state, who, pane, rows)


def existing(cfg, here, *, state, stale=False, claims=None):
    _check_scope(cfg, state)
    rows = launch.panes(cfg)
    borrowed = start_adoption.records(state)
    current = {r[4] for r in rows if r[6] == "0"}
    session = next((r[2] for r in rows if launch.same_session(cfg, state, r)), None)
    if here:
        if state and (session != here[2] or not launch.same_session(cfg, state, here)):
            raise No("terminal caller is outside the recorded team session")
        session = here[2]
    reserved = lifecycle(cfg, window).reserved(launch.session_name(cfg))
    if not session and any(r[7] == reserved or r[:3] == state.get("session") for r in rows):
        raise No("cannot verify team session ownership")
    found, returned = {}, {}
    for who, pane in configured(cfg).items():
        saved = state.get("panes", {}).get(who, {}).get("pane")
        for target in {None if stale else pane, saved, borrowed.get(who, {}).get("pane")} & current:
            if not _verified(cfg, state, who, target, rows):
                if row := start_adoption.returned_shell(launch, cfg, state, who, target):
                    returned[who] = row
                    continue
                raise No(f"cannot verify ownership of {who} in {target}")
            found[who] = target
    if rows:
        sessions, carried = claims if claims is not None else loop.signs(cfg)
        names = {m["name"]: who for who, m in cfg["members"].items()}
        for pane, info in sessions.items():
            if (who := names.get(info.get("name"))) and found.get(who) != pane:
                raise No(f"cannot verify ownership of {who} in {pane}")
        for pane, ids in carried.items():
            for who in ids & cfg["members"].keys():
                if found.get(who) != pane:
                    raise No(f"cannot verify ownership of {who} in {pane}")
    return session, found, returned


def _adoption(cfg, who, here, state, pin, socket):
    _check_scope(cfg, state)
    stale, changed = start_adoption.recover(state, here, pin, socket)
    if changed or not state:
        state = launch.session_record(cfg, here)
    if not launch.same_session(cfg, state, here):
        raise No("terminal caller is outside the recorded team session")
    rows = launch.panes(cfg)
    if rows.count(here) != 1 or sum(row[3] == here[3] for row in rows) != 1 or not (identity := launch.identity(here)):
        raise No("cannot verify a unique live caller pane")
    start_adoption.ancestry(identity["pid"], folder(), lifecycle(cfg, window).name)
    pane = here[4]
    seat = window.seats(cfg)
    claims = loop.tops(seat), window.carriers(seat)
    sessions, carried = claims
    names = set(cfg["members"]) | {m["name"] for m in cfg["members"].values()}
    name = sessions.get(pane, {}).get("name")
    if os.environ.get("ENG_MEMBER") or carried.get(pane) or (name is not None and (not isinstance(name, str) or name in names)):
        raise No("caller pane also identifies a member")
    panes, borrowed = state["panes"], start_adoption.records(state)
    if not stale:
        known = configured(cfg)
        if known[who] not in (None, pane) or any(p == pane for name, p in known.items() if name != who):
            raise No("caller conflicts with a configured pane")
    live = {row[4] for row in rows if row[6] == "0"}
    for name, record in (*panes.items(), *borrowed.items()):
        at = record.get("pane")
        other_role = name != who and at == pane
        existing_lead = name == who and at in live and (at != pane or not _verified(cfg, state, who, pane, rows))
        if other_role or existing_lead:
            raise No("caller conflicts with a recorded pane")
    if not _verified(cfg, state, who, pane, rows):
        state = dict(state, borrowed={**borrowed, who: identity}, panes={name: r for name, r in panes.items() if name != who})
    if stale:
        state = dict(state, recovering=True)
    return state, stale, claims, identity


def _running(cfg, previous, found, adopting):
    from team_windows import _running_loop

    running = supervised()
    if running and (not previous or (adopting and (pane := _running_loop(cfg)) and pane != found.get(LOOP))):
        raise No("this team already has a loop outside aem start")
    return running


def _closing(look):
    """After a stop the loop window still puts its terminal back."""
    deadline = time.monotonic() + CLOSING
    while LOOP in (seen := look())[1] and time.monotonic() < deadline:
        time.sleep(.1)
    return seen


def _recheck_adoption(cfg, here, missing, returned, claims, identity):
    targets = {}
    for who in missing:
        target = returned[who][4] if who in returned else None
        names = {"loop"} if who == LOOP else {who, called(cfg, who)}
        targets.setdefault(target, set()).update(names)
    for target, names in targets.items():
        team_add._check_names(window, cfg, here[2], names, target, *claims)
    if caller(cfg) != here or launch.identity(here) != identity:
        raise No("terminal caller changed before startup")
    start_adoption.ancestry(identity["pid"], folder(), lifecycle(cfg, window).name)


def prepare(cfg, pin, who=None, *, quiet_leads=()):
    meta, members = cfg["meta"], cfg["members"]
    numbered = {who: m["window"] for who, m in members.items() if "window" in m}
    if len(set(numbered.values())) < len(numbered):
        raise No("two members want the same window")
    order = [*sorted(numbered, key=numbered.get), *(w for w in members if w not in numbered)]
    socket = endpoint(cfg)
    here = caller(cfg)
    previous = state = launch.records()
    adopting = bool(who and here)
    stale, claims = False, None
    if adopting:
        state, stale, claims, identity = _adoption(cfg, who, here, previous, pin, socket)
    elif (pin and here and pin != here[:2]) or (state.get("recovering") and pin != state.get("session", [])[:2]):
        raise No("terminal caller does not match the recorded server")
    session, found, returned = existing(cfg, here, state=state, stale=stale, claims=claims)
    running = _running(cfg, previous, found, adopting)
    if LOOP in found and not running:
        session, found, returned = _closing(lambda: existing(cfg, here, state=state, stale=stale, claims=claims))
    missing = {who: launch.command(cfg, who) for who in order if who not in found}
    if LOOP in found and not running:
        raise No("the loop window is still closing, try again shortly")
    if LOOP not in found:
        missing[LOOP] = launch.shell.loop_command(folder(), running)
    missing.update({who: launch.command(cfg, who, notice=who not in quiet_leads) for who in meta["lead"] if who not in found})
    anchor = here or lifecycle(cfg, window).initial(state, pin)
    initial = launch.session_record(cfg, anchor) if anchor else None
    if anchor:
        session = anchor[2]
    borrowed = start_adoption.records(state)
    if borrowed.keys() & missing.keys():
        state = dict(state, borrowed={name: record for name, record in borrowed.items() if name not in missing})
    if adopting:
        _recheck_adoption(cfg, here, missing, returned, claims, identity)
    if state != previous:
        launch.save(state)
    for who, args in missing.items():
        found[who] = _start_target(cfg, who, args, session, returned.get(who), initial,
                                   here if adopting else None, who not in quiet_leads)
        if not session:
            session = launch.records()["session"][2]
    for who in members:
        members[who]["pane"] = found[who]
    meta["lead_panes"] = {who: found[who] for who in meta["lead"]}
    meta["loop_pane"] = found[LOOP]
    return bool(missing)


def _start_target(cfg, who, args, session, returned, initial, here, notice):
    adapter = embedded_runtime.lifecycle()
    member = who in cfg["members"]
    if returned:
        state = launch.records()
        _, line = launch._program(cfg, who, args, notice=notice)
        parent = state["panes"][who]["shell"]
        if member:
            return adapter.resume(launch, cfg, who, state, returned, line, parent, startup=True)
        return launch._run(cfg, state, who, returned, line, parent)
    if member:
        return adapter.spawn(launch, cfg, who, session, args, initial, here)
    return launch._spawn(cfg, who, session, args, initial, caller=here, notice=notice)


def locations(cfg):
    state, rows = launch.records(), launch.panes(cfg)
    lines = [f"{state['name']} {state['session'][2]} on {state['server'] or 'default'}"]
    for who, pane in configured(cfg).items():
        if not _verified(cfg, state, who, pane, rows):
            raise No(f"cannot verify startup of {who} in {pane}")
        where = lifecycle(cfg, window).index(pane)
        title = "loop" if who == LOOP else called(cfg, who)
        lines.append(f"{title} window {(where or '?').strip()} pane {pane}")
    return lines


def start(who, team, data, write):
    from domain.model_roles import assign_roles
    from team_windows import reshuffle

    supervisor.settle(folder())
    began = time.time()
    with data():
        pass  # Commit the schema before the dashboard opens its read-only snapshot.
    with data() as db:
        lead_cache.require_unfenced(db)
        before = team()
        if before.get("remotes"):
            raise No("prestarted remote members require aem run")
        if who:
            lead_only(before, who, "start the team")
        cfg = assign_roles(before)
        quiet_leads = {lead for lead in cfg["meta"]["lead"] if lead_reset_state.blocks_wakes(db, lead, time.time())}
        changed = prepare(cfg, loop.value(db, SERVER_PIN), who, quiet_leads=quiet_leads)
        for _ in range(100):
            if supervised():
                break
            time.sleep(.05)
        else:
            why = supervisor.failure(folder(), began)
            raise No("the supervisor did not start" + (f": {why['reason']}" if why else ", check loop.log"))
        lines = []
        if changed or cfg != before:
            cfg, lines = reshuffle(cfg, apply=True)
        places = locations(cfg)
        state = launch.records()
        server = state["session"][:2]
        if server != window.server(cfg):
            raise No("the terminal server changed during startup")
        if cfg != before:
            loop.invalidate_models(db, before, cfg)
            write(cfg)
        if changed or cfg != before or loop.value(db, SERVER_PIN) != server:
            loop.remember_server(db, cfg)
            if loop.value(db, SERVER_PIN) != server:
                raise No("cannot pin the verified terminal server")
        if state.pop("recovering", False):
            launch.save(state)
        mode = loop.value(db, "mode")
        if mode is None:
            mode = loop.value(db, "mode", "live")
            note(db, who or cfg["meta"]["lead"][0], None, "loop: live (aem start)")
        places.append(f"loop mode {mode}")
    return "\n".join([*places, *lines])


if __name__ == "__main__":
    # Replacement view only. The detached supervisor still owns the lock.
    import dash
    with dash.beside():
        while supervised():
            time.sleep(1)
