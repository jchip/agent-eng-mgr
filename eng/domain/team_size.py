"""What a managed team becomes with another size and model. No session and no file is touched here."""
from copy import deepcopy
import re

from .assistants import PROFILES, profile
from .errors import No
from .model_roles import effective_model

OF_AGENT = ("agent", "state", "send", "answer_send", "restart", "manage_context")   # they fit one assistant only
COPIED = ("group", "levels", "rest_minutes", "context", "waits_ok", "model", *OF_AGENT)
OF_SEAT = ("pane", "window", "model_observation")


def runs(m):
    """The assistant and the model that team.json gives a member."""
    return m.get("agent", "claude"), m.get("model")


def same_model(asked, seen):
    """A screen may say Opus 5.6 for claude-opus-5-6, and a file may add a date. Another version is another model."""
    def parts(text):
        text = re.sub(r"[\[(].*", "", text.casefold())          # [1m], (High)
        return set(re.findall(r"[a-z]+", text)), [n for n in re.findall(r"[0-9]+", text) if len(n) < 6]
    (words, numbers), (others, digits) = parts(asked), parts(seen)
    return (words <= others or others <= words) and (numbers == digits or not numbers or not digits)


def strays(m):
    """The session was seen on another model than team.json gives it."""
    return not same_model(m["model"], effective_model(m))


def require_managed(cfg):
    bare = [m["name"] for m in cfg["members"].values() if not m.get("model")]
    if bare:
        raise No(f"{', '.join(bare)}: no model in team.json. aem team set changes only a team whose members all have one")
    if not cfg["meta"].get("loop_pane") or not cfg["meta"].get("lead_panes"):
        raise No("meta.loop_pane or meta.lead_panes is missing. aem start sets them")


def assistant_for(cfg, model, agent):
    known = agent or next((runs(m)[0] for m in cfg["members"].values() if m["model"] == model), None)
    if not known and not model.startswith("claude"):
        raise No(f"no member has {model} yet, so say which assistant runs it: --agent {'|'.join(PROFILES)}")
    return known or "claude"


def resized(cfg, count, model, agent=None):
    """The first members stay, in the order of team.json. New ones get the lowest free ids."""
    if count < 1:
        raise No("--count must be 1 or more")
    if not cfg["members"]:
        raise No("the team has no member. Add the first member to team.json: new ones copy its group and levels")
    agent, was = assistant_for(cfg, model, agent), cfg["members"]
    donor = next((m for m in was.values() if runs(m)[0] == agent), {})
    new = deepcopy(cfg)
    new["members"] = dict(list(new["members"].items())[:count])
    for m in new["members"].values():
        if runs(m)[0] != agent:
            for key in OF_AGENT:
                m.pop(key, None)
            m.update({k: deepcopy(donor[k]) for k in OF_AGENT if k in donor})
            if agent != profile().name:
                m["agent"] = agent
        m["model"] = model
        if strays(m):
            m.pop("model_observation")
    pattern = next((m for i, m in new["members"].items() if runs(was[i]) == (agent, model)),
                   next(iter(new["members"].values())))
    taken = {*was, *cfg["meta"]["lead"], *(m[k] for m in was.values() for k in ("name", "group"))}
    number = 1
    while len(new["members"]) < count:
        if f"m{number}" not in taken:
            new["members"][f"m{number}"] = {"name": f"m{number}", **{k: deepcopy(pattern[k]) for k in COPIED if k in pattern}}
        number += 1
    return new


def restored(cfg, before):
    """The members of before. Who is here now keeps its window, and stays out or in as it is now."""
    new = deepcopy(cfg)
    new["members"] = {}
    for who, m in before["members"].items():
        now = cfg["members"].get(who)
        m = {k: v for k, v in deepcopy(m).items() if k not in OF_SEAT and (k != "out" or now is None)}
        m = {**m, **{k: now[k] for k in (*OF_SEAT, "out") if now and k in now}}
        if strays(m):
            m.pop("model_observation")
        new["members"][who] = m
    return new


def window_numbers(order, team, gone, base):
    """{window: its number} when the team comes first. A window that is still to be made goes by its member's id."""
    others = [w for w in order if w not in team and w not in gone]
    return {w: base + n for n, w in enumerate([*dict.fromkeys(team), *others])}


def describe(change, base):
    """The plan in lines: who stays, restarts, starts or ends, and which window gets another number."""
    cfg, goal, rows, panes = change.cfg, change.goal, change.rows, change.panes
    start = [i for i in change.start if not panes[i]]
    gone = {rows[panes[i]][3] for i in change.leave if panes[i]}
    mine = {row[3]: (int(row[4]), row[5]) for row in rows.values() if row[2] == change.session}
    fixed = [*(cfg["meta"]["lead_panes"].get(i) for i in cfg["meta"]["lead"]), cfg["meta"]["loop_pane"]]
    team = [rows[p][3] for p in fixed if p in rows] + [i if i in start else rows[panes[i]][3] for i in goal["members"]]
    number = window_numbers(sorted(mine, key=mine.get), team, gone, base)

    def at(who):
        pane, new = panes[who], number.get(who if who in start else panes[who] and rows[panes[who]][3])
        old = int(rows[pane][4]) if pane else None
        return f"window {old} -> {new}" if None not in (old, new) and old != new else f"window {old if new is None else new}"
    lines = []
    for who, m in goal["members"].items():
        was, does = cfg["members"].get(who), "stays"
        name, what = f"{m['name']} ({who})", " ".join(runs(m))
        if who in change.start:
            does = "restarts" if change.live(who) else "starts"
        if was and was["name"] != m["name"]:
            name = f"{was['name']} -> {name}"
        if was and (runs(was) != runs(m) or strays(was)):
            what = f"{runs(was)[0]} {effective_model(was)} -> {what}"
        lines.append(f"{does}: {name}, {what}, {at(who)}" + ("" if was else f", levels {', '.join(m['levels'])}"))
    lines += [f"ends: {cfg['members'][i]['name']} ({i}), {' '.join(runs(cfg['members'][i]))}, {at(i) if panes[i] else 'no window'}"
              for i in change.leave]
    members = {rows[p][3] for p in panes.values() if p}
    return lines + [f"moves: window {mine[w][1]} {mine[w][0]} -> {n}" for w, n in number.items()
                    if w in mine and w not in members and mine[w][0] != n]
