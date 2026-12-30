"""The dashboard: a full screen picture of the team that redraws itself. It only reads.
`eng run` starts it as a program of its own, so that nothing here can slow or stop the loop."""
import os, re, select, shutil, signal, sqlite3, subprocess, sys, time, unicodedata
from contextlib import contextmanager, nullcontext
from pathlib import Path

import eng, loop

READ_EVERY = 2          # seconds between two looks at the data. The clocks move every second
WIDE, TALL = 130, 36    # from this size on: two columns, and frames around the parts
COLOURS = dict(bold="1", dim="2", red="1;31", green="32", yellow="33", blue="1;34", cyan="36", alarm="1;97;41", head="1;97;44")
# Only signs that take two cells everywhere: no sign that needs U+FE0F behind it.
STATES = {"works": ("🟢", "working", "green"), "waits": ("⏳", "waiting", "yellow"),
          "free": ("💤", "idle", "cyan"), "out": ("🌙", "out", "dim")}
GROUPS = {"running": ("🏃", "running", "green"), "ready": ("📥", "ready", "cyan"), "after": ("🔗", "waiting", "yellow"),
          "red": ("🚨", "red", "red"), "held": ("🧊", "on hold", "dim"), "done": ("✅", "done today", "dim")}
MODES = {"live": "🚀 live", "dry": "🧪 dry", "off": "🛑 off"}
TYPED = {"next": "👉", "clear": "🧹", "compact": "📦", "save": "💾", "rename": "🔖", "restart": "🔄", "stop": "🛑",
         "later": "⏰", "end-wait": "🔔"}


# --- text in cells of the terminal
def clean(text):
    """Without what has no cell or an unsure one: control characters, joiners, marks, U+FE0F, skin colours."""
    text = "".join(" " if c.isspace() else c for c in str(text))
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me") and not "🏻" <= c <= "🏿")


def cells(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def cut(text, width):
    """Exactly so many cells: cut with …, or filled up."""
    text = clean(text)
    if cells(text) > width:
        room, kept = width - 1, ""
        for c in text:
            room -= cells(c)
            if room < 0:
                break
            kept += c
        text = kept + "…" if width > 0 else ""
    return text + " " * (width - cells(text))


def line(parts, width):
    """One line of exactly so many cells, from (text, colour) parts."""
    out = []
    for text, colour in parts:
        text = clean(text)
        text = cut(text, min(cells(text), width))
        out.append((text, colour))
        width -= cells(text)
    return out + [(" " * width, "")]


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02}" if s < 86400 else f"{s // 86400}d{s % 86400 // 3600:02}"


# --- what it shows
@contextmanager
def copied():
    """The data in memory, as eng.data() gives it. The real files are only read, and only for a moment."""
    d = eng.folder()
    file, shared = os.path.join(d, "eng.db"), os.path.expanduser(eng.team().get("machines_db") or "machines.db")
    if not os.path.exists(file):
        raise eng.No("no tasks yet: eng add")

    def reads(path):
        return sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=1)
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        for path, take in ((file, lambda real: real.backup(db)),
                           (os.path.join(d, shared), lambda real: db.executemany(
                               "INSERT INTO machine_use VALUES (?,?,?,?,?)", real.execute("SELECT * FROM machine_use").fetchall()))):
            real = reads(path)
            try:
                take(real)
            finally:
                real.close()
            if path == file:
                version = eng.col(db, "PRAGMA user_version")[0]
                if version != eng.VERSION:
                    raise eng.No(f"eng.db has version {version}, this eng needs {eng.VERSION}")
                db.execute("CREATE TABLE machine_use " + eng.MACHINE_USE)
        yield db
    finally:
        db.close()


def snapshot():
    cfg, day = eng.team(), time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
    with copied() as db:
        s = eng.status(lambda: nullcontext(db))
        s["done"] = [dict(t) for t in db.execute("SELECT * FROM task WHERE state = 'DONE' AND changed >= ? ORDER BY changed DESC", (day,))]
        s["typed"] = [dict(n) for n in db.execute("SELECT * FROM notice WHERE typed IS NOT NULL ORDER BY typed DESC, id DESC LIMIT 60")]
        going = {t["id"]: eng.col(db, "SELECT state FROM report WHERE task = ? ORDER BY id DESC LIMIT 1", t["id"]) for t in s["tasks"]}
        looks = set(eng.col(db, f"SELECT id FROM task WHERE {eng.LOOK}"))
    s["folder"] = eng.folder()
    s["called"] = {w: eng.called(cfg, w) for w in cfg["members"]}
    s["context"] = {w: m.get("context") for w, m in cfg["members"].items()}
    s["lead"] = [t for t in s["tasks"] if not t["hold"] and (
        t["state"] == "WAITS" or (t["state"] == "RED" and t["id"] not in looks)
        or (t["state"] == "RUNNING" and going[t["id"]] == ["RED_KEEP"]))]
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
    if rows:
        return "🔥", "NEEDS THE LEAD", "alarm", str(len(rows)), rows
    return "🎉", "Nothing needs the lead", "green", "", []


def members_part(s, now, width):
    names = min(max([cells(clean(n)) for n in s["names"].values()] or [4]), 22 if width >= 100 else 12)
    models = {w: re.sub(r"^claude-", "", (s["states"].get(w) or {}).get("model") or "") for w in s["members"]}
    wide = max(map(cells, models.values()), default=0) if width >= 100 else 0
    title, rows = {t["id"]: t["title"] for t in s["tasks"]}, []
    for who, has in s["members"].items():
        seen, plain = s["states"].get(who) or {}, s["plain"][who]
        sign, word, colour = STATES.get(re.split(r"[ :,]", plain)[0], ("❔", "unknown", "dim"))
        if seen.get("state") == "gone" and who not in s["out"]:
            sign, word, colour = "👻", "gone", "red"
        used, limit, left = seen.get("used") or 0, s["context"].get(who), seen.get("quota")
        since = ago(now - seen["since"]) if seen.get("since") and word != "out" else "-"
        text = "; ".join(f"#{n} {title[n]}" for n in has) or plain
        if has and word == "waiting" and width >= 100:          # what it waits for matters more than the whole title
            text = f"{clean(text)[:30].rstrip()} · {plain}"
        row = [(sign + " ", ""), (cut(s["names"][who], names) + " ", "bold")]
        row += [(cut(models[who], wide) + " ", "blue")] if wide else []
        row += [(cut(word, 8), colour), (f"{since:>6} ", "dim"),
                (f"🧠{used // 1000:>4}k ", "red" if limit and used >= limit else ""),
                (f"🔋{left:>3.0f}% " if left is not None and left >= loop.QUOTA else f"🆘{left:>3.0f}% " if left is not None else "🔋   - ",
                 "red" if left is not None and left < loop.QUOTA else ""), (text, "" if has else "dim")]
        rows.append(row)
    return "👥", "Members", "blue", "", rows


def tasks_part(s, now, width, room):
    """Every group gets a row before one gets its second."""
    groups = {g: [] for g in GROUPS}
    for t in s["tasks"]:
        if group(t):
            groups[group(t)].append(t)
    groups["done"] = s["done"]
    got = share([len(ts) for ts in groups.values()], room)
    rows = []
    for (g, ts), n in zip(groups.items(), got):
        for t in ts[:n]:
            who = s["called"].get(t["member"]) if g in ("running", "red", "done") else None
            more = f" 👤 {who}" if who else ""
            tail = t.get("why") if g in ("ready", "after", "held") else ago(now - t["changed"]) if g in ("running", "done") else t["note"]
            rows.append([(GROUPS[g][0] + " ", ""), (f"#{t['id']:<4} P{t['priority']} ", GROUPS[g][2]),
                         (f"{tail} · " if g == "after" else "", "yellow"), (t["title"], "dim" if g == "done" else ""),
                         (more, "blue"), (f" ({tail})" if tail and g != "after" else "", "dim")])
    counts = "  ".join(f"{sign} {len(groups[g])}" + (f" {word}" if width >= 100 else "") for g, (sign, word, _) in GROUPS.items())
    return "📋", "Tasks", "cyan", counts, rows


def machines_part(s):
    member, rows, free = {t["id"]: s["called"].get(t["member"]) for t in s["tasks"]}, [], []
    for name, m in s["machines"].items():
        until = f" until {eng.hm(m['until'])}" if m["until"] else ""
        if m["task"]:
            who = member.get(m["task"])
            rows.append([("🔒 ", ""), (name, "bold"), (f" 👤 {who}" if who else "", "blue"), (f" task {m['task']}{until}", "")])
        elif m["hold"]:
            rows.append([("✋ ", ""), (name, "bold"), (f" held{until}: {m['hold']}", "yellow")])
        elif m["busy"]:
            rows.append([("🚧 ", ""), (name, "bold"), (f" busy: {m['busy']}", "yellow")])
        else:
            free.append(name)
    used = len(rows)
    if free:
        rows.append([("🆓 ", ""), (", ".join(free), "green")])
    return "💻", "Machines", "yellow", f"{used} in use, {len(free)} free", rows


def typed_part(s):
    rows = [[(TYPED.get(n["types"], "🤖") + " ", ""), (time.strftime("%H:%M ", time.localtime(n["typed"])), "dim"),
             (f"{n['types']} ", "cyan"), (s["called"].get(n["member"], n["member"] or "-"), "bold"),
             (f" #{n['task']}" if n["task"] else "", ""), (f" {n['text']}", "dim")] for n in s["typed"]]
    return "🤖", "Typed", "blue", "" if rows else "nothing yet", rows


# --- the layout
def share(wants, room):
    """Deals the rows out, one each per turn, until all have what they want or none is left."""
    got = [0] * len(wants)
    while room > 0 and got != list(wants):
        for i, want in enumerate(wants):
            if got[i] < want and room > 0:
                got[i], room = got[i] + 1, room - 1
    return got


def panel(part, rows, width, height, frame):
    """A title and its rows, exactly so high."""
    sign, title, colour, more, all_rows = part
    if height < 1:
        return []
    cut_off = f" {rows}/{len(all_rows)}" if rows < len(all_rows) else ""
    head = [("╭─ " if frame else "", colour if colour != "alarm" else "red"), (f"{sign} {title}{cut_off} ", colour), (f" {more} " if more else "", "bold")]
    used = sum(cells(clean(t)) for t, _ in head)
    edge = "red" if colour == "alarm" else colour
    head.append(("─" * max(0, width - used - (1 if frame else 0)) + ("╮" if frame else ""), edge))
    inner = width - 4 if frame else width
    body = [line(r, inner) for r in all_rows[:rows]]
    body += [line([], inner)] * (height - len(body) - (2 if frame else 1))
    if frame:
        body = [[("│ ", edge), *r, (" │", edge)] for r in body] + [[("╰" + "─" * (width - 2) + "╯", edge)]]
    return [line(r, width) for r in [head, *body]][:height]


def column(parts, width, height, frame, got=None):
    """The parts below each other. Each keeps its title, and the rows are dealt out."""
    extra = 2 if frame else 1
    got = got or share([len(p[4]) for p in parts], height - extra * len(parts))
    out = []
    for i, (part, n) in enumerate(zip(parts, got)):
        high = height - len(out) if i == len(parts) - 1 else n + extra
        out += panel(part, n, width, min(high, height - len(out)), frame)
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
    return line([(left + last + cut(where, max(0, room)) + clock, "head")], width)


def picture(s, width, height, now):
    """Exactly `height` lines of exactly `width` cells, as lists of (text, colour)."""
    frame = width >= WIDE and height >= TALL
    lead = lead_part(s, now)
    top = [header(s, now, width)]
    n = min(len(lead[4]), max(1, height // 4))
    top += panel(lead, n, width, n + (2 if frame and n else 1), frame and n > 0)
    room = max(0, height - len(top))
    if width >= WIDE:
        left = width * 3 // 5
        right = width - left - 1
        members = members_part(s, now, left)
        extra = 2 if frame else 1
        n = min(len(members[4]), max(1, (room - 2 * extra) // 2))
        a = column([members, tasks_part(s, now, left, max(0, room - 2 * extra - n))], left, room, frame)
        b = column([machines_part(s), typed_part(s)], right, room, frame)
        rest = [[*x, (" ", ""), *y] for x, y in zip(a, b)]
    else:
        members, machines, typed = members_part(s, now, width), machines_part(s), typed_part(s)
        whole = tasks_part(s, now, width, height)
        free = max(0, room - 4)                         # members and tasks first, the last two get what is left
        n = min(len(members[4]), free // 2)
        small = share([min(2, len(machines[4])), min(2, len(typed[4]))], free - n)
        got = [n, *share([len(whole[4])], free - n - sum(small)), *small]
        more = share([len(p[4]) - g for p, g in zip((members, whole, machines, typed), got)], free - sum(got))
        got = [a + b for a, b in zip(got, more)]
        rest = column([members, tasks_part(s, now, width, got[1]), machines, typed], width, room, False, got)
    lines = (top + rest)[:height]
    return lines + [line([], width)] * (height - len(lines))


def painted(lines):
    """The picture for a terminal: each line at its place, all in one go."""
    rows = [f"\x1b[{i};1H" + "".join(f"\x1b[{COLOURS[c]}m{t}\x1b[0m" if c else t for t, c in row) for i, row in enumerate(lines, 1)]
    return "\x1b[?2026h" + "".join(rows) + "\x1b[?2026l"


def plain(lines):
    return "\n".join("".join(t for t, _ in row).rstrip() for row in lines)


# --- the window
class Screen:
    """The last good data and the faults. A fault is shown, and written to loop.log once."""
    def __init__(self, logs):
        self.logs, self.data, self.read, self.unread, self.fault = logs, None, 0, "", ""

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
                out = picture(self.data, width, height, now)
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
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    with keys_quiet(sys.stdin if own else sys.stdout):
        try:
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
                if select.select([sys.stdin], [], [], 0.2)[0]:
                    key = os.read(sys.stdin.fileno(), 64)
                    if not key or b"q" in key.lower():
                        return None
        except (KeyboardInterrupt, OSError):            # OSError: the window is closed
            return None
        finally:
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
    p = None
    if sys.stdout.isatty() and os.environ.get("TERM", "dumb") != "dumb":
        try:
            d = eng.folder()
            with open(os.path.join(d, "loop.log"), "a") as log:
                p = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "eng.py"), "dash", "--dir", d],
                                     stdin=subprocess.PIPE, stderr=log)
        except (OSError, eng.No, subprocess.SubprocessError) as e:
            print("no dashboard:", e, flush=True)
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
