"""One stable window order: the leads, the loop, the members as in team.json, then every other window as it stood."""
import json, os, re, subprocess

from domain.errors import No
from store.db import folder

import window

# One text says all that a plan relies on. tmux compares it again in the same step that moves the windows.
_WINDOW = "#{window_index} #{window_id} #{window_active} #{window_linked_sessions} #{P:#{pane_id} };"
STATE = ("#{pid} #{start_time} #{session_id} #{session_grouped} #{base-index};"
         "#{W:" + _WINDOW + "," + _WINDOW + "}")


def reshuffle(cfg, apply=False):
    """(the settings with each member's window number, the plan's lines). cfg has the panes as they are now
    (loop.placed). Only apply=True moves windows. It never writes a file or the database: that is the caller's."""
    where = _loop_pane(cfg)
    leads = [(name, cfg["meta"].get("lead_panes", {}).get(name)) for name in cfg["meta"]["lead"]]
    known = [(name, pane) for name, pane in leads if pane]
    if not known:
        raise No("no window of a lead is known: set meta.lead_panes")
    text, base, rows = _read(cfg, known[0][1])
    at = {pane: w for _, w, _, _, *panes in rows for pane in panes}
    members, lines = _members(cfg, at)
    lines += [f"{name}: a lead without a pane in meta.lead_panes, left out" for name, pane in leads if not pane]
    roles = [*known, ("loop", where), *((cfg["members"][i]["name"], cfg["members"][i]["pane"]) for i in members)]
    _check(rows, roles, at)
    called = {}
    for name, pane in roles:
        called.setdefault(at[pane], []).append(name)
    before, active = [r[1] for r in rows], next(r[1] for r in rows if r[2] == "1")
    after = [*called, *(w for w in before if w not in called)]
    number = {w: base + n for n, w in enumerate(after)}
    lines += [f"{'+'.join(called.get(w, ['other window ' + w]))}: window {i} -> {number[w]}"
              for i, w, *_ in sorted(rows, key=lambda r: number[r[1]]) if int(i) != number[w]]
    new = json.loads(json.dumps(cfg))
    for i in members:
        m, n = new["members"][i], number[at[cfg["members"][i]["pane"]]]
        if m.get("window") != n:
            lines.append(f"team.json: {m['name']} has window {n}" + (f", before {m['window']}" if "window" in m else ""))
            m["window"] = n
    for i, m in new["members"].items():
        if i not in members and "window" in m:
            lines.append(f"team.json: {m['name']} has no window, before {m.pop('window')}")
    if apply and [int(r[0]) for r in rows] != [number[w] for w in before]:
        _move(cfg, known[0][1], text, steps(before, list(called), active))
        now = _read(cfg, known[0][1])[2]
        if now != sorted(([str(number[r[1]]), *r[1:]] for r in rows), key=lambda r: int(r[0])):
            raise No("the windows are not in the planned order. team.json is unchanged. Look at them, then run it again")
    return new, lines


def steps(order, team, active):
    """[(window, -a or -b, target)]. The window that somebody looks at never moves, so it stays selected.
    The other windows keep their order after every single step."""
    order, others, out = list(order), [w for w in order if w not in team], []

    def put(w, side, target):
        n = order.index(target) + (1 if side == "-a" else -1)
        if n < 0 or order[n:n + 1] != [w]:
            order.remove(w)
            order.insert(order.index(target) + (side == "-a"), w)
            out.append((w, side, target))

    if active in team:
        for n in range(len(others) - 1, -1, -1):
            if order.index(others[n]) < order.index(active):
                put(others[n], *(("-b", others[n + 1]) if n + 1 < len(others) else ("-a", order[-1])))
        middle = team.index(active)
        for n in range(middle + 1, len(team)):
            put(team[n], "-a", team[n - 1])
        left = team[:middle + 1]
    else:
        left = [*team, others[0]]
    for n in range(len(left) - 2, -1, -1):
        put(left[n], "-b", left[n + 1])
    return out


def _read(cfg, pane):
    """(the text, base-index, [[number, window, active, sessions, pane...]]) of the session with this pane."""
    text = (window.tmux(cfg, "display-message", "-p", "-t", pane, STATE) or "").strip("\n")
    head, *rows = [part.split() for part in text.split(";")[:-1]] or [[]]
    if len(head) != 5 or not any(pane in r[4:] for r in rows):
        raise No(f"the lead's pane {pane} isn't there")
    if head[3] != "0":
        raise No("the team's session is in a session group: another session shares its windows")
    return text, int(head[4]), rows


def _members(cfg, at):
    """The ids of the members that have a window. One that is out, or that eng reaches without tmux, may have none."""
    found, lines, wrong = [], [], []
    everywhere = (window.tmux(cfg, "list-panes", "-a", "-F", "#{pane_id}") or "").split()
    for i, m in cfg["members"].items():
        pane, lost = m.get("pane"), cfg.get("lost", {}).get(i)
        if pane in cfg["meta"].get("lead_panes", {}).values():
            wrong.append(f"{m['name']}: its pane {pane} is a lead's")
        elif pane in at:
            found.append(i)
        elif m.get("out") and pane not in everywhere and (lost or "no pane has").startswith("no pane has"):
            lines.append(f"{m['name']}: is out and has no window, left out")
        elif not pane and not lost and "lost" in cfg:
            lines.append(f"{m['name']}: works without a tmux window, left out")
        else:
            wrong.append(f"{m['name']}: {lost or f'its pane {pane} is not in the session of the lead'}")
    _refuse(wrong)
    return found, lines


def _check(rows, roles, at):
    ids = [r[1] for r in rows]
    _refuse([f"{name}: its pane {pane} isn't in the lead's session" for name, pane in roles if pane not in at]
            + [f"window {r[0]} ({r[1]}) is linked to more than one place" for r in rows if r[3] != "1" or ids.count(r[1]) > 1])


def _refuse(wrong):
    if wrong:
        raise No("no window was moved\n  " + "\n  ".join(wrong))


def _move(cfg, pane, text, todo):
    """All moves in one step of the tmux server, and only while everything is as it was planned."""
    words = [f"move-window -d {side} -s {w} -t {target}" for w, side, target in todo]
    words.append(f"move-window -r -t {pane}")               # closes the gaps, from base-index on
    same = "#{==:" + STATE + "," + text + "}"
    try:
        done = window.tmux(cfg, "if-shell", "-F", "-t", pane, same, " ; ".join(words), "display-message -p changed")
    except subprocess.TimeoutExpired:
        done = None
    if done is None:
        moved = _read(cfg, pane)[0] != text
        raise No("tmux refused a move. "
                 + ("They are not as they were" if moved else "Nothing was moved")
                 + ". team.json is unchanged. Run it again")
    if done.strip():
        raise No("the windows changed meanwhile. Nothing was moved, and team.json is unchanged. Run it again")


def _loop_pane(cfg):
    """meta.loop_pane, or the pane of the running loop. Two answers are none."""
    said, found = cfg["meta"].get("loop_pane"), _running_loop(cfg)
    if said and found and said != found:
        raise No(f"the loop runs in {found}, not in {said}")
    if said and said in [*cfg["meta"].get("lead_panes", {}).values(), *(m.get("pane") for m in cfg["members"].values())]:
        raise No(f"the loop can't have {said}: it is the pane of a lead or a member")
    if not said and not found:
        raise No("no pane of a running loop was found: add --loop-pane %N")
    return said or found


def _running_loop(cfg):
    """The supervisor carries the token in loop.lock. It is a child of the eng run that sits in the loop's pane."""
    try:
        with open(os.path.join(folder(), "loop.lock"), encoding="ascii", errors="replace") as f:
            owner = f.readline(64).split()
    except FileNotFoundError:
        return None
    if len(owner) != 2 or owner[0] != "supervisor" or not re.fullmatch("[0-9a-f]{32}", owner[1]):
        return None
    ps = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace",
                        timeout=10, check=True).stdout
    pids = [row.split()[0] for row in ps.splitlines() if " _supervisor " in row and f" {owner[1]} " in row]
    return window.seats(cfg)(pids[0])[0] if len(pids) == 1 else None
