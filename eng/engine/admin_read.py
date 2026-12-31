"""Task histories and team statistics."""

import time

from domain.task import review_status

from domain.team import called, cut, union
from store import reports, tasks as task_store
from store.db import get


def show(team, data, describe, /, no):
    cfg = team()
    with data() as db:
        t = get(db, no)
        lines = [describe(db, t), f"State: {t['state']}" + (f" ({called(cfg, t['member'])})" if t["member"] else "")]
        if "verdict" in t.keys():
            lines.append(review_status(t))
        for r in reports.log(db, no):
            lines.append(f"{time.strftime('%m-%d %H:%M', time.localtime(r['at']))} {called(cfg, r['who'])}: {r['act']}")
        lines += [f"File: {file}" for file in reports.files(db, no)]
        return "\n".join(lines)


def spans(is_look, /, db, cfg, now):
    """{member: {"worked": [(from, to)], "waited": [(from, to)]}}, rebuilt from the log and the reports of every task."""
    out = {w: {"worked": [], "waited": []} for w in cfg["members"]}
    for t in task_store.all_tasks(db):
        no = t["id"]
        look = is_look(db, t)
        run = wait = None
        for at, _, kind, who in reports.events(db, no):
            if kind == "start" and not run:
                run = (who, at)
            if kind in ("ANSWER", "start", "DONE", "GO") and wait:
                out.get(wait[0], {"waited": []})["waited"].append((wait[1], at))
                wait = None
            if kind in ("DONE", "GO", "RED", "NOGO", "QUESTION", "WAIT", "back") and run:
                out.get(run[0], {"worked": []})["worked"].append((run[1], at))
                run = None
            if kind == "QUESTION" or (kind == "RED" and not look):
                wait = (who, at)
        end = min(now, t["changed"])
        if run:
            out.get(run[0], {"worked": []})["worked"].append((run[1], now if t["state"] == "RUNNING" else end))
        if wait:
            out.get(wait[0], {"waited": []})["waited"].append((wait[1], now if t["state"] in ("WAITS", "RED") else end))
    return out


def stats(team, data, spans, hm, /, hours=24):
    """Per member: the time worked, waited and free, the tasks done, and the notices to the lead per hour. From the
    database only, over the last HOURS hours or since the team began."""
    cfg, now = team(), time.time()
    with data() as db:
        lo = max(now - hours * 3600, reports.first_log_time(db, now))
        span, made = max(now - lo, 1), spans(db, cfg, now)
        rows = []
        for who in cfg["members"]:
            worked = union(made[who]["worked"], lo, now)
            waited = cut(union(made[who]["waited"], lo, now), worked)
            w, q = sum(b - a for a, b in worked), sum(b - a for a, b in waited)
            done = reports.done_count(db, who, lo)
            sent = reports.notice_count(db, lo, who)
            rows.append((called(cfg, who), w, q, span - w - q, done, sent * 3600 / span))
        total = reports.notice_count(db, lo)
    out = [f"{cfg['meta']['project']}: the last {span / 3600:.1f} hours, since {hm(lo)}",
           f"{'member':<14}{'worked':>9}{'waited':>9}{'free':>9}{'done':>6}{'notices/h':>11}"]
    out += [f"{n:<14}{w / 60:>5.0f} min{q / 60:>5.0f} min{f / 60:>5.0f} min{d:>6}{r:>11.1f}" for n, w, q, f, d, r in rows]
    out.append(f"notices to the lead: {total} in {span / 3600:.1f} hours, {total * 3600 / span:.1f} per hour")
    return "\n".join(out)
