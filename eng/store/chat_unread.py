"""Read the first unread peer messages in a current chat membership."""
from domain.chat import PAGE, number, parse_ref


def first(db, who, ref, limit):
    wanted = parse_ref(ref)
    if wanted is None:
        return []
    limit = number("limit", limit, 1, PAGE)
    rows = db.execute(
        "SELECT msg.id, msg.sender, msg.body, msg.at, msg.task FROM chat_member m "
        "JOIN chat c ON c.id = m.chat JOIN chat_message msg ON msg.chat = c.id "
        "WHERE m.who = ? AND m.left IS NULL AND c.kind = ? AND c.id = ? "
        "AND msg.id > max(m.since, m.seen) AND msg.sender <> m.who ORDER BY msg.id LIMIT ?",
        (who, *wanted, limit),
    )
    return [dict(row) for row in rows]
