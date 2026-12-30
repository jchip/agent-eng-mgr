"""Claim under the DB lock. Only the detached child runs the payload."""
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from domain.timed import Trigger
from engine.logs import scan_tracked
from store.timed import TimedRepo
from store.machines import MachineRepo


def completed(path):
    result = path.with_suffix(".exit")
    if result.exists():
        return json.loads(result.read_text())
    with path.with_suffix(".lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if result.exists():
            return json.loads(result.read_text())
        # A vanished wrapper is not proof that its command stopped.
        return {"rc": -1, "result": "wrapper lost", "uncertain": True}


class JobRunner:
    def __init__(self, folder, notify, blocked):
        self.folder, self.notify, self.blocked = folder, notify, blocked
        self.children = []

    def pending(self, now, scan):
        self.reap_children()
        pending = TimedRepo.pending(self.folder, now)
        self.scans = {}
        for key, due, raw in pending:
            spec = json.loads(raw)
            if "log" in spec:
                pos, anchor = spec["pos"], spec.get("anchor")
                self.scans[key] = due, pos, anchor, scan_tracked(spec["log"], pos, spec["matches"], anchor, scan)
        return bool(pending)

    def reap_children(self):
        self.children = [p for p in self.children if p.poll() is None]

    def jobs_ready(self, jobs):
        """Probe job files without opening a database transaction."""
        self.reap_children()
        for status, log in jobs:
            if not log:
                return True
            path = Path(log)
            try:
                if status == "cancelling" and not path.with_suffix(".cancel").exists():
                    return True
                if completed(path) is not None:
                    return True
            except (OSError, ValueError):
                return True  # reconciliation records an uncertain outcome
        return False

    def tick(self, db, cfg, now, live):
        repo = TimedRepo(db)
        for item in repo.items(active=True):
            if item["status"] in ("running", "cancelling"):
                self.reconcile(repo, item, now)
            elif live and item["status"] != "paused" and item["due"] <= now:
                self.fire(repo, cfg, item, now)
                if not db.in_transaction:
                    # Launch commits the claim. Re-read the mode and requests on the next tick.
                    return

    def reconcile(self, repo, item, now):
        path = Path(item["last"]["log"])
        try:
            if item["status"] == "cancelling":
                path.with_suffix(".cancel").touch(exist_ok=True)
            outcome = completed(path)
            if outcome is not None:
                if not isinstance(outcome, dict) or not isinstance(outcome.get("rc"), int) or not isinstance(outcome.get("result"), str):
                    raise ValueError("invalid exit record")
                fields = ("rc", "result", "ended", "changed", "match", "uncertain")
                outcome = {k: outcome[k] for k in fields if k in outcome}
        except (OSError, ValueError):
            outcome = dict(rc=-1, result="wrapper lost", uncertain=True)
        if outcome:
            self.finish(repo, item, now, **outcome)

    def finish(self, repo, item, now, rc, result, ended=None, uncertain=False, changed=False, match=False):
        spec = item["spec"]
        trigger = Trigger(**spec["trigger"])
        due = trigger.next_after(now, item["due"], item["count"])
        if uncertain or item["status"] == "cancelling":
            due = None
        repo.finish(item, ended or now, rc, result, due, changed)
        if spec.get("machine") and not uncertain:
            MachineRepo(repo.db).release_job(item["id"])
        path = item["last"]["log"]
        wake = match if spec.get("match") else (
            spec["wake"] == "always" or (spec["wake"] == "fail" and rc != 0))
        if uncertain or (wake and item["status"] != "cancelling"):
            why = spec.get("message") or (f"{result}, exit {rc}, log {path}" if path else result)
            if uncertain and spec.get("machine"):
                why += f". Verify the process before releasing {spec['machine']}. Lease retained"
            self.notify(repo.db, item, now, why, uncertain)

    def fire(self, repo, cfg, item, now):
        token, spec = uuid.uuid4().hex, item["spec"]
        until = spec["trigger"]["until"]
        if until and now > until:
            repo.change(item["id"], "done")
            return
        if "log" in spec:
            self.monitor(repo, item, now, token)
            return
        if item["kind"] == "schedule":
            repo.start(item, now, token, None)
            self.finish(repo, repo.get(item["id"]), now, 0, "due")
            return
        gate, machine = cfg["meta"].get("shell_gate"), spec.get("machine")
        owner = item["owner"]
        available = owner in cfg["meta"]["lead"] or (owner in cfg["members"] and not cfg["members"][owner].get("out"))
        if not available or not gate or (machine and self.blocked(repo.db, cfg, machine)):
            if item["status"] != "waiting":
                repo.change(item["id"], "waiting")
            return
        if machine:
            MachineRepo(repo.db).claim(machine, cfg["meta"]["project"], "job", item["id"], now + spec["timeout"])
        folder = Path(self.folder, "jobs", str(item["id"]))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / (token + ".log")
        if spec.get("sha256") and not Path(spec["argv"][0]).is_file():
            repo.start(item, now, token, None)
            self.finish(repo, repo.get(item["id"]), now, -1, "script file missing")
            return
        self.launch(repo, item, now, token, path, dict(spec, gate=gate))

    def monitor(self, repo, item, now, token):
        scan = self.scans.get(item["id"])
        if scan is None or scan[:3] != (item["due"], item["spec"]["pos"], item["spec"].get("anchor")):
            # A scan made before taking the write lock may have already been superseded.
            return
        spec = item["spec"]
        spec["pos"], match, line, spec["anchor"] = scan[3]
        if match:
            repo.start(item, now, token, None)
            self.finish(repo, repo.get(item["id"]), now, 0, f"matched {match!r} in {spec['log']}: {line}")
        else:
            due = Trigger(**spec["trigger"]).next_after(now, item["due"], item["count"])
            repo.advance(item, due)

    def launch(self, repo, item, now, token, path, spec):
        # The inherited lock survives an engine restart and never requires a PID kill.
        with path.with_suffix(".lock").open("xb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            repo.start(item, now, token, str(path))
            repo.db.commit()
            try:
                with tempfile.TemporaryFile(dir=path.parent) as request:
                    request.write(json.dumps(spec).encode())
                    request.seek(0)
                    p = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("job_shim.py")), str(path)],
                                         pass_fds=(lock.fileno(),), stdin=request, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
                    self.children.append(p)
            except OSError as error:
                path.with_suffix(".exit").write_text(json.dumps(dict(rc=-1, result=str(error))))
