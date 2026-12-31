"""Keys of the chat layout. It only collects explicit actions, the dashboard runs them."""
import codecs
import uuid

from domain import chat as rules
from domain.errors import No

PANES = ("Chats", "Thread", "Rooms")
PASTE, PASTE_END = b"\x1b[200~", b"\x1b[201~"
CREATE = {b"o": ("room_create", "New room"), b"g": ("group_create", "New private group")}
OLDER, NEWER = (b"\x1b[5~", b"\x15", b"<", b","), (b"\x1b[6~", b"\x04", b">", b".")
HOME, END = (b"\x1b[H", b"\x1bOH", b"\x1b[1~"), (b"\x1b[F", b"\x1bOF", b"\x1b[4~")
UP, DOWN, ENTER = (b"\x1b[A", b"\x1bOA"), (b"\x1b[B", b"\x1bOB"), (b"\r", b"\n")


def step(key, page=10):
    for keys, delta in ((UP, -1), (DOWN, 1), (OLDER, -page), (NEWER, page), (HOME, -10**9), (END, 10**9)):
        if key in keys:
            return delta
    return 0


class ChatState:
    def __init__(self):
        self.who, self.data, self.dirty, self.notice = None, None, False, ""
        self.pasting, self.actions = False, []
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self.drafts = {}                # (identity, conversation or person) -> [text, request id]
        self._reset()

    def _reset(self):
        self.pane, self.selected, self.confirm = "Chats", {}, None
        self.composer = self.picker = None
        self.close()
        self.want_unread = False

    def close(self):
        self.open, self.page, self.back, self.scroll, self.seen = None, None, None, 0, None

    def show(self, ref):
        self.close()
        self.open, self.pane, self.dirty = ref, "Thread", True

    @property
    def modal(self):
        """While true every key belongs to the chat: it is text or a choice."""
        return bool(self.composer or self.picker or self.pasting)

    def take(self):
        actions, self.actions = self.actions, []
        return actions

    def rows(self, pane):
        data = self.data or {}
        if pane == "Rooms":
            return data.get("rooms", [])
        return [{**i, "invite": True} for i in data.get("invites", [])] + data.get("conversations", [])

    def current(self, pane):
        rows = self.rows(pane)
        return next((r for r in rows if r["id"] == self.selected.get(pane)), rows[0] if rows else None)

    def key(self, key):
        """Take one key. False: it is for the dashboard."""
        if key in (PASTE, PASTE_END):
            self.pasting = key == PASTE
        elif self.composer:
            self._write(key)
        elif self.pasting:
            pass                        # pasted text is never a command
        elif self.picker:
            self._pick(key)
        else:
            return self._command(key)
        return True

    # --- writing
    def compose(self, op, kw, target, title, *, field="body"):
        who = self.data["who"]
        self.drafts.setdefault((who, target), ["", uuid.uuid4().hex])
        self.composer = {"who": who, "op": op, "kw": kw, "draft": (who, target), "title": title,
                         "field": field, "sending": False}
        self._utf8.reset()

    def text(self):
        return self.drafts[self.composer["draft"]][0]

    def _submit(self, draft):
        if not draft[0].strip():
            return
        c = self.composer
        try:
            fields = {"name": rules.title(draft[0])} if c["field"] == "name" else {"body": draft[0], "request_id": draft[1]}
        except No as e:
            self.notice = str(e)
            return
        c["sending"] = True
        self.actions.append((c["who"], c["op"], {**c["kw"], **fields}))

    def _write(self, key):
        if self.composer["sending"]:
            return
        draft = self.drafts[self.composer["draft"]]
        if len(key) > 1:
            return                      # arrows and other sequences
        if key == b"\x1b" and not self.pasting:
            self.composer, self.notice = None, "draft kept"
        elif key in ENTER and not self.pasting:
            self._submit(draft)
        elif key in (b"\x7f", b"\x08") and not self.pasting:
            draft[0] = draft[0][:-1]
        else:
            char = self._utf8.decode(key)
            if key in ENTER or key == b"\x0e":
                char = "\n"
            elif key == b"\t":
                char = " "
            naming = self.composer["field"] == "name"
            if naming and char == "\n":
                char = " "
            if char == "\n" or char.isprintable():
                draft[0] = (draft[0] + char)[:rules.TITLE + 1 if naming else rules.BODY]

    # --- choosing a person
    def _choose(self, purpose, title):
        people = [p for p in self.data["people"] if purpose == "identity" or p["id"] != self.data["who"]]
        if people:
            at = next((i for i, p in enumerate(people) if p["id"] == self.data["who"]), 0)
            self.picker = {"purpose": purpose, "title": title, "people": people, "at": at}

    def _pick(self, key):
        picker = self.picker
        if key == b"\x1b":
            self.picker = None
        elif key in ENTER:
            self.picker = None
            person = picker["people"][picker["at"]]
            if picker["purpose"] == "identity" and person["id"] == self.data["who"]:
                pass
            elif picker["purpose"] == "identity":
                self._reset()
                self.who, self.data, self.dirty, self.notice = person["id"], None, True, ""
            elif picker["purpose"] == "dm":
                self.compose("dm", {"target": person["id"]}, person["id"], "DM to " + person["name"])
            else:
                self.actions.append((self.data["who"], "invite", {"ref": self.open, "target": person["id"]}))
        else:
            picker["at"] = min(len(picker["people"]) - 1, max(0, picker["at"] + step(key)))

    # --- commands
    def _command(self, key):
        self.notice = ""
        if key in (b"\t", b"\x1b[Z"):
            self.pane = PANES[(PANES.index(self.pane) + (1 if key == b"\t" else -1)) % len(PANES)]
        elif self.data is None:
            return step(key) != 0 or key in ENTER
        elif key == b"i":
            self._choose("identity", "Who are you?")
        elif key == b"n":
            self._choose("dm", "New direct message to")
        elif key in CREATE:
            op, title = CREATE[key]
            self.compose(op, {}, (op,), title, field="name")
        elif key == b"u":
            self.want_unread, self.dirty = True, True
        elif key in (b"r", b"k", b"v"):
            self._in_thread(key)
        elif key == b"t":
            self._mute()
        elif key in (b"y", b"j", b"x"):
            self._membership(key)
        elif key in ENTER:
            self._open()
        elif step(key):
            self._move(key)
        elif key == b"\x1b":
            self.confirm = None
        else:
            return False
        if key != b"x":
            self.confirm = None
        return True

    def _in_thread(self, key):
        thread = self.data.get("thread")
        if not thread or thread["id"] != self.open:
            self.notice = "open a conversation first"
        elif key == b"r":
            self.compose("send", {"ref": thread["id"]}, thread["id"], thread["name"])
        elif key == b"v":
            if any(c["id"] == self.open and c["kind"] == "group" for c in self.data["conversations"]):
                self._choose("invite", "Invite to " + thread["name"])
            else:
                self.notice = "open a private group to invite someone"
        elif self.seen is None:
            self.notice = "no message is on screen to mark"
        else:
            self.actions.append((self.data["who"], "ack", {"ref": thread["id"], "through": self.seen}))

    def _mute(self):
        row = self.current(self.pane) if self.pane != "Thread" else {"id": self.open}
        chat = next((c for c in self.data["conversations"] if row and c["id"] == row["id"]), None)
        if chat:
            op = "unmute" if chat["muted"] else "mute"
            action = (self.data["who"], op, {"ref": chat["id"]})
            if action not in self.actions:
                self.actions.append(action)
        else:
            self.notice = "choose a joined chat to toggle mute"

    def _membership(self, key):
        pane = "Rooms" if self.pane == "Rooms" else "Chats"
        row = self.current(pane)
        if self.pane == "Thread":
            row = next((r for r in self.rows("Chats") if r["id"] == self.open), None)
        if not row:
            return
        invite, who = row.get("invite"), self.data["who"]
        if key == b"y" and invite:
            self.actions.append((who, "accept", {"ref": row["id"]}))
        elif key == b"j" and pane == "Rooms" and not row["joined"]:
            self.actions.append((who, "join", {"ref": row["id"]}))
        elif key == b"x" and invite:
            self.actions.append((who, "decline", {"ref": row["id"]}))
        elif key == b"x" and (row.get("joined") or row.get("kind") in ("group", "room")):
            if self.confirm == row["id"]:
                self.confirm = None
                self.actions.append((who, "leave", {"ref": row["id"]}))
            else:
                self.confirm, self.notice = row["id"], f"press x again to leave {row['name']}"

    def _open(self):
        row = None if self.pane == "Thread" else self.current(self.pane)
        if not row:
            return
        if row.get("invite"):
            self.notice = "y accepts, x declines"
        elif self.pane == "Rooms" and not row["joined"]:
            self.notice = "j joins the room"
        else:
            self.show(row["id"])

    def _move(self, key):
        if self.pane != "Thread":
            rows, row = self.rows(self.pane), self.current(self.pane)
            if row:
                at = min(len(rows) - 1, max(0, rows.index(row) + step(key)))
                self.selected[self.pane] = rows[at]["id"]
            return
        messages = (self.data.get("thread") or {}).get("messages", [])
        if key in UP + DOWN:
            self.scroll = max(0, self.scroll - step(key))
        elif key in END:
            self.page, self.scroll, self.dirty = None, 0, True
        elif messages and key in OLDER + NEWER:
            self.back, self.dirty = self.page, True
            self.page = ("before", messages[0]["id"]) if key in OLDER else ("after", messages[-1]["id"])
            self.scroll = 0 if key in OLDER else 10**9

    # --- results
    def succeeded(self, op, kw, result):
        self.dirty, self.notice = True, {"ack": "marked read", "invite": "invited", "mute": "muted", "unmute": "unmuted"}.get(op, "")
        writing = op in ("send", "dm", "room_create", "group_create")
        if writing:
            self.drafts.pop(self.composer["draft"], None)
            self.composer = None
            self.notice = {"room_create": "room created", "group_create": "group created"}.get(op, "sent")
        if writing or op in ("accept", "join"):
            self.show(result["id"])
        elif op in ("leave", "decline") and self.open == result["id"]:
            self.close()

    def failed(self, op, why):
        self.dirty, self.notice = True, why
        if self.composer and self.composer["op"] == op:
            self.composer["sending"] = False
