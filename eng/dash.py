"""The dashboard: a full screen picture of the team that redraws itself. It only reads.
`eng run` starts it as a program of its own, so that nothing here can slow or stop the loop."""
import os, re, select, shutil, signal, subprocess, sys, time
from contextlib import contextmanager, nullcontext
from store.db import snapshot_db
from store.timed import TimedRepo
from views.timed import dashboard_item
from views.cells import ago, cells, clean, cut, line
from views.navigation import POPUP_HELP, Navigation, Row, Rows
from views.plugins import plugins_part
from views.timers import stamp, timers_part

import eng, loop, window

READ_EVERY = 2          # seconds between two looks at the data. The clocks move every second
WIDE, TALL = 130, 36    # from this size on: two columns, and frames around the parts
COLOURS = dict(focus="1;30;46", popup="37;44", bold="1", dim="2", red="1;31", green="32", yellow="33", blue="1;34", cyan="36", alarm="1;97;41", head="1;97;44")
# Only signs that take two cells everywhere: no sign that needs U+FE0F behind it.
STATES = {"works": ("🟢", "working", "green"), "waits": ("⏳", "waiting", "yellow"),
          "free": ("💤", "idle", "cyan"), "out": ("🌙", "out", "dim")}
GROUPS = {"running": ("🏃", "running", "green"), "ready": ("📥", "ready", "cyan"), "after": ("🔗", "waiting", "yellow"),
          "red": ("🚨", "red", "red"), "held": ("🧊", "on hold", "dim"), "done": ("✅", "done today", "dim")}
MODES = {"live": "🚀 live", "dry": "🧪 dry", "off": "🛑 off"}
TYPED = {"next": "👉", "clear": "🧹", "compact": "📦", "save": "💾", "rename": "🔖", "restart": "🔄", "stop": "🛑",
         "later": "⏰", "end-wait": "🔔"}


# --- what it shows
def copied():
    return snapshot_db(eng.folder(), eng.team().get("machines_db"))


def snapshot():
    cfg, day = eng.team(), time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
    with copied() as db:
        s = eng.status(lambda: nullcontext(db))
        for key in ("untils", "deferred", "reservations"):
            s[key] = loop.value(db, key) or {}
        s["timed"] = [dashboard_item(r) for r in TimedRepo(db).items(active=True)]
        s["checks"] = cfg.get("checks", [])
        s["check_state"] = loop.value(db, "checks") or {}
        s["machine_plugins"] = cfg.get("machine_plugins", [])
        s["machine_plugin_state"] = loop.value(db, "machine_plugins") or {}
        s["done"] = [dict(t) for t in db.execute("SELECT * FROM task WHERE state = 'DONE' AND changed >= ? ORDER BY changed DESC", (day,))]
        s["typed"] = [dict(n) for n in db.execute("SELECT * FROM notice WHERE typed IS NOT NULL ORDER BY typed DESC, id DESC")]
        going = {t["id"] for t in s["tasks"] if eng.pending_red_keep(db, t)}
        looks = set(eng.col(db, f"SELECT id FROM task WHERE {eng.LOOK}"))
    s["folder"] = eng.folder()
    s["called"] = {w: eng.called(cfg, w) for w in cfg["members"]}
    s["context"] = {w: m.get("context") for w, m in cfg["members"].items()}
    s["lead"] = [t for t in s["tasks"] if not t["hold"] and (
        t["state"] == "WAITS" or (t["state"] == "RED" and t["id"] not in looks)
        or t["id"] in going)]
    return s


def group(t):
    if t["state"] == "RUNNING":
        return "running"
    if t["hold"]:
        return "held"
    if t["state"] == "READY":
        return "after" if t["why"].startswith("waits for task") else "ready"
    return "red" if t["state"] == "RED" else None           # an open question stands at the top


# --- the parts: each is (sign, title, colour, more for the title, rows). A row is a list of (text, colour)
def lead_part(s, now):
    rows = [[("💀 ", ""), (text, "red")] for text in s["dead"]]
    lw = s.get("lead_wake") or {}
    if lw.get("lead_gone"):
        rows.append([("👻 ", ""), (f"Lead pane {lw.get('pane') or ''} is gone or its agent has ended", "red")])
    if lw.get("unanswered"):
        n, age = lw["count"], ago(now - lw["oldest"])
        rows.append([("🔕 ", ""), (f"Lead doesn't answer ({lw['tries']} tries, {n} notice{'s' if n != 1 else ''} waiting, oldest {age})", "red")])
    if lw.get("blocked"):
        n, age = lw["count"], ago(now - lw["blocked_since"])
        why = lw.get("blocked_why") or "unknown reason"
        rows.append([("🚫 ", ""), (f"Can't wake lead for {age} ({n} notice{'s' if n != 1 else ''} waiting): {why}", "red")])
    for who, seen in s["states"].items():
        if seen.get("state") == "waiting" and who in s["members"] and who not in s["out"]:
            rows.append([("💬 ", ""), (s["called"][who], "bold"), (" has an open dialog in its window", "yellow")])
    for t in sorted(s["lead"], key=lambda t: (t["priority"], t["changed"])):
        sign, colour = ("❓ ", "yellow") if t["state"] == "WAITS" else ("🚨 ", "red")
        rows.append([(sign, ""), (f"#{t['id']} ", "bold"), (s["called"].get(t["member"], "-"), colour),
                     (f" {ago(now - t['changed'])} ", "dim"), (t["note"] or t["title"], colour)])
    for i, row in enumerate(rows):
        text = "".join(t for t, _ in row)
        rows[i] = Row(row, (row[0][0], row[1][0] if len(row) > 2 or row[0][0] == "💀 " else ""), "Needs the lead", text)
    if rows:
        return "🔥", "NEEDS THE LEAD", "alarm", str(len(rows)), rows
    return "🎉", "Nothing needs the lead", "green", "", []


def lead_rows(s, names):
    wake, rows = s["lead_wake"], []
    for name, pane in s.get("leads", {}).items():
        state = "gone" if pane and wake["lead_gone"] else "blocked" if wake["blocked"] else "unanswered" if wake["unanswered"] else ""
        count = wake["count"]
        left = s.get("lead_context", {}).get(name, {}).get("context_left")
        role = "" if name.lower() == "lead" else " (lead)"
        parts = [("👤 ", ""), (cut(name, max(names, cells(name))), "bold"), (role + "  ", "cyan"),
                 ((pane or "no pane") + "  ", "dim"), (f"{count} unread  ", "yellow" if count else "dim"),
                 (state, "red")]
        if left is not None:
            parts.append((f"{'  ' if state else ''}{left}% context left", "dim"))
        rows.append(Row(parts, ("lead", name), f"Lead · {name}", f"Pane   {pane or 'not configured'}",
                        f"Context remaining   {left}%" if left is not None else "",
                        "Shared lead inbox", f"Unread   {count}", f"Attempts   {wake['tries']}",
                        f"Last attempt   {stamp(wake['last_at'])}" if wake["last_at"] else "",
                        state, wake.get("blocked_why")))
    return rows


def members_part(s, now, width):
    names = min(max([cells(clean(n)) for n in s["names"].values()] or [4]), 22 if width >= 100 else 12)
    # Only native rows share the abbreviated model column.
    models = {w: re.sub(r"^claude-", "", seen.get("model") or "") for w in s["members"]
              if (seen := s["states"].get(w) or {}).get("agent") != "agy" and seen.get("model_source") != "state"}
    wide = max(map(cells, models.values()), default=0) if width >= 100 else 0
    title, rows = {t["id"]: t["title"] for t in s["tasks"]}, lead_rows(s, names)
    for who, has in s["members"].items():
        seen, plain = s["states"].get(who) or {}, s["plain"][who]
        codex = seen.get("agent") == "codex"
        agy = seen.get("agent") == "agy"
        sign, word, colour = STATES.get(re.split(r"[ :,]", plain)[0], ("❔", "unknown", "dim"))
        if seen.get("state") == "gone" and who not in s["out"]:
            sign, word, colour = "👻", "gone", "red"
        used, limit, left = seen.get("used") or 0, s["context"].get(who), seen.get("quota")
        at = s.get("activity_since", {}).get(who, seen.get("since"))
        since = ago(now - at) if at and word != "out" else "-"
        text = "; ".join(f"#{n} {title[n]}" for n in has) or plain
        if has and word == "waiting" and width >= 100:          # what it waits for matters more than the whole title
            text = f"{clean(text)[:30].rstrip()} · {plain}"
        remaining = seen.get("context_left")
        brain = f"🧠{used // 1000:>4}k "
        if codex and remaining is not None:
            brain = f"🧠{remaining}% left "
        elif codex or (agy and not used):
            brain = "🧠   - "
        row = [(sign + " ", ""), (cut(s["names"][who], names) + " ", "bold")]
        if seen.get("model_source") != "state":
            since = since.rjust(6)
        metrics = [(cut(word, 8), colour), (since + " ", "dim"),
                   (brain, "red" if not codex and limit and used >= limit else ""),
                   (f"🔋{left:>3.0f}% " if left is not None and left >= loop.QUOTA else f"🆘{left:>3.0f}% " if left is not None else "🔋   - ",
                    "red" if left is not None and left < loop.QUOTA else "")]
        model, effort = seen.get("model"), seen.get("effort")
        if who not in models and model:
            model = clean(model)
            # Leave space for the frame, selection marker, and model separator.
            room = width - sum(cells(clean(part)) for part, _ in row + metrics) - 7
            if room > 0:
                row.append((cut(model, min(cells(model), room)) + " ", "blue"))
        elif who in models and wide:
            row.append((cut(models[who], wide) + " ", "blue"))
        row += metrics + [(text, "" if has else "dim")]
        rows.append(Row(row, who, f"Member · {s['names'][who]}", plain, text if has else "",
                        "Agent   Codex" if codex else "Agent   agy" if agy else "",
                        f"Context   {used:,} tokens" if used or not (codex or agy) else "",
                        f"Context remaining   {seen['context_left']}%" if codex and seen.get("context_left") is not None else "",
                        f"Quota   {left}%" if left is not None else "",
                        model, f"Effort   {clean(effort)}" if agy and effort else "", seen.get("why"), s["out"].get(who)))
    return "👥", "Members", "blue", "", rows


def tasks_part(s, now, width):
    """Keep a fair open-work summary and an unabridged list for navigation."""
    groups = {g: [] for g in GROUPS}
    for t in s["tasks"]:
        if g := group(t):
            groups[g].append(t)
    groups["done"] = s["done"]
    open_groups = [ts for g, ts in groups.items() if g != "done"]
    items = [t for ts in groups.values() for t in ts]

    def preview(count):
        got = share([len(ts) for ts in open_groups], count)
        visible = [t for ts, n in zip(open_groups, got) for t in ts[:n]]
        return visible + groups["done"][:count - len(visible)]

    def render(t):
        g = "done" if t["state"] == "DONE" else group(t)
        who = s["called"].get(t["member"]) if g in ("running", "red", "done") else None
        more = f" 👤 {who}" if who else ""
        tail = t.get("why") if g in ("ready", "after", "held") else ago(now - t["changed"]) if g in ("running", "done") else t["note"]
        parts = [(GROUPS[g][0] + " ", ""), (f"#{t['id']:<4} P{t['priority']} ", GROUPS[g][2]),
                 (f"{tail} · " if g == "after" else "", "yellow"), (t["title"], "dim" if g == "done" else ""),
                 (more, "blue"), (f" ({tail})" if tail and g != "after" else "", "dim")]
        return Row(parts, t["id"], f"Task #{t['id']} · {t['state']}", t["title"],
                   f"Priority {t['priority']}   {t['kind']}   {t['level']}", who,
                   t["done_when"], t.get("why") or t["note"], t["job"],
                   f"Due   {stamp(t['due'])}" if t["due"] else "")
    rows = Rows(items, render, preview=preview)
    counts = "  ".join(f"{sign} {len(groups[g])}" + (f" {word}" if width >= 100 else "") for g, (sign, word, _) in GROUPS.items())
    return "📋", "Tasks", "cyan", counts, rows


def machines_part(s):
    member, rows, free = {t["id"]: s["called"].get(t["member"]) for t in s["tasks"]}, [], []
    used, reported_free = 0, 0
    for name, m in s["machines"].items():
        until = f" until {eng.hm(m['until'])}" if m["until"] else ""
        observed = m.get("observation")
        if observed:
            reach = observed["reachability"]
            external = ("in use by " + observed["in_use_by"] if observed["in_use"] else
                        "free" if reach == "reachable" else "use unknown")
            report = f"{reach}, {external}" + (" (conflicting reports)" if observed.get("conflict") else "")
        else:
            report = ""
        if m["task"]:
            who = member.get(m["task"])
            rows.append([("🔒 ", ""), (name, "bold"), (f" 👤 {who}" if who else "", "blue"), (f" {eng.holder_label(m['task'])}{until}", "")])
        elif m["hold"]:
            rows.append([("✋ ", ""), (name, "bold"), (f" held{until}: {m['hold']}", "yellow")])
        elif m["busy"]:
            rows.append([("🚧 ", ""), (name, "bold"), (f" busy: {m['busy']}", "yellow")])
        elif observed:
            rows.append([("💻 ", ""), (name, "bold"), (" " + report, "")])
            used += int(observed["in_use"])
            reported_free += int(not observed["in_use"] and observed["reachability"] == "reachable")
            rows[-1] = Row(rows[-1], name, "Machine · " + name, report)
            continue
        else:
            free.append(name)
            continue
        used += 1
        if report:
            rows[-1].append((" · reported " + report, "dim"))
        rows[-1] = Row(rows[-1], name, "Machine · " + name, "".join(t for t, _ in rows[-1]), m.get("busy"))
    if free:
        rows.append(Row([("🆓 ", ""), (", ".join(free), "green")], "free", "Free machines", *free))
    return "💻", "Machines", "yellow", f"{used} in use, {len(free) + reported_free} free", rows


def typed_part(s):
    def render(n):
        parts = [(TYPED.get(n["types"], "🤖") + " ", ""), (time.strftime("%H:%M ", time.localtime(n["typed"])), "dim"),
                 (f"{n['types']} ", "cyan"), (s["called"].get(n["member"], n["member"] or "-"), "bold"),
                 (f" #{n['task']}" if n["task"] else "", ""), (f" {n['text']}", "dim")]
        return Row(parts, n["id"], f"Typed · {n['types']}", stamp(n["typed"]), n["member"],
                   f"Task #{n['task']}" if n["task"] else "", n["text"])
    rows = Rows(s["typed"], render)
    return "🤖", "Typed", "blue", "" if rows else "nothing yet", rows


# --- the layout
def share(wants, room, focus=None):
    """Deal out rows in turn, keeping one for the focused pane when possible."""
    got = [0] * len(wants)
    while room > 0 and got != list(wants):
        for i, want in enumerate(wants):
            if got[i] < want and room > 0:
                got[i], room = got[i] + 1, room - 1
    if focus is not None and wants[focus] and not got[focus] and any(got):
        donor = max(range(len(got)), key=got.__getitem__)
        got[donor] -= 1
        got[focus] = 1
    return got


def focused_index(parts, nav):
    return next((i for i, part in enumerate(parts) if part[1] == nav.pane), None) if nav else None


def panel(part, rows, width, height, frame, nav=None):
    """A title and its rows, exactly so high."""
    edge = "red" if part[2] == "alarm" else part[2]
    if nav:
        part = nav.highlight(part, rows, width - 4 if frame else width)
    sign, title, colour, more, all_rows = part
    if height < 1:
        return []
    if nav and title in nav.labels:
        sign = nav.labels[title] + (" " + sign if width >= 16 else "")
    cut_off = f" {rows}/{len(all_rows)}" if rows < len(all_rows) else ""
    head = [("╭─ " if frame else "", edge), (f"{sign} {title}{cut_off} ", colour), (f" {more} " if more else "", "bold")]
    used = sum(cells(clean(t)) for t, _ in head)
    head.append(("─" * max(0, width - used - (1 if frame else 0)) + ("╮" if frame else ""), edge))
    inner = width - 4 if frame else width
    visible = all_rows.preview(rows) if isinstance(all_rows, Rows) else all_rows[:rows]
    body = [line(r, inner) for r in visible]
    body += [line([], inner)] * (height - len(body) - (2 if frame else 1))
    if frame:
        body = [[("│ ", edge), *r, (" │", edge)] for r in body] + [[("╰" + "─" * (width - 2) + "╯", edge)]]
    return [line(r, width) for r in [head, *body]][:height]


def column(parts, width, height, frame, got=None, nav=None):
    """The parts below each other. Each keeps its title, and the rows are dealt out."""
    extra = 2 if frame else 1
    got = got or share([len(p[4]) for p in parts], height - extra * len(parts), focused_index(parts, nav))
    out = []
    for i, (part, n) in enumerate(zip(parts, got)):
        high = height - len(out) if i == len(parts) - 1 else n + extra
        out += panel(part, n, width, min(high, height - len(out)), frame, nav)
    return out


def header(s, now, width):
    beat, mode = s["loop"]["beat"], s["loop"]["mode"]
    left = f" 🤖 eng  {MODES.get(mode, mode)}  "
    last = time.strftime("🕐 %H:%M:%S", time.localtime(beat)) if beat else "🕐 no round yet"
    wait = beat + loop.EVERY - now if beat else 0
    if beat and mode != "off":
        last += f"  ⏩ next in {wait:.0f}s" if wait > 0 else "  ⏩ next: now" if not s["dead"] else "  💀 stopped"
    clock = time.strftime(" %H:%M:%S ", time.localtime(now))
    where = f"  📁 {re.sub('^' + re.escape(os.path.expanduser('~')) + '(?=/)', '~', s['folder'])}"
    room = width - cells(left + last) - cells(clock)
    if room < 0:
        clock = clock.strip().center(min(width, len(clock)))
        return line([(cut(left + last, max(0, width - len(clock))) + clock, "head")], width)
    return line([(left + last + cut(where, max(0, room)) + clock, "head")], width)


def navigation_footer(nav, width, height, now):
    if height < 2:
        return []
    badge = f"{nav.layout} L"
    if width >= 24:
        badge += " layout"
    elif width < 3:
        badge = (nav.layout + "L")[:width]
    if nav.layout == "C" and height < 17 and nav.pane and width >= 16:
        badge = time.strftime("%H:%M:%S  ", time.localtime(now)) + badge
    if nav.popup:
        help_text = POPUP_HELP
    elif not nav.panes:
        help_text = "No rows"
        if height >= 4:
            return [line([(badge.rjust(width), "dim")], width), line([(" " + help_text, "dim")], width)]
    elif nav.pane not in nav.panes:
        help_text = "No rows  Tab pane"
    else:
        tabs = "Tab pane" if len(nav.panes) > 1 else "Tab off (only one pane has rows)"
        jump = "  Enter/w window" if nav.pane == "Members" else ""
        help_text = f"{tabs}  Arrows move  Space details{jump}  PgUp/Dn  Home/End"
    room = max(0, width - len(badge) - 1)
    hint = cut(" " + (nav.hint or help_text), room) + (" " if room else "")
    return [line([(hint + badge, "dim")], width)]


def picture(s, width, height, now, nav=None):
    """Keep the layout's panes reachable even when only one fits."""
    frame = width >= WIDE and height >= TALL
    full = not nav or nav.layout == "C"
    left = width * 3 // 5 if full and width >= WIDE else width
    lead = lead_part(s, now)
    members = members_part(s, now, left)
    tasks = tasks_part(s, now, left)
    right = [timers_part(s, now), machines_part(s), typed_part(s), plugins_part(s, now)]
    parts = [members, tasks, *right]
    footer = []
    if nav:
        all_parts = [*parts, lead]
        nav.bind(all_parts)
        footer = navigation_footer(nav, width, height, now)
        tight = height - len(footer) < 3 and nav.pane in nav.panes
        if nav.pane and (height < 3 or tight or (full and height < 17)):
            part = next(p for p in all_parts if p[1] == nav.pane)
            if height == 2 and part[4]:
                footer = []
            room = max(0, height - len(footer) - 1)
            body = panel(part, room, width, room + 1, False, nav)
            return nav.overlay((body + footer)[:height], width)
        if not full:
            shown = [part for part in parts if nav.includes(part[1])]
            room = max(0, height - len(footer) - 1)
            if nav.pane and room < len(shown) + len(nav.panes):
                part = next(p for p in shown if p[1] == nav.pane)
                body = panel(part, max(0, room - 1), width, room, False, nav)
            else:
                body = column(shown, width, room, frame, nav=nav)
            return nav.overlay(([header(s, now, width)] + body + footer)[:height], width)
    top = [header(s, now, width)]
    n = min(len(lead[4]), max(1, height // 4))
    top += panel(lead, n, width, n + (2 if frame and n else 1), frame and n > 0, nav)
    room = max(0, height - len(top) - len(footer))
    if width >= WIDE:
        a, b = share([len(members[4]), len(tasks[4])], room - (4 if frame else 2), focused_index(parts[:2], nav))
        one = column([members, tasks], left, room, frame, [a, b], nav)
        two = column(right, width - left - 1, room, frame, nav=nav)
        rest = [[*x, (" ", ""), *y] for x, y in zip(one, two)]
    else:
        free = max(0, room - len(parts))
        wants = [len(part[4]) for part in parts]
        got = share([*wants[:2], *(min(2, n) for n in wants[2:])], free, focused_index(parts, nav))
        extra = share([w - g for w, g in zip(wants, got)], free - sum(got))
        got = [a + b for a, b in zip(got, extra)]
        rest = column(parts, width, room, False, got, nav)
    lines = (top + rest + footer)[:height]
    lines += [line([], width)] * (height - len(lines))
    return nav.overlay(lines, width) if nav else lines


def painted(lines):
    """The picture for a terminal: each line at its place, all in one go."""
    rows = [f"\x1b[{i};1H" + "".join(f"\x1b[{COLOURS[c]}m{t}\x1b[0m" if c else t for t, c in row) for i, row in enumerate(lines, 1)]
    return "\x1b[?2026h" + "".join(rows) + "\x1b[?2026l"


def plain(lines):
    return "\n".join("".join(t for t, _ in row).rstrip() for row in lines)


# --- the window
def member_window(key, switch=False):
    """Resolve the selected ID on demand, using a read-only copy of the team's pins."""
    try:
        cfg = eng.team()
        with copied() as db:
            if isinstance(key, tuple):
                pane = cfg["meta"].get("lead_panes", {}).get(key[1]) if key[1] in cfg["meta"]["lead"] else None
                numbered = True
            else:
                placed = loop.placed(cfg, db)
                pane = placed["members"].get(key, {}).get("pane")
                numbered = key in placed["numbered"]
            server = loop.value(db, "tmux")
            if not pane or (numbered and (not server or window.server(cfg) != server)):
                return None
        if switch:
            return window.select_window(cfg, pane)
        location = window.tmux(cfg, "display-message", "-p", "-t", pane,
                               "#{pane_dead} #{session_name}:#{window_index} #{window_name} #{pane_id}")
        if location and location.startswith("0 ") and location.rstrip().endswith(" " + pane):
            return location[2:]
    except (eng.No, eng.DatabaseError, OSError, subprocess.SubprocessError):
        return None


class Screen:
    """The last good data and the faults. A fault is shown, and written to loop.log once."""
    def __init__(self, logs):
        self.nav = Navigation()
        self.logs, self.data, self.read, self.unread, self.fault = logs, None, 0, "", ""

    def keys(self, data):
        before = self.nav.popup
        quit_now = self.nav.keys(data, lambda key: member_window(key, switch=True))
        row = self.nav.popup
        if row and row is not before and self.nav.pane == "Members":
            location = (member_window(row.key) or "").strip() or "unavailable"
            self.nav.popup = Row(row, row.key, row.title, "tmux   " + location, *row.details)
        return quit_now

    def lines(self, width, height):
        now = time.time()
        if not 0 <= now - self.read < READ_EVERY:
            self.read, self.unread = now, ""
            try:
                self.data = snapshot()
            except Exception as e:
                self.unread = f"{type(e).__name__}: {e}"
        fault = self.unread
        out = []
        if self.data:
            try:
                out = picture(self.data, width, height, now, self.nav)
            except Exception as e:
                fault = f"{type(e).__name__}: {e}"
        if fault and fault != self.fault and self.logs:
            try:
                loop.log(now, f"DASHBOARD {fault}")
            except (OSError, eng.No):
                pass
        self.fault = fault
        out = out or [line([], width)] * height
        return ([line([(f"💥 the dashboard: {fault}", "alarm")], width)] + out[1:])[:height] if fault else out


def watch():
    """`eng dash`: until q. Beside a loop its input is a pipe, and it ends when the loop does."""
    os.environ["ENG_DIR"] = eng.folder()
    eng.team()
    if not sys.stdout.isatty():
        return plain(picture(snapshot(), *shutil.get_terminal_size(), time.time()))
    own = sys.stdin.isatty()
    screen = Screen(logs=not own)
    # The embedded dashboard also watches stdin for EOF when the loop exits.
    keys = sys.stdin.fileno() if own else int(os.environ.pop("ENG_DASH_KEYS", "-1"))
    inputs = [sys.stdin.fileno()] if keys < 0 or own else [sys.stdin.fileno(), keys]
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    try:
        with keys_quiet(sys.stdin if own else sys.stdout):
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
            before = None
            while True:
                size = os.get_terminal_size(sys.stdout.fileno())
                if (size, int(time.time())) != before:
                    if not before or before[0] != size:
                        sys.stdout.write("\x1b[2J")
                    before = size, int(time.time())
                    sys.stdout.write(painted(screen.lines(*size)))
                    sys.stdout.flush()
                for fd in select.select(inputs, [], [], 0.1)[0]:
                    data = os.read(fd, 4096)
                    if not data:
                        return None
                    if fd != keys:
                        continue
                    # A terminal may split an arrow sequence across reads.
                    while re.search(rb"\x1b(?:(?:\[|O)[0-9;]*)?$", data) and select.select([fd], [], [], 0.05)[0]:
                        more = os.read(fd, 64)
                        if not more:
                            return None
                        data += more
                    if screen.keys(data) and own:
                        return None
                    before = None
    except (KeyboardInterrupt, OSError):            # OSError: the window is closed
        return None
    finally:
        # Restore keyboard input before handing the screen back.
        try:
            sys.stdout.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        except OSError:
            pass


@contextmanager
def keys_quiet(tty):
    """Keys come at once and aren't shown. The terminal is as before at the end."""
    import termios
    fd = tty.fileno()
    before = termios.tcgetattr(fd)
    now = termios.tcgetattr(fd)
    now[3] &= ~(termios.ECHO | termios.ICANON)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, now)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)


@contextmanager
def beside():
    """The dashboard in the window of a loop, for as long as the loop runs. Only in a real terminal."""
    p, keys = None, -1
    if sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
        try:
            d = eng.folder()
            keys = os.dup(sys.stdin.fileno()) if sys.stdin.isatty() else -1
            with open(os.path.join(d, "loop.log"), "a") as log:
                p = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "eng.py"), "dash", "--dir", d],
                                     stdin=subprocess.PIPE, stderr=log, pass_fds=(keys,) if keys >= 0 else (),
                                     env={**os.environ, "ENG_DASH_KEYS": str(keys)})
        except (OSError, eng.No, subprocess.SubprocessError) as e:
            print("no dashboard:", e, flush=True)
        finally:
            if keys >= 0:
                os.close(keys)
    try:
        yield
    finally:
        if p:
            p.stdin.close()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
