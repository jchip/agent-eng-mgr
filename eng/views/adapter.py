"""One view model and screen for adapters, shared by the team dashboard and remote-dash."""
from domain import remote
from domain.assistants import member as assistant
from .cells import ago, line
from .navigation import Row

PANE = "Adapters"
FRESH = 15          # seconds without a status until a connector's members are no longer current
STALE = 180         # seconds without a round until the loop's readings are old, as long as the loop itself allows


def move(names, selected, delta):
    if not names:
        return None
    current = names.index(selected) if selected in names else 0
    return names[min(len(names) - 1, max(0, current + delta))]


def label(row):
    detail = " ".join(filter(None, (row["assistant"], row["model"], row["effort"])))
    context = f"{row['used']:,} tokens" if row["used"] is not None else ""
    if row["percent"] is not None:
        context = " ".join(filter(None, (context, f"{row['percent']}% left")))
    delivery = " · ".join(filter(None, (row["delivery"], "request pending" if row["pending"] else "")))
    return " · ".join(filter(None, (detail, row["state"], context, delivery)))


def _members(rows, selected, detail, draw, room):
    if not rows or room <= 0:
        return []
    names = sorted(rows)
    size = room - int(bool(detail) and room > 1)
    start = max(0, names.index(selected) - size + 1)
    shown = lambda name: rows[name].get("name", name)
    lines = [draw(f"{shown(name):<10}  {label(rows[name])}", "focus" if name == selected else "")
             for name in names[start:start + size]]
    if detail and room > 1:
        lines.append(draw(f"{shown(selected)} · {detail}", "dim"))
    return lines


def screen(title, status, colour, note, rows, selected, detail, footer, width, height):
    """At most height lines. The footer, if any, is the last one."""
    if width < 1 or height < 1:
        return []
    draw = lambda text, colour="": line([(text, colour)], width)
    out = [draw(" · ".join(filter(None, title)), "head"), draw(status, colour)]
    if note:
        out.append(draw(note, "dim"))
    out.extend(_members(rows, selected, detail, draw, height - len(out) - int(footer is not None)))
    if footer is not None:
        out = out[:height - 1] + [draw(footer, "dim")]
    return out[:height]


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
    return dict(members=members, epochs=(saved or {}).get("epochs", {}))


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


class View:
    """One adapter on the whole screen. The team view keeps its own selection and layout meanwhile."""
    def __init__(self, key, model):
        self.key, self.model = key, model
        self.selected = min(model["rows"], default=None)
        self.hint = ""

    def press(self, key, delta, jump):
        """Return True to go back to the team view."""
        self.hint = ""
        if key == b"\x1b":
            return True
        if delta:
            self.selected = move(sorted(self.model["rows"]), self.selected, delta)
        elif key in (b"\r", b"\n", b"w"):
            if self.selected not in self.model["rows"]:
                self.hint = "No member to jump to"
            elif not self.model["local"]:
                self.hint = "Jump unsupported for a remote member"
            elif "window" not in self.model["permitted"][self.selected] or not jump or not jump(self.selected):
                self.hint = "No window in this session"
        else:
            self.hint = "Unsupported here. Esc goes back"
        return False

    def lines(self, s, width, height, now):
        model = self.model = models(s, now).get(self.key) or dict(
            self.model, state="removed", contact=None, rows={}, permitted={})
        if self.selected not in model["rows"]:
            self.selected = min(model["rows"], default=None)
        permitted = model["permitted"].get(self.selected)
        detail = f"permitted: {', '.join(permitted) or 'none'}" if self.selected else None
        window = " · Enter window" if model["local"] and "window" in (permitted or []) else ""
        out = screen(("Adapter", model["name"], model["host"]), f"{model['state']} · {_age(model, now)}",
                     "green" if model["state"] == "connected" else "yellow", None, model["rows"], self.selected,
                     detail, self.hint or f"Esc back{window} · ↑↓ select · q close", width, height)
        return out + [line([], width)] * (height - len(out))


def add(parts, s, now, nav):
    """The pane of the team view. It appears only when asked for, so the layouts stay as they are."""
    if nav and nav.pane == PANE:
        rows = [AdapterRow(key, model, now) for key, model in models(s, now).items()]
        parts.append(("🔌", PANE, "blue", "", rows))
