"""Lead decisions and repair completion for standalone NO GO reviews."""

from domain.errors import No
from domain.task import report_text
from domain.team import lead_only
from store import reviews
from store.db import get, note, put
from store.machines import MachineRepo


def _close(db, who, no, reason):
    reviews.close(db, no, reason)
    put(db, no, state="DONE")
    note(db, who, no, f"NO GO closed: {reason}")
    return f"Task {no} DONE (NO GO closed: {reason})"


def resolve(team, data, who, no, close, repair):
    with data() as db:
        lead_only(team(), who, "resolve a NO GO review")
        t = get(db, no)
        if t["state"] != "NOGO" or t["repair"]:
            raise No(f"task {no} is not a standalone NO GO awaiting a decision")
        MachineRepo(db).release(no)  # Older reports could retain a lease.
        if close is not None:
            return _close(db, who, no, report_text(close, attachment=False))
        target = get(db, repair)
        if repair == no or target["state"] == "DROPPED":
            raise No("a repair must be another task that has not been dropped")
        reviews.link(db, no, repair)
        reviews.check_links(db)
        label = f"repair in task {repair}"
        note(db, who, no, f"NO GO: {label}")
        note(db, who, repair, f"repairs NO GO from task {no}")
        if target["state"] == "DONE":
            return _close(db, "eng", no, label + " done")
        return f"Task {no} NO GO: {label}"


def completed(db, repair):
    return [_close(db, "eng", no, f"repair in task {repair} done") for no in reviews.waiting_for(db, repair)]


def edited(db, t, opts, links):
    no, state = t["id"], opts.get("state")
    if t["state"] == "NOGO":
        if (state and (state != "READY" or t["repair"])) or opts.get("kind", "look") != "look" or links.get("look_at"):
            raise No(f"use aem resolve {no} for a standalone NO GO")
    if state == "DROPPED":
        for look in reviews.waiting_for(db, no):
            reviews.link(db, look, None)
            note(db, "eng", look, f"repair task {no} dropped. NO GO needs the lead again")
