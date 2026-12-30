"""Member requests for scheduled messages, commands, and scripts."""
from dataclasses import asdict
import fcntl
import json
from pathlib import Path
import sys
import time

from domain.clock import ClockTime
from domain.errors import No
from domain.team import lead_only
from domain.timed import Trigger, duration
from engine.job_shim import digest as file_digest
from engine.logs import log_anchor, open_log
from store.db import folder
from store.timed import TimedRepo
from views.timed import details
from views.timers import stamp


def register(add):
    for kind in ("schedule", "job", "monitor"):
        parser = add(kind)
        actions = ["list", "show", "pause", "resume", "cancel"]
        actions += ["add"] if kind == "schedule" else ["run", "log", "archive-list"] if kind == "job" else ["add", "log"]
        parser.add_argument("operation", choices=actions)
        parser.add_argument("id", type=int, nargs="?")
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
        parser.add_argument("--timeout", default="30m" if kind == "job" else "10s")
        parser.add_argument("--machine")
        wake = parser.add_mutually_exclusive_group()
        wake.add_argument("--wake", choices=("always", "fail", "never"), default="always")
        wake.add_argument("--wake-match")


def payload(kind, args, cfg):
    if kind == "schedule":
        if args.get("argv"):
            raise No("use job run to schedule a command")
        return dict(message=args["message"], wake="always")
    if args.get("log") is not None or args.get("match"):
        return log_spec(args)
    if not cfg["meta"].get("shell_gate"):
        raise No("set meta.shell_gate to the team's command wrapper before hosting commands")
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
    return dict(argv=argv, script=script, sha256=digest, cwd=str(cwd), timeout=duration(args["timeout"]),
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
        return f"{kind} {item} scheduled for {stamp(due)}"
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
        if op != "log":
            return change(repo, row, op)
        path = row["last"].get("log")
    if not path:
        raise No("no log yet")
    with open_log(path) as (f, info):
        f.seek(max(0, info.st_size - 65536))
        return f.read(65536).decode(errors="replace")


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
        paths = [base.with_suffix(ext) for ext in (".log", ".sh", ".exit", ".lock", ".cancel")]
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
