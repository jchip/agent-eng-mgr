"""Navigation. Selection follows item IDs across refreshes. Only the chat layout collects actions."""
import re
from .cells import cells, clean, cut, line
from .chat_state import PASTE, ChatState

POPUP_HELP = "Space/Esc close ↑↓ scroll"
_LAYOUT_PANES = {"A": ("Members", "Tasks"), "B": ("Timers", "Machines", "Typed", "Plugins", "Jobs", "Usage", "Adapters")}
_SHORTCUTS = dict(zip((b"a", b"b", b"c", b"d", b"e", b"f", b"j", b"h", b"p"), _LAYOUT_PANES["A"] + _LAYOUT_PANES["B"]))


KEYS = re.compile(rb"\x1b(?:\[|O)[0-9;]*[A-Za-z~]|.", re.S)
ENTER = (b"\r", b"\n", b"w")


class Rows:
    """Format only the visible slice of a long list."""
    def __init__(self, items, render, *, preview=None):
        self.items, self.render = items, render
        self._preview = preview
        self.positions = {r["id"]: i for i, r in enumerate(items)}

    def __len__(self):
        return len(self.items)

    def __getitem__(self, key):
        if isinstance(key, slice):
            return [self.render(r) for r in self.items[key]]
        return self.render(self.items[key])

    def preview(self, count):
        return [self.render(item) for item in self._preview(count)] if self._preview else self[:count]


class Row(list):
    help = POPUP_HELP
    targets = ()  # a summary's (key, name) of each member or lead it stands for

    def __init__(self, parts, key, title, *details):
        super().__init__(parts)
        self.key, self.title = key, title
        self.details = [str(d) for d in details if d not in (None, "")]


def has_window(key):
    """Members and leads have a terminal window. Any other tuple key is a summary row."""
    return not isinstance(key, tuple) or key[0] == "lead"


def targets(row):
    """The (key, name) of each window that this row can go to."""
    return [(row.key, row.title)] if has_window(row.key) else list(row.targets)


class Choice(Row):
    """A popup that asks which of a summary's windows to go to."""
    help = "Enter/w window ↑↓ choose Esc cancel"

    def __init__(self, row):
        super().__init__(row, row.key, "Go to window")
        self.targets = targets(row)
        self.chosen = self.targets[0][0]

    def index(self):
        return next((i for i, (key, _) in enumerate(self.targets) if key == self.chosen), -1)

    def move(self, delta):
        if delta and self.targets:
            self.chosen = self.targets[min(len(self.targets) - 1, max(0, self.index() + delta))][0]

    def refresh(self, rows):
        """Drop who left and follow new names. If the chosen one left, nothing is chosen."""
        keys, names = {row.key for row in rows}, dict(target for row in rows for target in row.targets)
        self.targets = [(key, names.get(key, name)) for key, name in self.targets if key in keys]


def wrap(text, width):
    for paragraph in text.splitlines() or [""]:
        row, used = [], 0
        for char in clean(paragraph):
            size = cells(char)
            if used + size > width:
                yield "".join(row)
                row, used = [], 0
            row.append(char)
            used += size
        yield "".join(row)


def fragment(row, first, last):
    """Crop the background without leaving half a wide character at a border."""
    pos, out = 0, []
    for text, colour in row:
        kept = []
        for char in text:
            end = pos + cells(char)
            overlap = min(end, last) - max(pos, first)
            if overlap > 0:
                kept.append(char if overlap == end - pos else " ")
            pos = end
        if kept:
            out.append(("".join(kept), colour))
    return out


def _motion_delta(key, page):
    """Translate a terminal motion key into a row or popup scroll offset."""
    if key in (b"\x1b[5~", b"\x15", b"<", b","):
        return -page
    if key in (b"\x1b[6~", b"\x04", b">", b"."):
        return page
    if key in (b"\x1b[H", b"\x1bOH", b"\x1b[1~", b"\x1b[7~"):
        return -10**12
    if key in (b"\x1b[F", b"\x1bOF", b"\x1b[4~", b"\x1b[8~"):
        return 10**12
    return {b"A": -1, b"D": -1, b"B": 1, b"C": 1}.get(key[-1:], 0) if len(key) > 1 else 0


class Navigation:
    labels = {title: f"[{key.decode()}]" for key, title in _SHORTCUTS.items()}

    def __init__(self):
        self.layout = "C"
        self.pane = "Members"
        self._direct = False
        self._all_panes = {}
        self.panes = {}
        self.selected = {}
        self.popup = None
        self.view = None
        self.hint = ""
        self.scroll = 0
        self.page = 1
        self.chat = ChatState()

    def bind(self, parts):
        # A layout key and its next navigation key can arrive in the same read.
        previous_tasks = self._all_panes.get("Tasks")
        self._all_panes = {p[1]: p[4] for p in parts}
        if self.pane == "Tasks":
            self._keep_open_task(previous_tasks, self._all_panes.get("Tasks"))
        if isinstance(self.popup, Choice):
            self.popup.refresh(self._all_panes.get("Members") or ())
        self._focus_layout()

    def _keep_open_task(self, previous, current):
        if not isinstance(previous, Rows) or not isinstance(current, Rows):
            return
        key = self.selected.get("Tasks")
        before, after = previous.positions.get(key), current.positions.get(key)
        if (before is None or after is None or previous.items[before]["state"] == "DONE"
                or current.items[after]["state"] != "DONE"):
            return
        open_items = [task for task in current.items if task["state"] != "DONE"]
        if open_items:
            self.selected["Tasks"] = open_items[min(before, len(open_items) - 1)]["id"]

    def includes(self, title):
        return (self.layout == "C" or title in _LAYOUT_PANES.get(self.layout, ())
                or (self.layout == "A" and title == "NEEDS THE LEAD"))

    def _focus_layout(self):
        self.panes = {title: rows for title, rows in self._all_panes.items() if rows and self.includes(title)}
        if not self._direct and self.pane not in self.panes and self.layout != "D":
            self.pane = next(iter(self.panes), None)

    def index(self):
        rows = self.panes.get(self.pane, [])
        key = self.selected.get(self.pane)
        if isinstance(rows, Rows):
            return rows.positions.get(key, 0)
        return next((i for i, row in enumerate(rows) if row.key == key), 0)

    def _chat_key(self, key):
        """M goes to chat and back. In chat its own keys come first, the old shortcuts still work."""
        if key.lower() == b"m" and not self.popup:
            self.layout = "A" if self.layout == "D" else "D"
            self.chat.want_unread = self.layout == "D"
            self._direct = False
            self._focus_layout()
            return True
        if self.layout != "D" or key.lower() in (b"q", b"l") or (key.lower() in _SHORTCUTS and key.lower() != b"j"):
            return False
        self.chat.key(key)
        return True

    def _window_key(self, jump):
        """Go to the only window, or ask which one. True if the key did something."""
        choice = self.popup if isinstance(self.popup, Choice) else None
        if not jump or self.pane != "Members" or (self.popup and not choice):
            return False
        row = choice or self.panes[self.pane][self.index()]
        found = [t for t in choice.targets if t[0] == choice.chosen] if choice else targets(row)
        if len(found) > 1:
            self.popup = Choice(row)
        elif found:
            self.popup = None
            if not jump(found[0][0]):
                self.hint = "No window in this session"
        return bool(found)

    def _open_key(self, key):
        """Enter on an adapter opens it on the whole screen. True if the key did that."""
        if key not in (b"\r", b"\n") or self.pane != "Adapters" or self.popup or self.pane not in self.panes:
            return False
        self.view = self.panes[self.pane][self.index()].open()
        return True

    def _pane_key(self, key):
        """A shortcut or Tab chooses another pane. True if the key did that."""
        if self.popup:
            return False
        if key.lower() in _SHORTCUTS:
            self.pane = _SHORTCUTS[key.lower()]
            self._direct = True
            if not self.includes(self.pane):
                self.layout = "C"
            self._focus_layout()
            return True
        if not self.panes or key not in (b"\t", b"\x1b[Z"):
            return False
        # Include an empty starting pane only to find its neighbours.
        names = [name for name in self._all_panes if name in self.panes or name == self.pane]
        self.pane = names[(names.index(self.pane) + (1 if key == b"\t" else -1)) % len(names)]
        self._direct = False
        return True

    def keys(self, data, jump=None):
        """Return True only for an explicit quit. Never forward input to a member."""
        for key in KEYS.findall(data):
            self.hint = ""
            if self.view:       # an adapter's screen has its own navigation. The team view behind it stays as it is
                if self.view.keys(key, jump):
                    return True
                if self.view.nav.left:
                    self.view = None
                if key in ENTER:
                    return False
                continue
            if self._open_key(key):
                return False        # drop the rest, so that a repeated Enter can't jump
            if self.chat.modal or key == PASTE:
                self.chat.key(key)
                continue
            if self._chat_key(key):
                continue
            if key.lower() == b"q":
                return True
            if key == b"\x1b" or (key == b" " and self.popup):
                self.popup = None
                continue
            if key.lower() == b"l":
                if not self.popup:
                    self.layout = {"A": "B", "B": "C", "C": "D", "D": "A"}[self.layout]
                    self._direct = False
                    self._focus_layout()
                continue
            if self._pane_key(key):
                continue
            if not self.popup and self.pane not in self.panes:
                continue
            if key in ENTER:
                # Drop the rest of this read, so that a repeated key can't choose.
                if self._window_key(jump):
                    return False
                continue
            delta = _motion_delta(key, self.page)
            if isinstance(self.popup, Choice):
                self.popup.move(delta)
            elif self.popup:
                self.scroll = max(0, self.scroll + delta)
            else:
                rows = self.panes[self.pane]
                row = rows[min(len(rows) - 1, max(0, self.index() + delta))]
                self.selected[self.pane] = row.key
                if key == b" ":
                    self.popup, self.scroll = row, 0
        return False

    def highlight(self, part, count, width):
        sign, title, colour, more, rows = part
        if title != self.pane:
            return part
        if not rows or count < 1:
            return sign, title, "focus", more, rows
        i = self.index()
        if not self.popup:
            self.page = count
        self.selected[title] = rows[i].key
        start = max(0, min(i - count // 2, len(rows) - count))
        visible = rows[start:start + count]
        text = "".join(t for t, _ in line(visible[i - start], width))
        visible[i - start] = [(text, "focus")]
        return sign, title, "focus", f"{i + 1}/{len(rows)}  {more}", visible

    def overlay(self, frame, width):
        if not self.popup or not frame or width < 5:
            return frame
        inner = min(88, width - 4)
        choice = self.popup if isinstance(self.popup, Choice) else None
        lines = ([name for _, name in choice.targets] if choice else
                 [row for text in self.popup.details for row in wrap(text, inner)])
        room = min(max(1, len(frame) - 4), len(lines))
        self.page = room
        chosen = choice.index() if choice else -1
        self.scroll = max(0, min(chosen - room // 2 if choice else self.scroll, len(lines) - room))
        pos = f"  {self.scroll + 1}-{self.scroll + room}/{len(lines)}" if len(lines) > room else ""
        box = [("  " + cut(self.popup.title, inner) + "  ", "head")]
        box.extend(("│ " + cut(t, inner) + " │", "focus" if i == chosen else "popup")
                   for i, t in enumerate(lines[self.scroll:self.scroll + room], self.scroll))
        box.append(("  " + cut(self.popup.help + pos, inner) + "  ", "focus"))
        x = (width - inner - 4) // 2
        y = max(0, (len(frame) - len(box)) // 2)
        for j, item in enumerate(box[:len(frame)], y):
            old = frame[j]
            frame[j] = [*fragment(old, 0, x), item, *fragment(old, x + inner + 4, width)]
        return frame
