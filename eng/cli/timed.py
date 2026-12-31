"""Member requests for scheduled messages, commands, and scripts."""
from dataclasses import asdict
import fcntl
import json
from pathlib import Path
import sys
import time

from domain.clock import ClockTime
from domain.errors import No
from domain.job_gate import jobs_enabled
from domain.team import lead_only
from domain.timed import Trigger, duration
from engine import job_answers
from engine.job_shim import digest as file_digest
from engine.logs import log_anchor, open_log
from store.db import folder
from store.timed import TimedRepo
from views.timed import details
from views.timers import stamp

REASON_MOST = 200
RUN_HOW = "aem job run --eta 12m -- COMMAND"


def register(add):
    for kind in ("schedule", "job", "monitor"):
        parser = add(kind)
        actions = ["list", "show", "pause", "resume", "cancel"]
        actions += ["add"] if kind == "schedule" else ["run", "extend", "log", "archive-list"] if kind == "job" else ["add", "log"]
        parser.add_argument("operation", choices=actions)
        parser.add_argument("id", type=int, nargs="?")
        if kind == "job":
            parser.add_argument("extra", nargs="*", metavar="TIME WHY", help="for extend")
            parser.add_argument("--eta", help="how long you expect each run to take, such as 12m")
            parser.add_argument("--heartbeat", help="how often the job promises to print something")
        parser.add_argument("--name")
        parser.add_argument("--all", action="store_true")
        timing = parser.add_mutually_exclusive_group()
        for option in ("at", "in", "daily", "every"):
            timing.add_argument("--" + option)
        parser.add_argument("--until")
        parser.add_argument("--max-runs", type=int)
        if kind == "schedule":
            parser.add_argument("--message", default="")
            continue
        payload = parser.add_mutually_exclusive_group()
        if kind == "monitor":
            payload.add_argument("--log")
            parser.add_argument("--match", action="append")
        payload.add_argument("--file")
        payload.add_argument("--stdin", action="store_true")
        parser.add_argument("--cwd", default=".")
        parser.add_argument("--timeout", default=None if kind == "job" else "10s",
                            help="hard limit. A job gets 3 times its ETA, at least 10m" if kind == "job" else None)
        parser.add_argument("--machine")
        wake = parser.add_mutually_exclusive_group()
        wake.add_argument("--wake", choices=("always", "fail", "never"), default="always")
        wake.add_argument("--wake-match")


def job_limits(args):
    """The ETA, heartbeat and hard limit of a new job. Every end of a job wakes its owner."""
    if args["wake"] != "always" or args["wake_match"] is not None:
        raise No("every job end wakes its owner: leave out --wake and --wake-match. A command monitor can filter")
    if args.get("eta") is None:
        raise No(f"say how long the job should take, such as: {RUN_HOW}. It is a guess, --timeout is the limit")
    eta = duration(args["eta"])
    limits = dict(eta=eta, timeout=duration(args["timeout"]) if args["timeout"] is not None else max(3 * eta, 600))
    if args.get("heartbeat") is not None:
        limits["heartbeat"] = duration(args["heartbeat"])
    return limits


def payload(kind, args, cfg):
    if kind == "schedule":
        if args.get("argv"):
            raise No("use job run to schedule a command")
        return dict(message=args["message"], wake="always")
    if args.get("log") is not None or args.get("match"):
        return log_spec(args)
    if not (jobs_enabled(cfg) if kind == "job" else cfg["meta"].get("shell_gate")):
        raise No("set meta.shell_gate to the team's command wrapper before hosting commands")
    limits = job_limits(args) if kind == "job" else dict(timeout=duration(args["timeout"]))
    machine = args["machine"]
    if machine and machine not in cfg.get("machines", {}):
        raise No(f"unknown machine: {machine}")
    argv, script, digest = args.get("argv", []), "", None
    cwd = Path(args["cwd"]).resolve()
    if not cwd.is_dir():
        raise No("working directory is missing")
    if args["file"]:
        path = (cwd / args["file"]).resolve()
        if not path.is_file():
            raise No("expected a regular file")
        digest = file_digest(path)
        argv = [str(path), *argv]
    elif args["stdin"]:
        script = sys.stdin.read()
        if argv or not script.strip():
            raise No("--stdin requires a nonempty script and no command")
    elif not argv or not argv[0]:
        raise No("supply --file, --stdin or -- COMMAND")
    if args["wake_match"] == "":
        raise No("empty match")
    return dict(argv=argv, script=script, sha256=digest, cwd=str(cwd), **limits,
                machine=machine, wake=args["wake"], match=args["wake_match"])


def log_spec(args):
    if not args["log"] or not args["match"] or any(not m or "\n" in m for m in args["match"]):
        raise No("use --log FILE with --match TEXT")
    if args.get("argv") or args["machine"] or args["wake_match"] is not None or args["wake"] != "always":
        raise No("a log monitor only watches new text")
    path = (Path(args["cwd"]) / args["log"]).resolve()
    if path.exists() and not path.is_file():
        raise No("expected a regular file")
    found = log_anchor(path)
    pos, anchor = found if found else (0, None)
    return dict(log=str(path), pos=pos, anchor=anchor,
                matches=args["match"], wake="always")


def request(kind, args, cfg):
    now = time.time()
    option = next((k for k in ("at", "in", "daily", "every") if args[k] is not None), "now")
    until = ClockTime.parse(args["until"]).next_after(now) if args["until"] else None
    trigger = Trigger(option, args.get(option, ""), until, args["max_runs"])
    if option == "every" and duration(trigger.value) < (10 if kind == "monitor" else 60):
        raise No("interval too short")
    if kind == "monitor" and option != "every":
        raise No("monitor add requires --every")
    due = trigger.next_after(now)
    if due is None:
        raise No("first run is after --until")
    return due, dict(trigger=asdict(trigger), **payload(kind, args, cfg))


def run(kind, who, args, cfg, data):
    if who not in cfg["members"] and who not in cfg["meta"]["lead"]:
        raise No("unknown owner")
    op, item = args["operation"], args["id"]
    check_arguments(args)
    if op == "archive-list":
        lead_only(cfg, who, "list runs for archival")
        with data() as db:
            rows = TimedRepo(db).archive_candidates(time.time() - 7 * 86400, item)
        return archive_list(rows)
    if op in ("add", "run"):
        if item is not None:
            raise No("new request cannot specify an id")
        due, spec = request(kind, args, cfg)
        with data() as db:
            item = TimedRepo(db).add(kind, args["name"] or kind, who, due, spec)
        limits = f". ETA {spec['eta']}s, hard limit {spec['timeout']}s" if "eta" in spec else ""
        return f"{kind} {item} scheduled for {stamp(due)}{limits}"
    with data() as db:
        repo = TimedRepo(db)
        if op == "list":
            rows = repo.items(kind, active=not args["all"])
            return "\n".join(f"{r['id']}  {r['status']}  {r['owner']}  {r['name']}" for r in rows) or "none"
        row = repo.get(item, kind)
        if op == "show":
            return "\n".join([f"{kind} {item}  {row['name']}  {row['owner']}  {row['status']}", *details(row)])
        if who != row["owner"] and who not in cfg["meta"]["lead"]:
            raise No("only the owner or lead may do that")
        if op == "extend":
            return extend(db, job_answers.running(row, op), args["extra"])
        if op != "log":
            if kind == "job" and op == "cancel" and row["status"] == "running":
                job_answers.record(db, row, op, time.time())
            return change(repo, row, op)
        path = row["last"].get("log")
    if not path:
        raise No("no log yet")
    with open_log(path) as (f, info):
        f.seek(max(0, info.st_size - 65536))
        text = f.read(65536).decode(errors="replace")
    if kind == "job":
        acknowledge(data, row)
    return text


def check_arguments(args):
    op, extra = args["operation"], args.get("extra") or []
    if op == "extend" and len(extra) != 2:
        raise No('use: aem job extend ID 10m "WHY"')
    if op != "extend" and extra:
        raise No(f"unexpected arguments: {' '.join(extra)}")
    if op != "run" and (args.get("eta") is not None or args.get("heartbeat") is not None):
        raise No("--eta and --heartbeat are for job run")


def extend(db, row, extra):
    more, why = duration(extra[0]), " ".join(extra[1].split())
    if not why or len(why) > REASON_MOST:
        raise No(f"say why in 1 to {REASON_MOST} characters")
    now = time.time()
    answer = job_answers.record(db, row, "extend", now, why, more)
    limit = row["last"]["started"] + row["spec"]["timeout"]
    first = ", which comes first" if limit < answer["eta_at"] else ""
    return f"job {row['id']} is now expected at {stamp(answer['eta_at'])}. The hard limit stays {stamp(limit)}{first}"


def acknowledge(data, row):
    """Reading the log of a running job answers its check-in. A newer run is not answered."""
    with data() as db:
        now = TimedRepo(db).get(row["id"], "job")
        if now["status"] == "running" and now["last"]["token"] == row["last"]["token"]:
            job_answers.record(db, now, "log", time.time())


def archive_list(rows):
    root = Path(folder(), "jobs")
    found = []
    if root.is_symlink():
        return "[]"
    for row in rows:
        base = Path(row["log"])
        directory = root / str(row["item"])
        if base.parent != directory or base.name != f"{row['token']}.log" or directory.is_symlink():
            continue
        lock = base.with_suffix(".lock")
        if lock.is_symlink():
            continue
        if lock.exists():
            try:
                with open_log(lock) as (stream, _):
                    fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                continue
        paths = [base.with_suffix(ext) for ext in (".log", ".sh", ".exit", ".lock", ".cancel", ".progress")]
        files = [str(path) for path in paths if not path.is_symlink() and path.is_file()]
        if files:
            found.append({k: row[k] for k in ("run", "item", "kind", "ended")} | {"files": files})
    return json.dumps(found, indent=2)


def change(repo, row, op):
    status = row["status"]
    if op == "cancel" and status in ("running", "active", "waiting", "paused"):
        new = "cancelling" if status == "running" else "cancelled"
    elif op == "pause" and status in ("active", "waiting"):
        new = "paused"
    elif op == "resume" and status == "paused":
        new = "active"
    else:
        raise No(f"cannot {op} while {status}")
    repo.change(row["id"], new)
    return new
