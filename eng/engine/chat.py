"""Team chat in the caller's transaction. Membership decides what a person sees and where they can post."""
from inspect import signature
import time

from domain import chat as rules
from domain.errors import No
from store import chat as store
from store.db import get

_END = 2 ** 63 - 1


def _ref(chat):
    return rules.ref_of(chat["kind"], chat["id"])


def _name(chat, who):
    return chat["title"] if chat["kind"] != "dm" else chat["high"] if chat["low"] == who else chat["low"]


def _message(row):
    return {"id": row["id"], "sender": row["sender"], "body": row["body"], "at": row["at"], "task": row["task"]}


def _find(db, who, ref):
    """A conversation that this person may know of. A private one looks like one that does not exist."""
    seen = store.visible(db, who)
    wanted = rules.parse_ref(ref)
    found = [chat for chat in seen if ((chat["kind"], chat["id"]) == wanted if wanted else _name(chat, who) == ref)]
    if len(found) != 1:
        raise No(f"{ref} is the name of {', '.join(map(_ref, found))}: use an ID" if found else f"there is no conversation {ref}")
    return found[0]


def _joined(db, who, ref):
    chat = _find(db, who, ref)
    member = store.membership(db, chat["id"], who)
    if not member:
        raise No(f"{_ref(chat)}: {'join' if chat['kind'] == 'room' else 'accept'} it first")
    return chat, member


def inbox(db, cfg, who):
    rows = []
    for member in store.memberships(db, who):
        chat = store.chat(db, member["chat"])
        last = next(map(_message, store.newest(db, member, _END, 1)), None)
        rows.append(((last["at"] if last else member["joined"], last["id"] if last else 0, chat["id"]),
                     {"id": _ref(chat), "kind": chat["kind"], "name": _name(chat, who), "unread": store.unread(db, member),
                      "muted": bool(member["muted"]), "last": last}))
    invites = [{"id": rules.ref_of("group", row["id"]), "name": row["title"], "inviter": row["inviter"]} for row in store.invites(db, who)]
    return {"conversations": [row for _, row in sorted(rows, key=lambda row: row[0], reverse=True)], "invites": invites}


def rooms(db, cfg, who):
    return {"rooms": [{"id": rules.ref_of("room", row["id"]), "name": row["title"], "topic": row["topic"], "count": row["count"],
                       "joined": bool(row["joined"])} for row in store.rooms(db, who)]}


def read(db, cfg, who, ref, after=None, before=None, limit=30):
    chat, member = _joined(db, who, ref)
    limit = rules.number("limit", limit, 1, rules.PAGE)
    before = _END if before is None else rules.number("before", before)
    rows = store.newest(db, member, before, limit) if after is None else store.following(
        db, member, rules.number("after", after), before, limit)
    return {"id": _ref(chat), "name": _name(chat, who), "messages": [_message(row) for row in rows]}


def members(db, cfg, who, ref):
    return {"members": store.members(db, _joined(db, who, ref)[0]["id"])}


def _retry(db, who, request_id, same, body, task):
    """The first message of a repeated request. Another message under the same request ID is refused, as is an unknown task."""
    if task is not None:
        get(db, rules.number("task", task, 1))
    old = store.posted(db, who, rules.request(request_id)) if request_id is not None else None
    if old and (old["body"], old["task"]) == (body, task) and same({**dict(old), "id": old["chat"]}):
        return {"id": rules.ref_of(old["kind"], old["chat"]), "message_id": old["id"]}
    if old:
        raise No(f"request_id {request_id} was used for another message")
    return None


def _post(db, who, chat, body, task, request_id):
    return {"id": _ref(chat), "message_id": store.post(db, chat["id"], who, body, time.time(), task, request_id)}


def _open_dm(db, who, other):
    """The one conversation of this pair. Somebody who is back on the team starts after its old messages."""
    pair = tuple(sorted((who, other)))
    chat = store.dm(db, pair) or store.chat(db, store.add(db, "dm", pair=pair))
    for one in pair:
        if not store.membership(db, chat["id"], one):
            store.join(db, chat["id"], one, time.time())
    return chat


def dm(db, cfg, who, target, body, task=None, request_id=None):
    other, body = rules.person(cfg, target), rules.body(body)
    if other == who:
        raise No("a direct message needs another person")
    return (_retry(db, who, request_id, lambda old: old["kind"] == "dm" and _name(old, who) == other, body, task)
            or _post(db, who, _open_dm(db, who, other), body, task, request_id))


def send(db, cfg, who, ref, body, task=None, request_id=None):
    body = rules.body(body)
    done = _retry(db, who, request_id, lambda old: ref == _ref(old) or _find(db, who, ref)["id"] == old["id"], body, task)
    if done:
        return done
    chat, _ = _joined(db, who, ref)
    if chat["kind"] == "dm":
        chat = _open_dm(db, who, rules.person(cfg, _name(chat, who)))
    return _post(db, who, chat, body, task, request_id)


def room_create(db, cfg, who, name, topic=""):
    name, topic = rules.title(name), rules.topic(topic)
    if old := store.room(db, name):
        raise No(f"there is a room {name} already: {_ref(old)}")
    no = store.add(db, "room", name, topic)
    store.join(db, no, who, time.time())
    return {"id": rules.ref_of("room", no)}


def group_create(db, cfg, who, name, invite=()):
    name = rules.title(name)
    if not isinstance(invite, (list, tuple)):
        raise No("invite: expected a list of team IDs")
    people = [rules.person(cfg, target) for target in invite]
    no = store.add(db, "group", name)
    store.join(db, no, who, time.time())
    for other in people:
        if other != who:
            store.invite(db, no, other, who)
    return {"id": rules.ref_of("group", no)}


def invite(db, cfg, who, ref, target):
    chat, _ = _joined(db, who, ref)
    if chat["kind"] != "group":
        raise No(f"{_ref(chat)} is no group: {'anybody can join it' if chat['kind'] == 'room' else 'it has two people'}")
    other = rules.person(cfg, target)
    if store.membership(db, chat["id"], other):
        raise No(f"{other} is in {_ref(chat)} already")
    store.invite(db, chat["id"], other, who)
    return {"id": _ref(chat)}


def _invited(db, who, ref):
    chat = _find(db, who, ref)
    if not store.invited(db, chat["id"], who):
        raise No(f"you have no invitation to {_ref(chat)}")
    return chat


def accept(db, cfg, who, ref):
    chat = _invited(db, who, ref)
    store.join(db, chat["id"], who, time.time())
    return {"id": _ref(chat)}


def decline(db, cfg, who, ref):
    chat = _invited(db, who, ref)
    store.uninvite(db, chat["id"], who)
    return {"id": _ref(chat)}


def join(db, cfg, who, ref):
    """Joining again changes nothing."""
    chat = _find(db, who, ref)
    if chat["kind"] != "room":
        raise No(f"{_ref(chat)} is no room")
    if not store.membership(db, chat["id"], who):
        store.join(db, chat["id"], who, time.time())
    return {"id": _ref(chat)}


def leave(db, cfg, who, ref):
    chat, _ = _joined(db, who, ref)
    if chat["kind"] == "dm":
        raise No("a direct message can be muted, not left")
    store.leave(db, chat["id"], who, time.time())
    return {"id": _ref(chat)}


def _mute(muted, db, who, ref):
    chat, _ = _joined(db, who, ref)
    store.mute(db, chat["id"], who, muted)
    return {"id": _ref(chat)}


def mute(db, cfg, who, ref):
    return _mute(True, db, who, ref)


def unmute(db, cfg, who, ref):
    return _mute(False, db, who, ref)


def ack(db, cfg, who, ref, through):
    chat, member = _joined(db, who, ref)
    store.ack(db, member, rules.number("through", through))
    return {"id": _ref(chat)}


OPERATIONS = {f.__name__: f for f in (inbox, rooms, read, members, dm, send, room_create, group_create, invite, accept, decline,
                                      join, leave, mute, unmute, ack)}


def run(db, cfg, who, op, **kw):
    """One chat operation of this person as plain data. The caller commits."""
    if who not in rules.people(cfg):
        raise No(f"{who} is not on the team")
    if op not in OPERATIONS:
        raise No(f"there is no chat operation {op}")
    try:
        signature(OPERATIONS[op]).bind(db, cfg, who, **kw)
    except TypeError as error:
        raise No(f"chat {op}: {error}") from None
    store.ensure(db)
    return OPERATIONS[op](db, cfg, who, **kw)


def remove(db, who):
    """End all memberships and invitations of somebody who leaves the team. The messages stay."""
    store.ensure(db)
    for member in store.memberships(db, who):
        store.leave(db, member["chat"], who, time.time())
    store.forget_invites(db, who)


def remove_dropped(db, old, cfg):
    """End chat memberships and invitations for any dropped member or lead IDs."""
    for who in sorted(rules.people(old) - rules.people(cfg)):
        remove(db, who)
