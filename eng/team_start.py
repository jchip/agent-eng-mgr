"""Start the project team, preserving existing assistants and a detached supervisor."""
import fcntl
import os
from pathlib import Path
import time

from domain.errors import No
from domain.team import called, lead_only
from domain.values import PANE
from engine import lead_cache, team_add
from store.db import folder, note
import lead_wake
import loop
import team_launch as launch
from team_launch import LOOP
import window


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
    if pane is None and "TMUX" not in os.environ and "TMUX_PANE" not in os.environ:
        return None
    parts = os.environ.get("TMUX", "").rsplit(",", 2)
    pane = os.environ.get("TMUX_PANE", "") if pane is None else pane
    if len(parts) != 3 or not PANE.fullmatch(pane) or not os.path.isabs(parts[0]):
        raise No("incomplete tmux caller identity")
    socket, pid, number = parts
    cfg["meta"].setdefault("tmux", socket)
    matches = [row for row in launch.panes(cfg) if row[4] == pane]
    if (len(matches) != 1 or matches[0][6] != "0" or matches[0][0] != pid or matches[0][2] != "$" + number):
        raise No("cannot verify tmux caller pane, server or session")
    actual = window.tmux(cfg, "display-message", "-pt", pane, "#{socket_path}")
    if not actual or os.path.realpath(actual.strip()) != os.path.realpath(socket):
        raise No("tmux caller socket does not match the team server")
    listed = window.tmux(cfg, "list-windows", "-t", matches[0][2], "-F",
                         "#{session_grouped} #{window_linked_sessions} #{window_id}")
    rows = (listed or "").splitlines()
    if not rows or len(set(rows)) != len(rows) or any(not r.startswith("0 1 @") for r in rows):
        raise No("tmux caller session has shared or ambiguous windows")
    return matches[0]


def add_member(team, data, write, *args, **kwargs):
    io = team_add.TeamAddIO(launch, window, caller, loop.tops, lead_wake._observe)
    return team_add.add(io, team, data, write, *args, **kwargs)


def existing(cfg, here):
    state = launch.records()
    if state and (state.get("server") != cfg["meta"].get("tmux") or state.get("project") != cfg["meta"]["project"]):
        raise No("cannot verify ownership after changing project or tmux server")
    rows = launch.panes(cfg)
    current = {r[4] for r in rows if r[6] == "0"}
    session = next((r[2] for r in rows if launch.same_session(cfg, state, r)), None)
    if here:
        if state and (session != here[2] or not launch.same_session(cfg, state, here)):
            raise No("tmux caller is outside the recorded team session")
        session = here[2]
    if not session and any(r[7] == launch.session_name(cfg) or r[:3] == state.get("session") for r in rows):
        raise No("cannot verify team session ownership")
    found, returned = {}, {}
    for who, pane in configured(cfg).items():
        saved = state.get("panes", {}).get(who, {}).get("pane")
        for target in {pane, saved} & current:
            if not launch.verified(cfg, state, who, target, rows):
                record = state.get("panes", {}).get(who, {})
                row = launch._slot(cfg, state, who, target)
                if (row and record.get("shell") and launch.identity(row) == record["shell"]
                        and launch.shell.foreground(record["shell"]["pid"], alone=True) == record["shell"]["pid"]):
                    returned[who] = row
                    continue
                raise No(f"cannot verify ownership of {who} in {target}")
            found[who] = target
    if rows:
        sessions, carried = loop.signs(cfg)
        names = {m["name"]: who for who, m in cfg["members"].items()}
        for pane, info in sessions.items():
            if (who := names.get(info.get("name"))) and found.get(who) != pane:
                raise No(f"cannot verify ownership of {who} in {pane}")
        for pane, ids in carried.items():
            for who in ids & cfg["members"].keys():
                if found.get(who) != pane:
                    raise No(f"cannot verify ownership of {who} in {pane}")
    return session, found, returned


def prepare(cfg, pin):
    meta, members = cfg["meta"], cfg["members"]
    numbered = {who: m["window"] for who, m in members.items() if "window" in m}
    if len(set(numbered.values())) < len(numbered):
        raise No("two members want the same window")
    order = [*sorted(numbered, key=numbered.get), *(w for w in members if w not in numbered)]
    here = caller(cfg)
    if pin and here and pin != here[:2]:
        raise No("tmux caller does not match the recorded server")
    session, found, returned = existing(cfg, here)
    running = supervised()
    if running and not launch.records():
        raise No("this team already has a loop outside aem start")
    missing = {who: launch.command(cfg, who) for who in order if who not in found}
    if LOOP in found and not running:
        raise No("the loop window is still closing, try again shortly")
    if LOOP not in found:
        missing[LOOP] = launch.shell.loop_command(folder(), running)
    missing.update({who: launch.command(cfg, who) for who in meta["lead"] if who not in found})
    initial = launch.session_record(cfg, here) if here else None
    for who, args in missing.items():
        if who in returned:
            state = launch.records()
            _, line = launch._program(cfg, who, args)
            found[who] = launch._run(cfg, state, who, returned[who], line, state["panes"][who]["shell"])
        else:
            found[who] = launch._spawn(cfg, who, session, args, initial)
        if not session:
            session = launch.records()["session"][2]
    for who in members:
        members[who]["pane"] = found[who]
    meta["lead_panes"] = {who: found[who] for who in meta["lead"]}
    meta["loop_pane"] = found[LOOP]
    return bool(missing)


def locations(cfg):
    state, rows = launch.records(), launch.panes(cfg)
    lines = [f"{state['name']} {state['session'][2]} on {state['server'] or 'default'}"]
    for who, pane in configured(cfg).items():
        if not launch.verified(cfg, state, who, pane, rows):
            raise No(f"cannot verify startup of {who} in {pane}")
        where = window.tmux(cfg, "display-message", "-pt", pane, "#{window_index}")
        title = "loop" if who == LOOP else called(cfg, who)
        lines.append(f"{title} window {(where or '?').strip()} pane {pane}")
    return lines


def start(who, team, data, write):
    from domain.model_roles import assign_roles
    from team_windows import reshuffle

    with data():
        pass  # Commit the schema before the dashboard opens its read-only snapshot.
    with data() as db:
        lead_cache.require_unfenced(db)
        before = team()
        if who:
            lead_only(before, who, "start the team")
        cfg = assign_roles(before)
        changed = prepare(cfg, loop.value(db, "tmux"))
        for _ in range(100):
            if supervised():
                break
            time.sleep(.05)
        else:
            raise No("the supervisor did not start, check loop.log")
        lines = []
        if changed or cfg != before:
            cfg, lines = reshuffle(cfg, apply=True)
        places = locations(cfg)
        server = launch.records()["session"][:2]
        if server != window.server(cfg):
            raise No("the tmux server changed during startup")
        if cfg != before:
            loop.invalidate_models(db, before, cfg)
            write(cfg)
        if changed or cfg != before or loop.value(db, "tmux") != server:
            loop.remember_tmux(db, cfg)
            if loop.value(db, "tmux") != server:
                raise No("cannot pin the verified tmux server")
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
