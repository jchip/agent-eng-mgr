"""One stable window order: the leads, the loop, the members as in team.json, then every other window as it stood."""
import json, os, re

from agents.terminal_windows import order_steps as steps, supervisor_pid
from domain.errors import No
from store.db import folder

import window


def reshuffle(cfg, apply=False):
    """(the settings with each member's window number, the plan's lines). cfg has the panes as they are now
    (loop.placed). Only apply=True moves windows. It never writes a file or the database: that is the caller's."""
    where = _loop_pane(cfg)
    leads = [(name, cfg["meta"].get("lead_panes", {}).get(name)) for name in cfg["meta"]["lead"]]
    known = [(name, pane) for name, pane in leads if pane]
    if not known:
        raise No("no window of a lead is known: set meta.lead_panes")
    ops, pane = window.operations(cfg), known[0][1]
    snapshot = ops.read_order(pane)
    _, base, rows = snapshot
    at = {pane: w for _, w, _, _, *panes in rows for pane in panes}
    members, lines = _members(cfg, at, ops.pane_ids())
    lines += [f"{name}: a lead without a pane in meta.lead_panes, left out" for name, pane in leads if not pane]
    roles = [*known, ("loop", where), *((cfg["members"][i]["name"], cfg["members"][i]["pane"]) for i in members)]
    _check(rows, roles, at)
    called = {}
    for name, pane in roles:
        called.setdefault(at[pane], []).append(name)
    before = [r[1] for r in rows]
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
        ops.apply_order(pane, snapshot, after, list(called), steps)
        now = ops.read_order(pane)[2]
        if now != sorted(([str(number[r[1]]), *r[1:]] for r in rows), key=lambda r: int(r[0])):
            raise No("the windows are not in the planned order. team.json is unchanged. Look at them, then run it again")
    return new, lines


def _members(cfg, at, everywhere):
    """The ids of the members that have a window. One that is out, or that AEM reaches without a window, may have none."""
    found, lines, wrong = [], [], []
    for i, m in cfg["members"].items():
        pane, lost = m.get("pane"), cfg.get("lost", {}).get(i)
        if pane in cfg["meta"].get("lead_panes", {}).values():
            wrong.append(f"{m['name']}: its pane {pane} is a lead's")
        elif pane in at:
            found.append(i)
        elif m.get("out") and pane not in everywhere and (lost or "no pane has").startswith("no pane has"):
            lines.append(f"{m['name']}: is out and has no window, left out")
        elif not pane and not lost and "lost" in cfg:
            lines.append(f"{m['name']}: works without a window, left out")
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
    """The supervisor carries the token in loop.lock. It is a child of the aem run that sits in the loop's pane."""
    try:
        with open(os.path.join(folder(), "loop.lock"), encoding="ascii", errors="replace") as f:
            owner = f.readline(64).split()
    except FileNotFoundError:
        return None
    if len(owner) != 2 or owner[0] != "supervisor" or not re.fullmatch("[0-9a-f]{32}", owner[1]):
        return None
    pid = supervisor_pid(owner[1])
    return window.seats(cfg)(pid)[0] if pid else None
