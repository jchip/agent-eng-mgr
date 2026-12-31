"""Remote member observations, delivery and scoped requests inside the central transaction."""
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import os
import time

from domain import remote
from domain.errors import No
from store import chat_eligible, reports, tasks
from store.db import get
from store.state import value
from . import chat, session_activity
from .remote_hub import KEY, QUEUED, WAIT, load, outcome, owner, presence, submit
from .work_handoff import is_look


def readings(db, cfg):
    """Project only normalized readings into the round's temporary member records."""
    if not cfg.get("remotes"):
        return {}
    saved, now, result = load(db), time.time(), {}
    for name, bound in cfg["remotes"].items():
        for who in bound["members"]:
            seen = saved["members"].get(who, {})
            there = presence(saved, who, now)
            state = seen.get("state") if there == "online" else "unreadable" if there == "offline" else "gone"
            row = dict(state=state, since=None, used=0, presence=there, host=bound["host"], connector=name)
            if there == "online":
                row.update({k: seen[k] for k in ("session", "used", "model", "quota") if k in seen})
                if "model" in row:
                    row["model_source"] = "state"
                if "used" not in seen:
                    row["context_unknown"] = True
            result[who] = row
    return result


def needs_files(db, task):
    return (task["job"] or (value(db, "deferred") or {}).get(str(task["id"]))
            or any(r["file"] for r in reports.questions_and_answers(db, task["id"])))


def cancel_withdrawn(db, cfg):
    """Before polling, retire unsent actions whose permission was withdrawn during the wait."""
    saved, changed = load(db), False
    live = value(db, "mode") == "live"
    bindings = cfg.get("remotes", {})
    for who, actions in saved["actions"].items():
        name = owner(bindings, who)
        allowed = bindings[name]["members"][who] if name and live and not cfg["members"][who].get("out") else ()
        for item in actions:
            if item["state"] == QUEUED and item["action"] not in allowed:
                item.update(state=remote.REFUSED, reason="permission withdrawn")
                changed = True
    if changed:
        value(db, KEY, saved)


def deliver(data, team, bindings, who, action, session, token=None):
    """Queue a typed action, without constructing a central command or holding a lock while waiting."""
    try:
        with data() as db:
            cfg = team()
            seen = readings(db, cfg).get(who, {})
            if (value(db, "mode") != "live" or cfg.get("remotes") != bindings or cfg["members"][who].get("out")
                    or seen.get("state") != "idle" or not session or seen.get("session") != session
                    or action not in bindings[owner(bindings, who)]["members"][who]):
                raise No("remote target changed or unavailable")
            if token and chat_eligible.token(db, who) != token:
                raise No("inbox changed")
            no = submit(db, bindings, who, action, {}, time.time())
    except No as error:
        return False, str(error)
    end = time.monotonic() + WAIT
    while True:
        time.sleep(.05)
        with data() as db:
            result = outcome(db, who, no, time.time(), give_up=time.monotonic() >= end)
        if result:
            return result[0] == remote.DELIVERED, " ".join(result)


def _work(db, handoff, work_reports, who, op, args, request_id):
    """Project fields at the handoff boundary, before any central commands or paths are formatted."""
    result = {"tasks": []}

    def present(db, member, task, head, out):
        t = get(db, task["id"])
        if needs_files(db, t):
            result["needs_central_files"] = t["id"]
            return
        session_activity.worked(db, member)
        fields = {k: t[k] for k in ("id", "title", "kind", "level", "priority", "done_when", "side", "due")}
        answers = [r["line"] for r in reports.questions_and_answers(db, t["id"]) if r["state"] == "ANSWER"]
        result["tasks"].append(dict(fields, answers=answers, look=is_look(db, t),
                                    machines=tasks.linked(db, t["id"], "machines"),
                                    quiet=(value(db, "task_quiet") or {}).get(str(t["id"]))))

    def stop(task, member):
        result["stop"] = dict(task=task["id"], reason=task["hold"])
        return ""

    data = lambda: nullcontext(db)
    work = replace(handoff, data=data, present_task=present, stop_text=stop)
    if op == "next":
        work.give(db, work.team(), who, args.get("task"))
    else:
        submit = replace(work_reports, data=data, give=work.give, context_limit=lambda *_: None)
        _report(submit, handoff.folder(), who, request_id, **args)
        result["stored"] = dict(task=args["task"], state=args["state"])
    return result


def _report(submit, folder, who, request_id, task, state, line, text="", **flags):
    """Publish inline content only after normal report validation and ownership checks."""
    def store(db, no, kind, member, summary, path):
        if path:
            try:
                with open(path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
                    file.write(text)
            except FileExistsError:  # A rolled-back database transaction may already have written this report.
                if Path(path).is_symlink() or Path(path).read_bytes() != text.encode():
                    raise No("report content changed")
        return submit.store_report(db, no, kind, member, summary, path)

    path = str(Path(folder) / f"report-{who}-{request_id}.md") if text.strip() else ""
    report = replace(submit, file_path=lambda path: path, store_report=store)
    report.report(who, task, state, line, path, **flags)


def operations(bindings, handoff, work_reports):
    def run(op, db, who, args, request_id):
        cfg = handoff.team()
        if cfg.get("remotes") != bindings or not owner(bindings, who) or who in cfg["meta"]["lead"]:
            raise No("remote binding changed")
        if any(type(v) is int and not 0 <= v < 10**7 for v in args.values()):
            raise No("invalid number")
        try:
            if op in ("next", "report"):
                data = _work(db, handoff, work_reports, who, op, args, request_id)
            else:
                params = {"ref" if k == "chat" else k: v for k, v in args.items()}
                data = chat.run(db, cfg, who, op.removeprefix("chat-"), **params)
        except No:
            raise No(f"{op} refused. Check assignment, report requirements or chat membership") from None
        encoded = json.dumps(data)
        if len(json.dumps(encoded)) > remote.LIMIT - 1024:
            raise No("reply too large")
        return encoded

    return {op: partial(run, op) for op in ("next", "report", "inbox", "chat-read", "chat-send", "chat-ack")}
