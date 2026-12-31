"""Read-only rows for AEM-managed jobs and unresolved job escalations."""
import shlex
import time

from .cells import ago, clean, cut
from .navigation import Row
from .timers import stamp

_STATE_STYLE = {
    "silent": ("🔇", "red", 0),
    "late": ("🚨", "red", 1),
    "on time": ("🟢", "green", 2),
    "scheduled": ("📅", "cyan", 3),
    "paused": ("🧊", "dim", 4),
    "ended": ("🏁", "dim", 5),
}


def job_lead_rows(s, now):
    """Render unresolved job and unmanaged process escalations for Needs the Lead."""
    watches = s.get("job_watch") or {}
    unresolved = [w for w in watches.values() if w.get("escalated") and not w.get("closed")]
    unresolved.sort(key=lambda w: (w.get("started") or 0, w.get("item") or 0))
    rows = []
    for w in unresolved:
        item_id = w.get("item", "?")
        owner = s["called"].get(w.get("owner"), w.get("owner") or "-")
        state = clean(w.get("state") or "late")
        age = ago(now - w["started"]) if w.get("started") is not None else "-"
        out_age = ago(now - w["last_output"]) if w.get("last_output") is not None else "none"
        text = clean(w.get("detail") or w.get("name") or "job")
        rows.append([
            ("🚨 ", ""),
            (f"job #{item_id} ", "bold"),
            (owner, "red"),
            (f" {state} {age} out {out_age} ", "dim"),
            (text, "red"),
        ])
    procs = [(k, p) for k, p in (s.get("job_process") or {}).items() if p.get("lead") and not p.get("closed")]
    procs.sort(key=lambda kv: (kv[1].get("lead") or 0, kv[1].get("started") or 0, kv[0]))
    for key, p in procs:
        pid = clean(str(key).partition(":")[0])
        owner = s["called"].get(p.get("owner"), p.get("owner") or p.get("name") or "-")
        program = clean(p.get("program") or "command")
        age = ago(now - p["started"]) if p.get("started") is not None else "-"
        status = "blocked" if p.get("blocked") else "outside AEM"
        rows.append([
            ("🚨 ", ""),
            (f"proc #{pid} ", "bold"),
            (owner, "red"),
            (f" {program} {age} ", "dim"),
            (status, "red"),
        ])
    return rows


def _job_state(status, started, ended, eta_at, last_out, hb_sec, watch, now):
    if status in ("done", "cancelled"):
        return "ended"
    if status == "paused":
        return "paused"
    if status in ("active", "waiting"):
        return "scheduled"
    if ended is not None:
        return "ended"
    if watch and watch.get("state") in _STATE_STYLE:
        return watch["state"]
    if hb_sec is not None and started is not None:
        ref = last_out if last_out is not None else started
        if now - ref > hb_sec:
            return "silent"
    if eta_at is not None and now > eta_at:
        return "late"
    return "on time"


def _job_entries(s, now):
    watches = s.get("job_watch") or {}
    answers = s.get("job_answers") or {}
    progress_map = s.get("job_progress") or {}
    seen, entries = set(), []
    for item in s.get("jobs", []):
        run = item.get("last") or {}
        token = run.get("token")
        if token:
            seen.add(token)
        entries.append(_build_entry(item, run, token, watches.get(token), answers.get(token), progress_map.get(token), now))
    for token, watch in watches.items():
        if token in seen:
            continue
        item = {"id": watch.get("item", "?"), "name": watch.get("name") or "job", "owner": watch.get("owner") or "-",
                "due": None, "status": "done" if watch.get("state") == "ended" else "running", "spec": {}}
        run = {"token": token, "started": watch.get("started")}
        entries.append(_build_entry(item, run, token, watch, answers.get(token), progress_map.get(token), now))
    entries.sort(key=lambda e: (e["rank"], 0 if e["escalated"] else 1,
                                -(e["ended"] or e["started"] or 0) if e["state"] == "ended" else (e["eta_at"] or e["due"] or e["started"] or 0),
                                str(e["id"])))
    return entries


def _build_entry(item, run, token, watch, answer, progress, now):
    spec = item.get("spec") or {}
    started = watch.get("started") if watch and watch.get("started") is not None else run.get("started")
    ended = run.get("ended")
    eta_at = (watch.get("eta_at") if watch and watch.get("eta_at") is not None
              else answer.get("eta_at") if answer and answer.get("eta_at") is not None
              else (started + spec["eta"]) if started is not None and spec.get("eta") is not None else None)
    last_out = max((source["last_output"] for source in (watch, progress)
                    if source and source.get("last_output") is not None), default=None)
    state = _job_state(item.get("status"), started, ended, eta_at, last_out, spec.get("heartbeat"), watch, now)
    escalated = bool(watch and watch.get("escalated") and not watch.get("closed"))
    return dict(id=item["id"], name=item.get("name") or "job", owner=item.get("owner") or "-",
                due=item.get("due"), status=item.get("status"), spec=spec, run=run, token=token,
                watch=watch, answer=answer, progress=progress, started=started, ended=ended,
                eta_at=eta_at, last_out=last_out, state=state, escalated=escalated,
                rank=_STATE_STYLE[state][2])


def _job_hint(entry, blocker):
    state, status, answer, run = entry["state"], entry["status"], entry["answer"], entry["run"]
    if status == "cancelling":
        return "cancelling"
    if entry["escalated"]:
        return "lead! extend/log/cancel"
    if blocker and state in ("late", "silent"):
        return f"blocked: {clean(blocker)}"
    if state in ("late", "silent"):
        op = answer.get("op") if answer else None
        return {"extend": "extended", "log": "logged", "cancel": "cancelling"}.get(op, "extend/log/cancel")
    if state == "paused":
        return "resume"
    if state == "ended" and run.get("rc") not in (None, 0):
        return f"rc {run['rc']}"
    return ""


def _job_details(entry, owner_name, blocker, now):
    spec, run, watch, answer, progress = entry["spec"], entry["run"], entry["watch"], entry["answer"], entry["progress"]
    state, item_id = entry["state"], entry["id"]
    esc = " (escalated)" if entry["escalated"] else " (closed)" if watch and watch.get("closed") else ""
    details = [f"State   {state}{esc}", f"Owner   {owner_name}"]
    if entry["started"] is not None:
        details.append(f"Started   {stamp(entry['started'])}")
    if entry["eta_at"] is not None:
        details.append(f"ETA   {stamp(entry['eta_at'])}")
    if spec.get("heartbeat") is not None:
        details.append(f"Heartbeat   {spec['heartbeat']}s")
    if entry["last_out"] is not None:
        details.append(f"Last output   {ago(now - entry['last_out'])} ago ({stamp(entry['last_out'])})")
    elif entry["started"] is not None:
        details.append("Last output   none")
    if entry["ended"] is not None:
        details.append(f"Ended   {stamp(entry['ended'])}   {run.get('result', '')}".rstrip())
    if entry["due"] is not None and entry["started"] is None:
        details.append(f"Due   {stamp(entry['due'])}")
    if answer:
        why = f" ({clean(answer['reason'])})" if answer.get("reason") else ""
        details.append(f"Answer   {answer['op']} at {stamp(answer.get('at'))}{why}")
    if blocker:
        details.append(f"Blocker   {clean(blocker)}")
    if watch and watch.get("detail"):
        details.append(f"Detail   {clean(watch['detail'])}")
    if spec.get("argv"):
        details.append("Command   " + shlex.join(spec["argv"]))
    elif spec.get("script"):
        details.append("Script   /bin/sh")
    if run.get("log"):
        details.append("Log   " + run["log"])
    if progress:
        if progress.get("children"):
            details.append("Children   " + ", ".join(clean(c) for c in progress["children"]))
        if progress.get("survivors"):
            details.append("Survivors   " + ", ".join(clean(x) for x in progress["survivors"]))
        if progress.get("ssh"):
            details.append("SSH   yes")
        if progress.get("lines"):
            details.extend(["Last output lines", *(clean(line) for line in progress["lines"][-5:])])
    if state in ("late", "silent", "on time"):
        details.append(f'Actions   aem job extend {item_id} 10m "WHY" | aem job log {item_id} | aem job cancel {item_id}')
    elif state == "paused":
        details.append(f"Actions   aem job resume {item_id} | aem job cancel {item_id}")
    elif state == "scheduled":
        details.append(f"Actions   aem job pause {item_id} | aem job cancel {item_id}")
    return details


def jobs_part(s, now, width=80):
    """Render the Jobs pane, prioritizing late and silent jobs."""
    rows, urgent = [], 0
    name_cap = 14 if width < 70 else 22
    for entry in _job_entries(s, now):
        state = entry["state"]
        sign, colour, _ = _STATE_STYLE[state]
        if state in ("late", "silent"):
            urgent += 1
        owner_name = s["called"].get(entry["owner"], entry["owner"] or "-")
        blocker = (s.get("states") or {}).get(entry["owner"], {}).get("job_blocker")
        if state in ("on time", "late", "silent") and entry["started"] is not None:
            eta_dur = ago(entry["eta_at"] - entry["started"]) if entry["eta_at"] is not None else "-"
            age_eta = f"{ago(now - entry['started'])}/{eta_dur}"
        elif state == "scheduled":
            age_eta = "due" if not entry["due"] or entry["due"] <= now else f"in {ago(entry['due'] - now)}"
        elif state == "paused":
            age_eta = "paused"
        elif state == "ended" and entry["ended"] is not None and entry["started"] is not None:
            age_eta = f"ran {ago(entry['ended'] - entry['started'])}"
        else:
            age_eta = clean((entry["run"] or {}).get("result") or state)
        out_str = (f"out {ago(now - entry['last_out'])}" if entry["last_out"] is not None
                   else "out none" if entry["started"] is not None else "")
        hint = _job_hint(entry, blocker)
        short_name = cut(clean(entry["name"]), name_cap).rstrip()
        parts = [
            (sign + " ", ""),
            (f"#{entry['id']} ", "bold"),
            (short_name + " ", "dim" if state == "ended" else ""),
            (owner_name + " ", "cyan"),
            (state + " ", colour),
            (age_eta + " ", ""),
            (out_str + " " if out_str else "", "dim"),
            (hint, "yellow" if state in ("late", "silent") else "dim"),
        ]
        rows.append(Row(parts, ("job", entry["id"], entry["token"] or ""), f"Job #{entry['id']} · {clean(entry['name'])}",
                        *_job_details(entry, owner_name, blocker, now)))
    more = f"{len(rows)} ({urgent} attention)" if urgent else str(len(rows)) if rows else "no jobs"
    return "🔧", "Jobs", "cyan", more, rows
