"""Chat tables and queries. They are made on the first use, so the database keeps its version."""

# A membership is one interval: it sees the messages after `since`. `seen` is the last message that was acknowledged.
SCHEMA = ("""CREATE TABLE IF NOT EXISTS chat (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('dm','group','room')), title TEXT NOT NULL DEFAULT '',
  topic TEXT NOT NULL DEFAULT '', low TEXT, high TEXT, UNIQUE (low, high),
  CHECK ((kind = 'dm') = (low IS NOT NULL AND high IS NOT NULL AND low < high)))""",
          "CREATE UNIQUE INDEX IF NOT EXISTS chat_room ON chat (title) WHERE kind = 'room'",
          """CREATE TABLE IF NOT EXISTS chat_member (
  id INTEGER PRIMARY KEY, chat INTEGER NOT NULL REFERENCES chat, who TEXT NOT NULL, joined REAL NOT NULL, left REAL,
  since INTEGER NOT NULL, seen INTEGER NOT NULL CHECK (seen >= since), muted INTEGER NOT NULL DEFAULT 0)""",
          "CREATE UNIQUE INDEX IF NOT EXISTS chat_active ON chat_member (who, chat) WHERE left IS NULL",
          """CREATE TABLE IF NOT EXISTS chat_invite (
  chat INTEGER NOT NULL REFERENCES chat, who TEXT NOT NULL, inviter TEXT NOT NULL, PRIMARY KEY (chat, who))""",
          """CREATE TABLE IF NOT EXISTS chat_message (
  id INTEGER PRIMARY KEY, chat INTEGER NOT NULL REFERENCES chat, sender TEXT NOT NULL, body TEXT NOT NULL,
  at REAL NOT NULL, task INTEGER REFERENCES task, request TEXT, UNIQUE (sender, request))""",
          "CREATE INDEX IF NOT EXISTS chat_history ON chat_message (chat, id)")


def ensure(db):
    for one in SCHEMA:
        db.execute(one)


def add(db, kind, title="", topic="", pair=(None, None)):
    return db.execute("INSERT INTO chat (kind, title, topic, low, high) VALUES (?,?,?,?,?)", (kind, title, topic, *pair)).lastrowid


def chat(db, no):
    return db.execute("SELECT * FROM chat WHERE id = ?", (no,)).fetchone()


def dm(db, pair):
    return db.execute("SELECT * FROM chat WHERE low = ? AND high = ?", pair).fetchone()


def room(db, title):
    return db.execute("SELECT * FROM chat WHERE kind = 'room' AND title = ?", (title,)).fetchone()


def visible(db, who):
    """The conversations of this person, their invitations and all rooms."""
    return db.execute("SELECT * FROM chat WHERE kind = 'room' OR id IN (SELECT chat FROM chat_member WHERE who = ? "
                      "AND left IS NULL) OR id IN (SELECT chat FROM chat_invite WHERE who = ?) ORDER BY id", (who, who)).fetchall()


def rooms(db, who):
    return db.execute("SELECT c.id, c.title, c.topic, count(m.id) AS count, ifnull(max(m.who = ?), 0) AS joined FROM chat c "
                      "LEFT JOIN chat_member m ON m.chat = c.id AND m.left IS NULL WHERE c.kind = 'room' "
                      "GROUP BY c.id ORDER BY c.title", (who,)).fetchall()


def membership(db, no, who):
    return db.execute("SELECT * FROM chat_member WHERE chat = ? AND who = ? AND left IS NULL", (no, who)).fetchone()


def memberships(db, who):
    return db.execute("SELECT * FROM chat_member WHERE who = ? AND left IS NULL", (who,)).fetchall()


def members(db, no):
    return [row[0] for row in db.execute("SELECT who FROM chat_member WHERE chat = ? AND left IS NULL ORDER BY id", (no,))]


def join(db, no, who, at):
    """A new interval starts after the newest message."""
    db.execute("INSERT INTO chat_member (chat, who, joined, since, seen) SELECT ?, ?, ?, last, last FROM "
               "(SELECT ifnull(max(id), 0) AS last FROM chat_message WHERE chat = ?)", (no, who, at, no))
    db.execute("DELETE FROM chat_invite WHERE chat = ? AND who = ?", (no, who))


def leave(db, no, who, at):
    """An empty group is over, and so are its invitations."""
    db.execute("UPDATE chat_member SET left = ? WHERE chat = ? AND who = ? AND left IS NULL", (at, no, who))
    if not members(db, no):
        db.execute("DELETE FROM chat_invite WHERE chat = ?", (no,))


def mute(db, no, who, muted):
    db.execute("UPDATE chat_member SET muted = ? WHERE chat = ? AND who = ? AND left IS NULL", (int(muted), no, who))


def invite(db, no, who, inviter):
    db.execute("INSERT OR IGNORE INTO chat_invite VALUES (?,?,?)", (no, who, inviter))


def invited(db, no, who):
    return db.execute("SELECT 1 FROM chat_invite WHERE chat = ? AND who = ?", (no, who)).fetchone()


def uninvite(db, no, who):
    db.execute("DELETE FROM chat_invite WHERE chat = ? AND who = ?", (no, who))


def invites(db, who):
    return db.execute("SELECT c.id, c.title, i.inviter FROM chat_invite i JOIN chat c ON c.id = i.chat WHERE i.who = ? "
                      "ORDER BY i.rowid", (who,)).fetchall()


def forget_invites(db, who):
    db.execute("DELETE FROM chat_invite WHERE who = ?", (who,))


def post(db, no, sender, body, at, task, request):
    return db.execute("INSERT INTO chat_message (chat, sender, body, at, task, request) VALUES (?,?,?,?,?,?)",
                      (no, sender, body, at, task, request)).lastrowid


def posted(db, sender, request):
    return db.execute("SELECT m.*, c.kind, c.low, c.high FROM chat_message m JOIN chat c ON c.id = m.chat "
                      "WHERE m.sender = ? AND m.request = ?", (sender, request)).fetchone()


def newest(db, member, before, limit):
    """The last messages of this interval, oldest first."""
    return db.execute("SELECT * FROM chat_message WHERE chat = ? AND id > ? AND id < ? ORDER BY id DESC LIMIT ?",
                      (member["chat"], member["since"], before, limit)).fetchall()[::-1]


def following(db, member, after, before, limit):
    return db.execute("SELECT * FROM chat_message WHERE chat = ? AND id > ? AND id < ? ORDER BY id LIMIT ?",
                      (member["chat"], max(after, member["since"]), before, limit)).fetchall()


def unread(db, member):
    return db.execute("SELECT count(*) FROM chat_message WHERE chat = ? AND id > ? AND sender <> ?",
                      (member["chat"], member["seen"], member["who"])).fetchone()[0]


def ack(db, member, through):
    """Forward only, and never past the messages that are there."""
    db.execute("UPDATE chat_member SET seen = max(seen, (SELECT ifnull(max(id), 0) FROM chat_message WHERE chat = ? AND id <= ?)) "
               "WHERE id = ?", (member["chat"], through, member["id"]))
