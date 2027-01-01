"""One view model and screen for adapters, shared by the team dashboard and remote-dash."""
import time

from domain import remote
from domain.assistants import member as assistant
from .cells import ago, cells, clean, cut, line
from .dashboard_layout import TALL, WIDE, column
from .dashboard_parts import adapter_members_part
from .navigation import _SHORTCUTS, ENTER, KEYS, Navigation, Row, _motion_delta
from .timers import adapter_timers_part

PANE = "Adapters"
FRESH = 15          # seconds without a status until a connector's members are no longer current
STALE = 180         # seconds without a round until the loop's readings are old, as long as the loop itself allows


class PaneNavigation(Navigation):
    """The same navigation for a screen with only its own panes: no team panes, layouts or chat."""
    labels = {title: Navigation.labels[title] for title in ("Members", "Timers")}

    def __init__(self, back=False):
        super().__init__()
        self.back, self.left = back, False      # whether Esc leads to another screen, and whether it was pressed

    def includes(self, title):
        return True

    def _focus_layout(self):
        """Timers that ended keep the focus until a key moves it. Else an Enter meant for one would go to a member."""
        ended = self.pane == "Timers"
        super()._focus_layout()
        if ended:
            self.pane = "Timers"

    def bind(self, parts):
        super().bind(parts)
        if self.popup:          # open details follow the newest reading, and end with their row
            self.popup = next((row for row in self.panes.get(self.pane, ()) if row.key == self.popup.key), None)

    def keys(self, data, jump=None):
        """True only for an explicit quit. jump(key) goes to a member's window, or returns why not."""
        for key in KEYS.findall(data):
            self.hint = ""
            if key.lower() == b"q":
                return True
            if key in ENTER:
                if not self.popup and self.pane != "Timers":
                    self.hint = jump(self.selected.get(self.pane) if self.pane in self.panes else None) or ""
                return False    # drop the rest, so that a repeated key can't jump again
            if (title := _SHORTCUTS.get(key.lower())) in self.labels:
                if title in self.panes and not self.popup:
                    self.pane = title
                continue
            if key == b"\x1b" and not self.popup:
                self.left = self.back
                if self.left:
                    return False
            elif key in (b"\x1b", b" ", b"\t", b"\x1b[Z") or _motion_delta(key, 1):
                super().keys(key)
            else:
                self.hint = "Unsupported here" + (". Esc goes back" if self.back else "")
        return False


class Board:
    """The dashboard's own Members pane and navigation for one adapter. nav=None gives a picture without a selection."""
    def __init__(self, nav=None):
        self.nav = nav

    @property
    def selected(self):
        return self.nav.selected.get("Members") if "Members" in self.nav.panes else None

    def lines(self, title, status, colour, note, members, timers, width, height, now, *, permitted=None, window=lambda who: False):
        """Exactly height lines, or fewer without navigation. permitted: {member: its allowed actions}, if they are known.
        timers is the standard pane. It is shown only while it has rows."""
        if width < 1 or height < 1:
            return []
        nav, frame = self.nav, width >= WIDE and height >= TALL and self.nav is not None
        part = adapter_members_part(dict(sorted(members.items())), width, frame=frame)
        for row in part[4]:
            seen = members[row.key]
            terminal, name = seen.get("terminal"), seen.get("session_name") or seen.get("last_session_name")
            row.details += [f"Member ID   {row.key}"] if name and name == seen.get("name") != row.key else []
            row.details += [f"Terminal   {terminal}"] if terminal else []
            row.details += [f"Permitted   {', '.join(permitted[row.key]) or 'none'}"] if permitted is not None else []
        parts = [part, timers] if timers[4] else [part]
        if not nav:
            top = self._top(title, status, colour, note, width, height - 1, now)
            return top + self._plain(parts, members, width, height - len(top))
        nav.bind([part, timers])
        who = part[4][self._index(part[4])].key if part[4] else None
        nav.selected["Members"] = who
        allowed = f"permitted: {', '.join(permitted[who]) or 'none'}" if who is not None and permitted is not None else ""
        parts[0] = (*part[:3], allowed if part[4] else "none", part[4])
        bottom = [line([(" " + self._foot(nav.pane == "Members" and window(who)), "dim")], width)] if height > 2 else []
        top = self._top(title, status, colour, note, width, height - len(bottom) - 2, now)
        room = height - len(top) - len(bottom)
        if room < len(parts) * (3 if frame else 2):     # a title and a row for each, or only the chosen one
            parts = [shown for shown in parts if shown[1] == (nav.pane if nav.pane in nav.panes else "Members")]
        return nav.overlay(top + column(parts, width, room, frame, nav=nav) + bottom, width)

    def _index(self, rows):
        return next((i for i, row in enumerate(rows) if row.key == self.nav.selected.get("Members")), 0)

    def _top(self, title, status, colour, note, width, room, now):
        """As many lines as there is room for. A single one still tells the connection."""
        name, clock = " · ".join(filter(None, title)), time.strftime(" %H:%M:%S ", time.localtime(now))
        if room < 2:
            return [line([(f" {status} · {name}", colour)], width)][:max(0, room)]
        left = max(0, width - len(clock))
        rows = [line([(cut(f" 🔌 {name}", left) + clock, "head")], width), line([(" " + status, colour)], width)]
        return (rows + ([line([(" " + note, "dim")], width)] if note else []))[:room]

    def _plain(self, parts, members, width, room):
        """Nobody can open the details here, so what is safe of them stands in the row. Only whole pieces: a cut number is wrong."""
        for row in parts[0][4]:
            seen, sign = members[row.key], " "
            for piece in (f"{seen['used']:,} tokens" if seen.get("used") else None, seen.get("terminal"), seen.get("pane"),
                          f"PID {seen['pid']}" if seen.get("pid") else None):
                if piece and sum(cells(clean(text)) for text, _ in row) + cells(sign + piece) <= width:
                    row.append((sign + piece, "dim"))
                    sign = " · "
        wanted = sum(len(part[4]) + 1 for part in parts)
        return column(parts if room >= 2 * len(parts) else parts[:1], width, min(room, wanted), False)

    def _foot(self, window):
        nav = self.nav
        if nav.hint or nav.popup:
            return nav.hint or nav.popup.help
        keys = ("Esc back" if nav.back else "", "q close", "Enter/w window" if window else "", "Tab pane" if set(nav.panes) - {nav.pane} else "",
                "Arrows move  Space details  PgUp/Dn  Home/End" if nav.pane in nav.panes else
                "Timer gone · a Members" if nav.pane == "Timers" and "Members" in nav.panes else "No rows")
        return "  ".join(filter(None, keys))


def facts(cfg, saved=None):
    """What the views need from the settings: each member's assistant and the actions its adapter may take."""
    bound = {who: list(actions) for b in cfg.get("remotes", {}).values() for who, actions in b["members"].items()}
    members = {}
    for who, m in cfg["members"].items():
        if who in bound and saved:
            advertised = saved["members"].get(who, {}).get("actions", [])
            bound[who] = [action for action in bound[who] if action in advertised]
        profile = assistant(m)
        sends = m.get("answer_send") or m.get("send") or not (profile.external or m.get("state"))
        members[who] = dict(assistant=None if m.get("state") else profile.name,
                            window=who not in bound and bool(m.get("pane")),
                            actions=bound.get(who, ["inbox"] if sends and m.get("pane") else []))
    meta = cfg.get("meta", {})
    leads = {who: dict(assistant=meta.get("lead_agents", {}).get(who, "claude")) for who in meta.get("lead", [])}
    return dict(members=members, leads=leads, epochs=(saved or {}).get("epochs", {}))


def _row(s, who, state, current, delivery=None):
    """Only these fields are shown. Old readings give no model or context."""
    current = current and state not in ("unreadable", "gone")
    seen = (s.get("states", {}).get(who) or {}) if current else {}
    number = lambda key: seen[key] if type(seen.get(key)) is int and seen[key] >= 0 else None
    text = lambda key: seen[key] if isinstance(seen.get(key), str) else None
    return dict(name=s.get("called", {}).get(who, who), assistant=s["adapters"]["members"].get(who, {}).get("assistant"), state=state, model=text("model"),
                effort=text("effort"), used=number("used") or None, percent=number("context_left"),
                delivery=delivery, pending=False)


def _actions(s, who, current):
    if not current or s["loop"]["mode"] != "live" or s.get("out", {}).get(who):
        return []
    return s["adapters"]["members"].get(who, {}).get("actions", [])


def _loop(s, now):
    loop, beat = s["loop"], s["loop"].get("beat")
    if loop.get("process", {}).get("state") in ("stopped", "stopping"):
        return "stopped"
    if loop["mode"] == "off":
        return "off"
    if not beat:
        return "waiting for a round"
    return "stale" if s.get("dead") or now - beat > STALE else "connected"


def _embedded(s, now):
    state, rows, permitted = _loop(s, now), {}, {}
    local = s.get("embedded")
    contact = local.get("contact") if local else s["loop"].get("beat")
    if local and state not in ("stopped", "off"):
        state = local["state"]
        if state == "connected" and (not contact or not 0 <= now - contact <= 30):
            state = "disconnected"
    current = state == "connected"
    for who in s["members"]:
        if who in s.get("remote", {}):
            continue
        actions = _actions(s, who, current)
        if local:
            source = local["members"].get(who) if current else None
            rows[who] = dict(source, name=s["called"][who]) if source else _row(s, who, "unreadable", False)
            actions = source.get("actions", []) if source and actions else []
        else:
            seen = (s.get("states", {}).get(who) or {}).get("state")
            rows[who] = _row(s, who, seen if current and seen in remote.STATES else "unreadable", current)
        window = ["window"] if s["adapters"]["members"].get(who, {}).get("window") else []
        permitted[who] = [*window, *actions]
    return dict(name="embedded", host="this host", state=state, contact=contact, since="last round",
                rows=rows, permitted=permitted, local=True)


def _connector(s, name, links, now):
    heard = max((link["heard"] for link in links.values() if link.get("heard")), default=None)
    rows, permitted, connected, looping = {}, {}, False, _loop(s, now) == "connected"
    for who, link in links.items():
        online = link["presence"] == "online" and now - (link.get("heard") or 0) <= FRESH
        seen = link.get("state") if link.get("state") in remote.STATES else "unreadable"
        state = seen if online else "gone" if link["presence"] == "lost" else "unreadable"
        reading = s.get("states", {}).get(who) or {}
        epoch = s["adapters"]["epochs"].get(name, 0)
        current = (looping and online and reading.get("session") == link.get("session")
                   and reading.get("connector", name) == name and reading.get("epoch", 0) == epoch)
        rows[who] = _row(s, who, state, current, "pending" if link.get("open") else None)
        permitted[who] = _actions(s, who, online and looping)
        connected = connected or online
    state = "connected" if connected else "disconnected" if heard else "never connected"
    host = next((link["host"] for link in links.values()), "")
    return dict(name=name, host=host, state=state, contact=heard, since="contact",
                rows=rows, permitted=permitted, local=False)


def models(s, now):
    """The embedded adapter first, then each connector by name."""
    bound = {}
    for who, link in s.get("remote", {}).items():
        bound.setdefault(link["connector"], {})[who] = link
    out = {("adapter", "embedded"): _embedded(s, now)}
    out.update({("adapter", "remote", name): _connector(s, name, bound[name], now) for name in sorted(bound)})
    return out


def _age(model, now):
    return f"{model['since']} {ago(now - model['contact'])} ago" if model["contact"] else f"{model['since']} none"


class AdapterRow(Row):
    def __init__(self, key, model, now):
        summary = (model["name"], model["host"], model["state"], _age(model, now), f"{len(model['rows'])} members")
        super().__init__([(" · ".join(summary), "green" if model["state"] == "connected" else "yellow")],
                         key, f"Adapter {model['name']}", *summary[1:])
        self.model = model

    def open(self):
        return View(self.key, self.model)


class View(Board):
    """One adapter on the whole screen. The team view keeps its own selection and layout meanwhile."""
    def __init__(self, key, model):
        super().__init__(PaneNavigation(back=True))
        self.key, self.model = key, model
        self.nav.bind([adapter_members_part(model["rows"], WIDE)])      # a key can come before the first picture
        self.nav.selected["Members"] = min(model["rows"], default=None)

    def keys(self, data, jump):
        return self.nav.keys(data, lambda who: self._jump(who, jump))

    def _jump(self, who, jump):
        """Returns why not."""
        if who not in self.model["rows"]:
            return "No member to jump to"
        if not self.model["local"]:
            return "Jump unsupported for a remote member"
        if "window" not in self.model["permitted"][who] or not jump or not jump(who):
            return "No window in this session"

    def lines(self, s, width, height, now):
        model = self.model = models(s, now).get(self.key) or dict(
            self.model, state="removed", contact=None, rows={}, permitted={})
        return super().lines(("Adapter", model["name"], model["host"]), f"{model['state']} · {_age(model, now)}",
                             "green" if model["state"] == "connected" else "yellow", None, model["rows"],
                             adapter_timers_part(s, model["rows"], now, embedded=model["local"], current=model["state"] == "connected"), width, height, now,
                             permitted=model["permitted"], window=lambda who: model["local"] and "window" in model["permitted"][who])


def add(parts, s, now, nav):
    """The pane of the team view. It appears only when asked for, so the layouts stay as they are."""
    if nav and nav.pane == PANE:
        rows = [AdapterRow(key, model, now) for key, model in models(s, now).items()]
        parts.append(("🔌", PANE, "blue", "", rows))
