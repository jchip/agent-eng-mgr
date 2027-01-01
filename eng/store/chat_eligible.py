"""Cheap read-only SQLite queries for coalesced inbox wake eligibility."""
import hashlib
import json
import re


def has_tables(db):
    """True when chat tables exist in the team database."""
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_member'"
    ).fetchone() is not None


def _mention_re(who):
    return re.compile(rf"(?<![A-Za-z0-9._-])@{re.escape(who)}(?![A-Za-z0-9._-])")


def _dm_and_invite_items(db, who):
    items = []
    for cid, mid in db.execute(
        "SELECT c.id, max(msg.id) FROM chat_member cm "
        "JOIN chat c ON c.id = cm.chat "
        "JOIN chat_message msg ON msg.chat = c.id "
        "WHERE cm.who = ? AND cm.left IS NULL AND cm.muted = 0 AND c.kind = 'dm' "
        "AND msg.id > cm.seen AND msg.sender <> ? GROUP BY c.id",
        (who, who),
    ):
        items.append(("dm", cid, mid))
    for cid, inviter in db.execute(
        "SELECT c.id, i.inviter FROM chat_invite i JOIN chat c ON c.id = i.chat WHERE i.who = ?",
        (who,),
    ):
        items.append(("invite", cid, inviter))
    return items


def _mention_items(db, who):
    mention = _mention_re(who)
    items, seen_chats = [], set()
    for cid, mid, body in db.execute(
        "SELECT cm.chat, msg.id, msg.body FROM chat_member cm "
        "JOIN chat c ON c.id = cm.chat "
        "JOIN chat_message msg ON msg.chat = c.id "
        "WHERE cm.who = ? AND cm.left IS NULL AND cm.muted = 0 AND c.kind IN ('group', 'room') "
        "AND msg.id > cm.seen AND msg.sender <> ? ORDER BY cm.chat, msg.id DESC",
        (who, who),
    ):
        if cid in seen_chats:
            continue
        if mention.search(body):
            items.append(("mention", cid, mid))
            seen_chats.add(cid)
    return items


def items(db, who):
    """Sorted, JSON-compatible identities for eligible unread chat."""
    if not has_tables(db):
        return []
    return [list(item) for item in sorted(_dm_and_invite_items(db, who) + _mention_items(db, who))]


def digest(items):
    return hashlib.sha256(json.dumps(items).encode("utf-8")).hexdigest()[:16] if items else None


def token(db, who):
    """Return a coalesced digest of eligible unread DMs, invites, and @mentions, or None."""
    return digest(items(db, who))
