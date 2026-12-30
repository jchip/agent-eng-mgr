"""New names, windows, members: eng team plan, apply and back. Everything in the database hangs on a member's fixed id,
the key in team.json, so a new name moves nothing. The loop then types /rename where a session has another name."""
import json, os, time

import eng, loop, window

BEFORE = "team.before.json"


class Planned(Exception):
    """Ends the transaction of a plan: nothing was changed."""


def plan(who, text): return shuffle(who, text, False)
def apply(who, text): return shuffle(who, text, True)


def back(who):
    """The team before the last apply. Who is out now stays out."""
    try:
        with open(os.path.join(eng.folder(), BEFORE), encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        raise eng.No("there was no eng team apply yet") from None
    now = eng.team()["members"]
    for i, m in cfg["members"].items():
        if i in now:
            m.pop("out", None)
            m.update({"out": now[i]["out"]} if now[i].get("out") else {})
    return shuffle(who, json.dumps(cfg), True)


def shuffle(who, text, do):
    try:
        cfg = json.loads(text)
        hands = cfg.pop("hands", {})
        hands = {i: hands[i] for i in hands}
    except (ValueError, AttributeError, TypeError) as e:
        raise eng.No(f"this is not a team as JSON: {e}") from None
    eng.lead_only(eng.team(), who, "change the team")
    wrong, out = eng.faults(cfg), []
    if wrong:
        raise eng.No("nothing was changed\n  " + "\n  ".join(wrong))
    try:
        with eng.data() as db:
            old = eng.team()
            was, new = old["members"], cfg["members"]
            for i, to in hands.items():
                if i not in was or i in new or to not in new:
                    wrong.append(f"hands.{i}: must be the id of a member that leaves, to one that stays")
            if wrong:
                raise eng.No("nothing was changed\n  " + "\n  ".join(wrong))
            for i in {**was, **new}:
                out += member(i, was.get(i), new.get(i))
            rest = {k for k in {**old, **cfg} if k != "members" and old.get(k) != cfg.get(k)}
            out += [f"changed too: {', '.join(sorted(rest))}"] if rest else []
            for i in was:
                if i not in new:
                    out += leaves(db, cfg, i, was[i]["name"], hands.get(i), wrong)
            loop.value(db, "pins", pins(db, old, cfg))
            moves, taken = window.moves(loop.placed(cfg, db))
            wrong += eng.missed(db, old, cfg) + taken
            if wrong:
                raise eng.No("nothing was changed\n  " + "\n  ".join(wrong))
            if not do:
                raise Planned
            for i in was:
                if i not in new or new[i]["name"] != was[i]["name"]:
                    db.execute("INSERT OR IGNORE INTO old_name VALUES (?,?)", (was[i]["name"], i))
            for i, m in new.items():
                db.execute("DELETE FROM old_name WHERE name = ? AND member = ?", (m["name"], i))
            heard = {i: heard_of(old, i) for i in was}
            loop.value(db, "heard", {**heard, **(loop.value(db, "heard") or {})})
            now = max(time.time(), (loop.value(db, "shuffled") or 0) + 0.001)
            loop.value(db, "shuffled", now)
            db.execute("UPDATE notice SET told = ? WHERE types = ? AND told IS NULL", (now, loop.RENAME))
            eng.note(db, who, None, "new team: " + "; ".join(out))
            loop.remember_tmux(db, cfg)
            eng.write(old, BEFORE)
            eng.write(cfg)
    except Planned:
        return "\n".join(["PLAN, nothing was changed"] + (out or ["the team is the same"]))
    window.move(cfg, moves)
    now = loop.placed(cfg)
    window.title(now)
    left = [f"NOT MOVED: window of {eng.called(cfg, i)}" for i in window.wanted(now)[0]]
    left += [f"NOT FOUND: {eng.called(cfg, i)}: {why}" for i, why in now["lost"].items() if not cfg["members"][i].get("out")]
    return "\n".join(["DONE. The way back: eng team back"] + (out or ["the team is the same"]) + left)


def pins(db, old, cfg):
    """{member: its session} for each session that has another name than its member will have. A new pane number in the
    plan says which session it is, otherwise it is the one that the member has now."""
    before, seat = loop.placed(old, db)["members"], window.seats(cfg)
    here, out = loop.tops(seat), {}
    moved = old["meta"].get("tmux") != cfg["meta"].get("tmux")
    for i, m in cfg["members"].items():
        fresh = moved or i not in before or old["members"][i].get("pane") != m.get("pane")
        pane = m["pane"] if fresh and m.get("pane") else None if moved else before.get(i, {}).get("pane")
        s = here.get(pane)
        if s and not m.get("state") and s.get("name") != m["name"]:
            out[i] = loop.pin(s)
    return out


def member(i, was, new):
    """What changes for this member, in lines."""
    if not was:
        return [f"new: {new['name']} ({i})"]
    if not new:
        return [f"leaves: {was['name']} ({i}). Its session stays open"]
    out = [f"renamed: {was['name']} -> {new['name']} ({i})" + ("" if not new.get("state") else
           ". eng can't type into its window: rename its session yourself")] if was["name"] != new["name"] else []
    rest = [k for k in {**was, **new} if k != "name" and was.get(k) != new.get(k)]
    return out + [f"{new['name']}: {k} {json.dumps(was.get(k))} -> {json.dumps(new.get(k))}" for k in rest]


def leaves(db, cfg, i, name, to, wrong):
    """The open tasks of a member that leaves go to the member of the plan, or to anybody. A stop stays a stop."""
    out = []
    if to:
        db.execute("INSERT OR IGNORE INTO task_who SELECT task, ?, what FROM task_who WHERE who = ?", (to, i))
        db.execute("DELETE FROM task_who WHERE who = ?", (i,))
    else:
        nevers = eng.col(db, f"SELECT task FROM task_who JOIN task ON task = id WHERE who = ? AND what = 'never' AND {eng.OPEN} ORDER BY task", i)
        if nevers:
            db.execute(f"DELETE FROM task_who WHERE who = ? AND what = 'never' AND task IN (SELECT id FROM task WHERE {eng.OPEN})", (i,))
            out.append(f"{name} taken out of --never on task {', '.join(map(str, nevers))}")
    for t in db.execute(f"SELECT * FROM task WHERE member = ? AND {eng.OPEN} ORDER BY id", (i,)).fetchall():
        if eng.held(db, t["id"]):
            wrong.append(f"task {t['id']} of {name} holds {', '.join(eng.held(db, t['id']))}: first eng free --force")
        ready = dict(state="READY", due=None, note=f"{name} left. {t['note']}".strip())
        new = dict(member=to) if t["hold"] else dict(member=to, **ready)
        eng.put(db, t["id"], **new)
        why = to and eng.misfit(db, cfg, eng.get(db, t["id"]), to)
        if why:
            wrong.append(f"task {t['id']} can't go to {eng.called(cfg, to)}: {why}")
        out.append(f"task {t['id']} of {name} goes to {eng.called(cfg, to) if to else 'anybody'}"
                   + (", still stopped" if t["hold"] else ""))
        eng.note(db, "eng", t["id"], out[-1])
    db.execute("DELETE FROM message WHERE member = ?", (i,))
    return out


# --- what a member hears of it
def heard_of(cfg, i): return [cfg["members"][i]["name"], ", ".join(cfg["meta"]["lead"])]


def news(db, i):
    """Its own new name or the lead's, in one line, once. Nothing before the first eng team apply."""
    heard, cfg = loop.value(db, "heard"), eng.team()
    if heard is None or i not in cfg["members"] or heard.get(i) == heard_of(cfg, i):
        return []
    before, (name, lead) = (heard.get(i) or [None])[0], heard_of(cfg, i)
    loop.value(db, "heard", {**heard, i: [name, lead]})
    changed = f" now (before: {before})" if before not in (None, name) else ""
    return [f"Your name is {name}{changed}. The lead is {lead}"]
