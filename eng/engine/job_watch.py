"""Check in once on a late or silent job, and bring to the lead what its owner does not answer."""
from store.state import read, value
from views.cells import ago
from views.timed import terminal_text
from .eligibility import can_wake

ANSWER = 300        # seconds that an owner has to answer
REFRESH = 30        # the time of the last output is saved at most so often
KEEP = 86400        # an ended run stays in the shared state for a day
CANNOT = {"gone": "has no session", "waiting": "waits in a dialog"}


def begin(item):
    last = item["last"]
    return dict(item=item["id"], name=item["name"], owner=item["owner"], started=last["started"], eta_at=None,
                last_output=None, state="on time", escalated=False, detail="", closed=False,
                misses=0, asked=0, asked_at=0, escalated_at=0, refreshed=0)


def step(item, old, answer, stuck, seen, now):
    """(the run's next record, what it missed now, why the lead must know). Without news the record is unchanged.
    `stuck` says why no check-in can reach the owner, or is None.
    Everything that was told is in the record, so a restart repeats and forgets nothing."""
    spec, answer, w = item["spec"], answer or {}, dict(old)
    answered, output = answer.get("at") or 0, seen.get("last_output")
    eta_at = answer.get("eta_at") or (w["started"] + spec["eta"] if spec.get("eta") else None)
    late = eta_at is not None and now >= eta_at
    silent = bool(spec.get("heartbeat")) and now >= max(w["started"], output or 0) + spec["heartbeat"]
    w.update(eta_at=eta_at, state="silent" if silent else "late" if late else "on time")
    if w["escalated"] and answered >= w["escalated_at"]:
        w["closed"] = True
    missed = []
    if late and w.get("told_eta") != eta_at:
        missed.append("late")
        w.update(told_eta=eta_at, misses=w["misses"] + 1)
    if silent and not w.get("told_silent"):
        missed.append("silent")
        w["told_silent"] = True
    if missed:
        w["asked"] += 1
        if not w["asked_at"] or answered >= w["asked_at"]:
            w["asked_at"] = now
    why = None
    if "late" in missed and w["misses"] > 1:
        why = "missed its ETA again"
    elif w["asked_at"] > max(answered, w["escalated_at"]):
        why = stuck or ("got no answer in 5 minutes" if now >= w["asked_at"] + ANSWER else None)
    if why:
        w.update(escalated=True, closed=False, escalated_at=now, detail=why)
    if output != w["last_output"] and (w != old or now >= w["refreshed"] + REFRESH):
        w.update(last_output=output, refreshed=now)
    return w, missed, why


def undelivered(cfg, who, member, failed):
    """Why a check-in does not reach its owner, or None. A lead reads its notices, and a busy member gets it later."""
    if who in cfg["meta"].get("lead", ()):
        return None
    m = cfg["members"].get(who)
    why = ("is not in the team any more" if m is None else "is marked out" if m.get("out")
           else f"is blocked by {member['job_blocker']}" if member.get("job_blocker")
           else "has no answer_send, so AEM cannot wake it" if not can_wake(m)
           else CANNOT.get(member.get("state")))
    if why:
        return f"cannot reach its owner, who {why}"
    if failed:
        return f"cannot wake its owner: {one_line(failed[1].partition('. It should get ')[0])}"


def start(db, item, now):
    """Record a new run. Old ends and the answers to them go."""
    watches = {k: w for k, w in (read(db, "job_watch") or {}).items()
               if w["state"] != "ended" or now - w["ended"] < KEEP}
    value(db, "job_watch", {**watches, item["last"]["token"]: begin(item)})


def end(db, item, now, result, seen):
    watches, token = read(db, "job_watch") or {}, item["last"]["token"]
    w = dict(watches.get(token) or begin(item), state="ended", ended=now, detail=one_line(result))
    w["closed"] = w["escalated"]
    w["last_output"] = seen.get("last_output") or w["last_output"]
    value(db, "job_watch", {**watches, token: w})


def one_line(text):
    return " ".join(terminal_text(text).split())


def answers(item):
    return f'aem job extend {item} 10m "WHY", aem job cancel {item} or aem job log {item}'


def output(seen):
    rows = [f"  | {line}" for line in seen.get("lines") or []]
    return ["Last lines:", *rows] if rows else ["No output yet"]


def checkin_text(item, w, missed, seen, now):
    eta = f"ETA {ago(w['eta_at'] - w['started'])}" if w["eta_at"] else "no ETA"
    last = seen.get("last_output")
    what = " and ".join({"late": "past its ETA", "silent": "missed its heartbeat"}[m] for m in missed)
    children = seen.get("children") or []
    return "\n".join([f"{what}. Running {ago(now - w['started'])}, {eta}, last output {ago(now - last) + ' ago' if last else 'none'}",
                      *output(seen), "Processes: " + ("; ".join(map(one_line, children)) or "none seen"),
                      f"Answer with one of: {answers(item['id'])}"])


def lead_text(item, why, seen, now):
    last = seen.get("last_output")
    return (f"{why}. Running {ago(now - item['last']['started'])}, last output {ago(now - last) + ' ago' if last else 'none'}. "
            f"To close: {answers(item['id'])}")


def end_text(item, rc, result, ended, seen):
    path = item["last"]["log"]
    rows = [f"{result}, exit {rc}, ran {ago(ended - item['last']['started'])}" + (f", log {path}" if path else ""), *output(seen)]
    if item["spec"].get("match") or item["spec"].get("wake", "always") != "always":
        rows[0] += ". Its --wake filter no longer applies to jobs"
    if alive := seen.get("survivors"):
        rows.append("Still alive: " + "; ".join(map(one_line, alive)))
    if seen.get("ssh") and result != "finished":
        rows.append("An ssh was stopped here. Its far side may still run")
    return "\n".join(rows)


def open_escalations(db):
    """What stays with the lead until it is closed: jobs without an answer and blocking commands outside AEM."""
    found = [dict(key=w["notice"], owner=w["owner"], at=w["escalated_at"],
                  text=f"job {w['item']} {one_line(w['name'])}: {w['detail']}", close=answers(w["item"]))
             for w in (read(db, "job_watch") or {}).values() if w["escalated"] and not w["closed"]]
    found += [dict(key=f"job process {key}", owner=p["owner"], at=p["lead"], close="",
                   text=f"{one_line(p['name'])}: {one_line(p['program'])} still runs outside AEM")
              for key, p in (read(db, "job_process") or {}).items() if p.get("lead") and not p.get("closed")]
    return sorted(found, key=lambda e: e["at"])
