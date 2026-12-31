"""Draw team chat: the lists, one thread and what is being written. Everything goes through line()."""
import time

from domain import chat as rules
from .cells import cells, cut, line
from .chat_state import PANES
from .navigation import wrap

WIDE = 90
KINDS = {"dm": "DM", "group": "Group", "room": "Room"}


def counts(data):
    return sum(c["unread"] for c in data["conversations"]), len(data["invites"])


def _invited(number):
    return f"{number} invite{'' if number == 1 else 's'}"


def badge(data, width):
    """The summary for the header of another layout."""
    if not data or width < 40:
        return ""
    unread, invites = counts(data)
    if width < 110:
        return f" 💬 {unread} 📨 {invites} [M] "
    return f" 💬 {unread} unread  📨 {_invited(invites)} [M] "


def _list(title, rows, at, width, height, focused):
    start = max(0, min(at - (height - 1) // 2, len(rows) - (height - 1)))
    out = [line([(f"{title} {len(rows)}", "focus" if focused else "head")], width)]
    for i, row in enumerate(rows[start:start + height - 1], start):
        out.append(line([(cut(row[0], width), "focus" if focused and i == at else row[1])], width))
    return (out + [line([], width)] * height)[:height]


def _chat_row(data, row, opened):
    if row.get("invite"):
        return f"Invite · {row['name']}  from {data['names'].get(row['inviter'], row['inviter'])}", "yellow"
    name = data["names"].get(row["name"], row["name"]) if row["kind"] == "dm" else row["name"]
    unread = f"  ●{row['unread']}" if row["unread"] else ""
    muted = "  (muted)" if row["muted"] else ""
    mark = "▸" if row["id"] == opened else " "
    return f"{mark}{KINDS[row['kind']]} · {name}{unread}{muted}", "bold" if row["unread"] else ""


def _lists(view, pane, width, height):
    rows = view.rows(pane)
    current = view.current(pane)
    if pane == "Chats":
        shown = [_chat_row(view.data, row, view.open) for row in rows]
    else:
        shown = [(f"{'✔' if r['joined'] else ' '}Room · {r['name']}  {r['count']}👤  {r['topic']}", "") for r in rows]
    at = rows.index(current) if current else 0
    return _list(pane, shown, at, width, height, view.pane == pane)


def _label(name, who, role=None):
    details = [item for item in (who if name != who else None, role) if item]
    return f"{name} ({', '.join(details)})" if details else name


def _thread(view, width, height):
    data, focused = view.data, view.pane == "Thread"
    thread = data.get("thread")
    if not thread:
        return _list("Thread", [("Enter opens a chat. n writes to a person.", "dim")], -1, width, height, focused)
    rows, ends = [], []
    for m in thread["messages"]:
        task = f"  task #{m['task']}" if m.get("task") else ""
        when = time.strftime("%m-%d %H:%M", time.localtime(m["at"]))
        sender = _label(data["names"].get(m["sender"], m["sender"]), m["sender"])
        rows.append((f"{sender}  {when}  #{m['id']}{task}", "cyan"))
        peer = "peer | " if width >= 12 else "> "
        rows += [(peer + text, "") for text in wrap(m["body"], max(1, width - cells(peer)))]
        ends.append((len(rows), m["id"]))
    room = height - 1
    view.scroll = min(view.scroll, max(0, len(rows) - room))
    end = len(rows) - view.scroll
    view.seen = max((no for last, no in ends if max(0, end - room) < last <= end), default=None)
    chat = next((c for c in data["conversations"] if c["id"] == thread["id"]), {})
    kind = KINDS.get(chat.get("kind"), "Chat")
    name = data["names"].get(thread["name"], thread["name"]) if kind == "DM" else thread["name"]
    title = f"{kind} · {name}  {thread['id']}" + ("  older page" if view.page else "")
    out = [line([(cut(title, width), "focus" if focused else "head")], width)]
    out += [line([row], width) for row in rows[max(0, end - room):end]]
    return (out + [line([], width)] * height)[:height]


def _body(view, width, height):
    if height < 1:
        return []
    if view.data is None:
        return (_list("Chat", [("Chat is unavailable.", "yellow")], -1, width, height, False))
    if view.picker:
        rows = [(_label(p["name"], p["id"], p["role"]), "") for p in view.picker["people"]]
        return _list(view.picker["title"], rows, view.picker["at"], width, height, True)
    if width < WIDE:
        tabs = [(f" {name} ", "focus" if name == view.pane else "dim") for name in PANES]
        room = height - 1
        if not room:
            return [line(tabs, width)]
        pane = _thread(view, width, room) if view.pane == "Thread" else _lists(view, view.pane, width, room)
        return [line(tabs, width), *pane]
    left = width * 2 // 5
    top = max(1, height * 2 // 3)
    lists = _lists(view, "Chats", left, top)
    if height > top:
        lists += _lists(view, "Rooms", left, height - top)
    right = _thread(view, width - left - 3, height)
    return [[*a, (" │ ", "dim"), *b] for a, b in zip(lists, right)]


def _composer(view, width, height):
    if not view.composer:
        return []
    title = view.data["names"].get(view.composer["title"], view.composer["title"]) if view.data else view.composer["title"]
    text = list(wrap(view.text() + "▏", max(1, width - 2)))[-max(1, min(5, height // 3)):]
    naming = view.composer["field"] == "name"
    keys = "Enter create  Esc keep draft" if naming else "Enter send  Ctrl-N new line  Esc keep draft"
    head = f"✏️ {title}   {keys}  {len(view.text())}/{rules.TITLE if naming else rules.BODY}"
    return [line([(head, "head")], width), *[line([("  " + row, "")], width) for row in text]]


def _hint(view):
    if view.composer:
        return "Enter create  Esc keep" if view.composer["field"] == "name" else "writing"
    if view.picker:
        return "↑↓ choose  Enter take  Esc cancel"
    if view.pane == "Thread":
        return "r reply  k mark read  ↑↓ scroll  PgUp/Dn pages  v invite  x leave  Tab pane"
    if view.pane == "Rooms":
        return "Enter open  j join  x leave  n new DM  i identity  Tab pane  M back"
    return "Enter open  u unread  n new DM  y accept  x decline/leave  i identity  Tab pane  M back"


def picture(view, width, height):
    """Exactly height lines. view.seen becomes the newest message that is on screen."""
    view.seen = None
    data = view.data
    title = " 💬 Team chat"
    if data:
        me = next(p for p in data["people"] if p["id"] == data["who"])
        unread, invites = counts(data)
        title += f"  as {_label(me['name'], me['id'], me['role'])} [i]   {unread} unread  {_invited(invites)}"
    top = [line([(cut(title, width), "head")], width)]
    mark = "D L" + (" layout" if width >= 24 else "")
    room = max(0, width - cells(mark) - 1)
    bottom = [line([(cut(" " + _hint(view), room) + " " + mark, "dim")], width)]
    if data and not view.modal and height >= 5:
        shortcuts = "o room g grp t mute" if width < 25 else "o room  g group  t mute  M back"
        bottom.insert(0, line([(cut(shortcuts, width), "dim")], width))
    if view.notice:
        bottom.insert(0, line([(" " + view.notice, "yellow")], width))
    bottom = _composer(view, width, height) + bottom
    body = _body(view, width, height - len(top) - len(bottom))
    out = top + body
    out += [line([], width)] * (height - len(out) - len(bottom))
    # On a tiny screen the writing and the hint win over the title.
    return (out[:max(0, height - len(bottom))] + bottom)[-height:] if height > 0 else []
