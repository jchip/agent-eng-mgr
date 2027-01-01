"""The central side of remote members. It owns the durable state. A transport only passes checked messages.

The identity of a connector comes from the transport, never from a message. Nothing here starts a remote process."""
from dataclasses import dataclass, field
import json
import time
from typing import Callable
import uuid

from domain import remote
from domain.errors import No
from store.db import attempt
from store.state import read, value

KEY = "remote"
FRESH = 15          # seconds without a status until a member counts as offline
GRACE = 120         # then its offline time becomes the lead's business. Its tasks still stay with it
WAIT = 25           # an action that was not sent by then is refused. Below the loop's limit for a send command
KEEP = 20           # finished actions and replies per member. The numbers seq and asked stay, so older ones never run again
QUEUED, SENT = "queued", "sent"
BINDING_CHANGED = "remote binding changed"


def load(db):
    return {"links": {}, "epochs": {}, "retired": {}, "members": {}, "actions": {}, "seq": {},
            "replies": {}, "asked": {}, **(read(db, KEY) or {})}


def owner(bindings, who):
    return next((name for name, b in bindings.items() if who in b["members"]), None)


def binding(bindings, who):
    name = owner(bindings, who)
    return (name, bindings[name]) if name else None


def scope(cfg, name):
    """The team, configured action rights and expected assistants on a connector."""
    bound = cfg.get("remotes", {}).get(name)
    if not bound:
        return None
    agents = {who: cfg["members"][who].get("agent", "claude") for who in bound["members"]}
    return cfg["meta"]["project"], bound, agents


def rebind(db, before, after):
    """Retire changed connectors in the same writer transaction as the lead's config change."""
    old, new = before.get("remotes", {}), after.get("remotes", {})
    changed = {name for name in old.keys() | new.keys() if scope(before, name) != scope(after, name)}
    if not changed:
        return
    saved = load(db)
    members = {who for name in changed for bindings in (old, new) for who in bindings.get(name, {}).get("members", {})}
    for name in changed:
        saved["epochs"][name] = saved["epochs"].get(name, 0) + 1
        if name in saved["links"]:
            saved["links"][name]["conn"] = None
    for who in members:
        saved["members"].pop(who, None)
        for item in saved["actions"].get(who, []):
            if item["state"] in (QUEUED, SENT):
                result = remote.REFUSED if item["state"] == QUEUED else remote.UNCERTAIN
                item.update(state=result, reason=BINDING_CHANGED)
    value(db, KEY, saved)
    replaced = value(db, "replaced") or {}
    value(db, "replaced", {**replaced, **{who: replaced.get(who, 0) + 1 for who in members}})
    states = value(db, "states") or {}
    if members.intersection(states):
        value(db, "states", {who: state for who, state in states.items() if who not in members})


def reading(saved, bindings, who):
    """A reading belongs to the current binding, including during a connection's shutdown."""
    name = owner(bindings, who)
    seen = saved["members"].get(who, {})
    if not name or seen.get("connector", name) != name:
        return {}
    link = saved["links"].get(name, {})
    if link.get("binding", bindings[name]) != bindings[name]:
        return {}
    return seen


def presence(seen, now):
    """Online, offline or lost. A member that never connected is lost."""
    heard = seen.get("at")
    if heard is None:
        return "lost"
    return "online" if now - heard <= FRESH and seen.get("conn") else "offline" if now - heard <= GRACE else "lost"


def status(db, bindings, now):
    """Where each remote member runs and whether it is there. For status and the dashboard."""
    saved, out = load(db), {}
    for name, bound in bindings.items():
        for who in bound["members"]:
            seen = reading(saved, bindings, who)
            out[who] = dict(host=bound["host"], connector=name, presence=presence(seen, now), heard=seen.get("at"),
                            session=seen.get("session"), state=seen.get("state"),
                            open=[a for a in saved["actions"].get(who, []) if seen and a["state"] in (QUEUED, SENT)])
    return out


def state_line(db, who, now):
    """STATE TOKENS QUOTA MODEL, as a member's `state` command prints it. An absent member is never idle."""
    saved = load(db)
    seen = saved["members"].get(who, {})
    there = presence(seen, now)
    if there != "online":
        return f"{'unreadable' if there == 'offline' else 'gone'} ? ?"
    return " ".join(str(v) for v in (seen["state"], seen.get("used", "?"), seen.get("quota", "?"), seen.get("model", "?")))


def submit(db, bindings, who, name, args, now):
    """Queue one action for the session that is there now. Returns its ID, or raises why it can't be sent."""
    remote.action(name, args)
    saved = load(db)
    seen = reading(saved, bindings, who)
    if presence(seen, now) != "online":
        raise No(f"{who} is not connected")
    if name not in seen["actions"] or name not in bindings[owner(bindings, who)]["members"][who]:
        raise No(f"{who} can't take {name}")
    if any(a["state"] in (QUEUED, SENT) for a in saved["actions"].get(who, [])):
        raise No(f"an earlier action for {who} has no result yet")
    item = dict(id=uuid.uuid4().hex, action=name, args=args, session=seen["session"], state=QUEUED, at=now)
    saved["actions"][who] = [*saved["actions"].get(who, []), item][-KEEP:]
    value(db, KEY, saved)
    return item["id"]


def outcome(db, who, no, now, *, give_up=False):
    """(result, reason), or None while it is open. Giving up never turns a sent action into a refused one."""
    saved = load(db)
    item = next(a for a in saved["actions"][who] if a["id"] == no)
    if give_up and item["state"] == QUEUED:
        item.update(state=remote.REFUSED, reason="not sent in time")
        value(db, KEY, saved)
    if item["state"] == SENT and give_up:
        return remote.UNCERTAIN, "no answer yet"
    return None if item["state"] in (QUEUED, SENT) else (item["state"], item.get("reason", ""))


@dataclass
class Link:
    """One connection of one connector. A newer connection of the same connector replaces it."""
    connector: str              # from the transport
    bindings: dict              # {connector: {host, members: {who: [allowed actions]}}}
    data: Callable
    operations: dict            # {request: function(db, who, args, id) -> text}. It must not commit
    send: Callable
    portable: Callable = str    # takes central paths out of a text
    label: str = None           # PROJECT/CONNECTOR. The connector must name exactly this one
    now: Callable = time.time
    conn: str = field(default_factory=lambda: uuid.uuid4().hex)
    ready: bool = False
    send_action: Callable = None    # Transport write that cannot block while the binding is locked

    def __post_init__(self):
        if self.connector not in self.bindings:
            raise No("unknown connector")

    def _load(self, db):
        saved = load(db)
        if self.ready and saved["links"].get(self.connector, {}).get("conn") != self.conn:
            raise No("a newer connection of this connector took over")
        return saved

    def _mine(self, saved, who):
        seen = saved["members"].get(who, {})
        if seen.get("conn") != self.conn:
            raise No(f"{who} is not on this connection")
        return seen

    def _takes_over(self, saved, journal, run, boot, dial):
        """Whether this connection is newer than the last one. An older or copied connector never comes back."""
        old, retired = saved["links"].get(self.connector), saved["retired"].setdefault(self.connector, [])
        if journal in retired:
            raise No("this journal was replaced by another one. Stop this connector")
        if old and old["journal"] != journal:
            retired.append(old["journal"])
        elif old and ((boot, dial) <= (old["boot"], old["dial"]) or (boot == old["boot"]) != (run == old["run"])):
            raise No("a newer connector used this journal. Restart this one if no other runs")
        saved["links"][self.connector] = dict(conn=self.conn, journal=journal, run=run, boot=boot, dial=dial, at=self.now(),
                                               binding=self.bindings[self.connector])

    def receive(self, raw):
        kind, body = remote.message(raw, remote.TO_CENTRAL)
        if (kind == "hello") == self.ready:
            raise No("expected one hello first")
        if kind != "hello" and body["who"] not in self.bindings[self.connector]["members"]:
            raise No(f"{body['who']} is not bound to this connector")
        getattr(self, "_" + kind)(**body)

    def _hello(self, version, journal, run, boot, dial, members, to=None):
        if self.label and to != self.label:
            raise No("this is another team or connector")
        allowed = self.bindings[self.connector]["members"]
        if version != remote.VERSION or not remote.ID.fullmatch(journal) or not remote.ID.fullmatch(run):
            raise No(f"expected protocol version {remote.VERSION}, a journal and a run")
        if wrong := sorted(set(members) - set(allowed)):
            raise No(f"not bound to this connector: {', '.join(wrong)}")
        checked = {who: remote.fields(m, remote.MEMBER, who) for who, m in members.items()}
        ask = []
        with self.data() as db:
            saved = self._load(db)
            self._takes_over(saved, journal, run, boot, dial)
            for who in allowed:
                saved["members"].setdefault(who, {})["conn"] = None
                for item in saved["actions"].get(who, []):
                    if item["state"] == SENT and item["journal"] != journal:
                        item.update(state=remote.UNCERTAIN, reason="another journal answers now, so nobody knows")
                    elif item["state"] == SENT and who in checked:
                        ask.append(dict(type="query", id=item["id"], who=who, seq=item["seq"]))
            for who, m in checked.items():
                saved["seq"][who] = max(saved["seq"].get(who, 0), m["last"])     # central may come from an older copy
                saved["members"][who] = dict(conn=self.conn, connector=self.connector, session=m["session"],
                                             state="unreadable", at=self.now(),
                                             actions=[a for a in allowed[who] if a in m["actions"]])
            value(db, KEY, saved)
        self.ready = True
        self.send(dict(type="welcome", members=sorted(checked)))
        for query in ask:
            self.send(query)

    def _status(self, who, state, session, **metrics):
        with self.data() as db:
            saved = self._load(db)
            self._mine(saved, who).update(state=state, session=session, at=self.now(), **metrics)
            for item in saved["actions"].get(who, []):
                if item["state"] == QUEUED and item["session"] != session:
                    item.update(state=remote.REFUSED, reason="the session changed")
            value(db, KEY, saved)

    def _outcome(self, id, who, result, reason=""):
        with self.data() as db:
            saved = self._load(db)
            self._mine(saved, who)
            link = saved["links"][self.connector]
            for item in saved["actions"].get(who, []):
                if item["id"] == id and item["state"] == SENT and item["journal"] == link["journal"]:      # the first result stays
                    if result == remote.UNKNOWN:        # only the process that would have got it can rule it out
                        result, reason = ((remote.REFUSED, "it never arrived") if item["run"] == link["run"] else
                                          (remote.UNCERTAIN, "an earlier start of the connector may have got it"))
                    item.update(state=result, reason=reason[:300])
            value(db, KEY, saved)

    def _request(self, id, who, n, op, args):
        """Run a request once. Its effect, its number and its answer are one commit, so a repeat finds all of them or none."""
        with self.data() as db:
            saved = self._load(db)
            self._mine(saved, who)
            journal, asked = saved["links"][self.connector]["journal"], saved["asked"].get(who, {})
            reply = next((r for r in saved["replies"].get(who, []) if r["id"] == id), None)
            if not reply and asked.get("journal") == journal and n <= asked["n"]:
                reply = dict(id=id, ok=False, unknown=True, text="too old: nobody knows any more whether this was done")
            elif not reply:
                reply = dict(id=id, **self._run(db, id, who, op, args))
                saved = self._load(db)
                saved["asked"][who] = dict(journal=journal, n=n)
                saved["replies"][who] = [*saved["replies"].get(who, []), reply][-KEEP:]
                value(db, KEY, saved)
        self.send(dict(type="reply", **reply))

    def _run(self, db, id, who, op, args):
        """A refused or failed operation leaves nothing behind but its answer. So the same request can't fail for ever."""
        try:
            with attempt(db):
                result = dict(ok=True, text=self.portable(self.operations[op](db, who, args, id)))
            if len(json.dumps(result)) > remote.LIMIT - 1000:
                result["text"] = "done, but the answer is too long for one message"
        except Exception as error:
            if not db.in_transaction:
                raise       # it ended the transaction, so its effect may be there
            result = dict(ok=False, text=self.portable(str(error) if isinstance(error, No) else f"failed: {type(error).__name__}"))
        return result

    def poll(self):
        """Send what is queued for an idle, present member. SENT is committed first, so it is never sent twice."""
        out, late = [], False
        if not self.ready:
            return
        with self.data() as db:
            saved, now = self._load(db), self.now()
            link = saved["links"][self.connector]
            for who, seen in saved["members"].items():
                for item in saved["actions"].get(who, []) if seen["conn"] == self.conn else []:
                    if item["state"] != QUEUED:
                        continue
                    if now - item["at"] > WAIT:
                        item.update(state=remote.REFUSED, reason="not sent in time")
                        late = True
                    elif seen["state"] == "idle" and presence(seen, now) == "online":
                        saved["seq"][who] = saved["seq"].get(who, 0) + 1
                        item.update(state=SENT, seq=saved["seq"][who], journal=link["journal"], run=link["run"])
                        out.append(dict(type="action", who=who, **{k: item[k] for k in ("id", "seq", "session", "action", "args")}))
            if out or late:
                value(db, KEY, saved)
        for action in out:
            if self.send_action is None:
                self.send(action)
            else:
                with self.data() as db:
                    self._load(db)
                    self.send_action(action)

    def close(self):
        """The connection ended. Its members are offline at once, and what was sent keeps waiting for a result."""
        with self.data() as db:
            saved = load(db)
            for seen in saved["members"].values():
                if seen["conn"] == self.conn:
                    seen["conn"] = None
            value(db, KEY, saved)
