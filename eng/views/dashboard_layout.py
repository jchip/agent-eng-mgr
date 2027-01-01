"""Compose dashboard parts into a frame and paint it in the terminal."""
import os
import re
import time

from .cells import cells, clean, cut, line
from .navigation import Rows, targets

WIDE, TALL = 130, 36
COLOURS = dict(focus="1;30;46", popup="37;44", bold="1", dim="2", red="1;31", green="32", yellow="33", blue="1;34", cyan="36", alarm="1;97;41", head="1;97;44")
MODES = {"live": "🚀 live", "dry": "🧪 dry", "off": "🛑 off"}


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


def column(parts, width, height, frame, got=None, nav=None, *, allocate=share, locate_focus=focused_index, draw_panel=panel):
    """The parts below each other. Each keeps its title, and the rows are dealt out."""
    extra = 2 if frame else 1
    got = got or allocate([len(p[4]) for p in parts], height - extra * len(parts), locate_focus(parts, nav))
    out = []
    for i, (part, n) in enumerate(zip(parts, got)):
        high = height - len(out) if i == len(parts) - 1 else n + extra
        out += draw_panel(part, n, width, min(high, height - len(out)), frame, nav)
    return out


def header(s, now, width, *, every):
    beat, mode = s["loop"]["beat"], s["loop"]["mode"]
    left = f" 🤖 AEM  {MODES.get(mode, mode)}  "
    last = time.strftime("🕐 %H:%M:%S", time.localtime(beat)) if beat else "🕐 no round yet"
    wait = beat + every - now if beat else 0
    process = s["loop"].get("process", {}).get("state")
    if process in ("stopped", "stopping"):
        last += f"  💀 {process}"
    elif beat and mode != "off":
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
        help_text = nav.popup.help
    elif not nav.panes:
        help_text = "No rows"
        if height >= 4:
            return [line([(badge.rjust(width), "dim")], width), line([(" " + help_text, "dim")], width)]
    elif nav.pane not in nav.panes:
        help_text = "No rows  Tab pane"
    else:
        tabs = "Tab pane" if len(nav.panes) > 1 else "Tab off (only one pane has rows)"
        windows = len(targets(nav.panes[nav.pane][nav.index()])) if nav.pane == "Members" else 0
        jump = "  Enter/w choose window" if windows > 1 else "  Enter/w window" if windows else ""
        jump = jump or ("  Enter open" if nav.pane == "Adapters" else "")
        help_text = f"{tabs}  Arrows move  Space details{jump}  PgUp/Dn  Home/End"
    room = max(0, width - len(badge) - 1)
    shown = nav.hint or help_text
    if nav.layout == "C" and not (nav.hint or nav.popup) and 1 + cells(shown + "  M chat") <= room:
        shown += "  M chat"
    hint = cut(" " + shown, room) + (" " if room else "")
    return [line([(hint + badge, "dim")], width)]


def _lead_panel(lead, width, height, frame, nav, draw_panel, limit=None):
    n = min(len(lead[4]), max(1, height // 4))
    if limit is not None:
        n = min(n, limit)
    return draw_panel(lead, n, width, n + (2 if frame and n else 1), frame and n > 0, nav)


def _interactive(parts, lead, width, height, nav, *, frame, full, header, footer, draw_panel, draw_column):
    if not nav:
        return None, []
    all_parts = [*parts, lead]
    nav.bind(all_parts)
    bottom = footer()
    tight = height - len(bottom) < 3 and nav.pane in nav.panes
    if nav.pane and (height < 3 or tight or (full and height < 17)):
        part = next(p for p in all_parts if p[1] == nav.pane)
        if height == 2 and part[4]:
            bottom = []
        room = max(0, height - len(bottom) - 1)
        body = draw_panel(part, room, width, room + 1, False, nav)
        return nav.overlay((body + bottom)[:height], width), bottom
    if not full:
        shown = [part for part in parts if nav.includes(part[1])]
        alerts = nav.includes(lead[1])
        room = max(0, height - len(bottom) - 1)
        minimum = len(shown) + len(nav.panes) + int(alerts)
        if nav.pane and room < minimum:
            part = next(p for p in all_parts if p[1] == nav.pane)
            body = draw_panel(part, max(0, room - 1), width, room, False, nav)
        else:
            body = []
            if alerts:
                # The minimum already includes one row per nonempty pane.
                body = _lead_panel(lead, width, height, frame, nav, draw_panel, 1 + room - minimum)
            body += draw_column(shown, width, room - len(body), frame, nav=nav)
        return nav.overlay(([header()] + body + bottom)[:height], width), bottom
    return None, bottom


def picture(lead, primary, side, width, height, nav, *, wide, full, frame, header, footer,
            draw_panel=panel, draw_column=column, allocate=share, locate_focus=focused_index):
    """Keep the layout's panes reachable even when only one fits."""
    parts = [*primary, *side]
    short, bottom = _interactive(parts, lead, width, height, nav, frame=frame, full=full,
                                 header=header, footer=footer, draw_panel=draw_panel, draw_column=draw_column)
    if short is not None:
        return short
    top = [header()]
    top += _lead_panel(lead, width, height, frame, nav, draw_panel)
    room = max(0, height - len(top) - len(bottom))
    if wide:
        left = width * 3 // 5
        got = allocate([len(part[4]) for part in primary], room - (4 if frame else 2), locate_focus(primary, nav))
        one = draw_column(primary, left, room, frame, got, nav)
        two = draw_column(side, width - left - 1, room, frame, nav=nav)
        rest = [[*x, (" ", ""), *y] for x, y in zip(one, two)]
    else:
        free = max(0, room - len(parts))
        wants = [len(part[4]) for part in parts]
        got = allocate([*wants[:2], *(min(2, n) for n in wants[2:])], free, locate_focus(parts, nav))
        extra = allocate([w - g for w, g in zip(wants, got)], free - sum(got))
        got = [a + b for a, b in zip(got, extra)]
        rest = draw_column(parts, width, room, False, got, nav)
    lines = (top + rest + bottom)[:height]
    lines += [line([], width)] * (height - len(lines))
    return nav.overlay(lines, width) if nav else lines


def painted(lines, *, colours=COLOURS, clear=False, previous=()):
    """Paint changed rows at full width, including their trailing spaces."""
    rows = [f"\x1b[{i};1H" + "".join(f"\x1b[{colours[c]}m{t}\x1b[0m" if c else t for t, c in row)
            for i, row in enumerate(lines, 1) if clear or i > len(previous) or row != previous[i - 1]]
    if not rows and not clear:
        return ""
    return "\x1b[?2026h" + ("\x1b[2J" if clear else "") + "".join(rows) + "\x1b[?2026l"


def plain(lines):
    return "\n".join("".join(t for t, _ in row).rstrip() for row in lines)
