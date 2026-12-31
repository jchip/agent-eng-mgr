"""One reusable independent look per opt-in task, with a finite rework budget."""
import re

from domain.errors import No
from store import chains, reports, reviews, tasks
from store.db import get, note, put
from store.state import value
from . import ready_assignment


DEFAULT = "Review task {task} independently. Job: {job}. Report: {report}. Branch: {branch}. Verify the acceptance checks."


def options(no, opts):
    if "with_look" not in opts and "then" not in opts:
        if "look_rounds" in opts or "branch" in opts:
            raise No("--look-rounds and --branch require --with-look or --then")
        return
    if no is not None or opts["kind"] == "look" or opts.get("needs_look") is False:
        raise No("--with-look and --then are for adding work that needs a look")
    template = opts.pop("with_look", "") or DEFAULT
    rounds = opts.pop("look_rounds", 3)
    if type(rounds) is not int or not 1 <= rounds < 10**7:
        raise No("--look-rounds must be a positive whole number below 10000000")
    opts["needs_look"] = True
    return dict(template=template, rounds=rounds, branch=opts.pop("branch", ""), follow=opts.pop("then", None))


def follow(db, no, target):
    """Make an unstarted task wait for the GO on this work."""
    if type(target) is not int or target <= 0 or target == no:
        raise No("--then needs another existing task")
    t = get(db, target)
    if t["state"] != "READY" or t["member"] or chains.started(db, target):
        raise No(f"--then needs an unstarted READY task, check task {target}")
    ready_assignment.invalidate(db, target)
    note(db, "eng", target, f"waits for GO on task {no}")
    chains.follow(db, no, target)
    chains.check(db)
    reviews.check_links(db)


def configure(db, no, edit):
    if edit.chain:
        target = edit.chain.pop("follow")
        chains.create(db, no, **edit.chain)
        if target is not None:
            follow(db, no, target)
    elif edit.opts.get("state") == "READY" and (c := chains.source(db, no)):
        review = get(db, c["review"])["state"] if c["review"] else None
        if review in ("RUNNING", "WAITS"):
            raise No("cannot reopen work during an active review")
        if c["stopped"] or review == "DONE":        # the lead starts a new cycle after the limit or after GO
            chains.resume(db, no)
        if c["stopped"]:
            put(db, no, note="Lead reopened work after the review limit. " + get(db, no)["note"])
    chains.check(db)


def prepare(db, work, look, line, file):
    """Refresh both the file and the instructions after each repair. Substitute once, as plain text."""
    c = chains.source(db, work["id"])
    if not c:
        return
    data = dict(task=str(work["id"]), job=work["job"], report=file, branch=c["branch"], line=line)
    text = re.sub(r"\{(task|job|report|branch|line)\}", lambda m: data[m[1]], c["template"])
    chains.advance(db, work["id"], look)
    put(db, look, job=file, done_when=text)
    note(db, "eng", look, f"review round {c['round'] + 1} of {c['rounds']} for task {work['id']}")


def rejected(db, no, line, file):
    """At the limit, wait for an explicit lead decision instead of returning work."""
    c = chains.reviewing(db, no)
    if not c:
        return
    if c["round"] < c["rounds"]:
        return
    work = c["task"]
    reason = f"Review {no} reached the limit of {c['rounds']} rounds. To retry: aem edit {work} --state READY"
    chains.stop(db, work, reports.latest(db, no)["id"])
    put(db, work, state="WAITS", member=None, note=f"{reason}. {line} ({file})")
    note(db, "eng", work, reason)
    return reason


def escalated(db, rid, related):
    return (rid in (value(db, "escalated_reports") or [])
            or not set(value(db, "escalate_tasks") or []).isdisjoint(related))


def waits_for_go(db, chain):
    return chain["follow"] and get(db, chain["follow"])["state"] != "DROPPED"


def delivery(db, task, rid, state, settled):
    """Record the event now. A delayed inbox scan must not infer an earlier verdict from today's task state."""
    no = task.id
    if task.state.is_open() and get(db, no)["hold"]:
        return      # a report on a stopped task moves no chain
    review = chains.reviewing(db, no)
    work = chains.source(db, no)
    # A follow-up may already have ordinary reviews. Its last GO is the endpoint.
    parents = [n for n in tasks.linked(db, no, "look_at") if chains.follows(db, n)] if task.look and not review else []
    if not (review or work or parents or chains.follows(db, no)):
        return
    if state in ("QUESTION", "RED_KEEP") or (state == "RED" and not review and not parents) or (state == "NOGO" and task.standalone):
        return
    stopped = review and review["stopped"] == rid
    if state in ("RED", "NOGO") and (not settled or not stopped and escalated(db, rid, [no, *tasks.linked(db, no, "look_at")])):
        return      # a verdict that changes nothing in the chain, or one that somebody wants to hear about
    reason = ""
    if settled and stopped:
        reason = get(db, review["task"])["note"]
    elif settled and state in ("DONE", "GO") and not work and not (review and waits_for_go(db, review)):
        if not any(tasks.open_look_ids(db, n) for n in [no, *parents]):
            reason = f"Chain complete at task {no}"
    chains.event(db, rid, reason)
