"""The members' tmux windows: whose window a program runs in, what stands in the input line, and typing one line."""
import os, re, subprocess, time
from contextlib import contextmanager

from agents.guard import InputLineGuard
from domain.values import PANE

RULE, PROMPT = "─" * 10, "❯"        # Claude Code draws its input line between two rules, behind this prompt


def tmux(cfg, *words):
    """The output of one tmux command on the team's own server, or None. $TMUX doesn't count: it names the server of
    the window that AEM runs in."""
    server = os.path.expanduser(cfg["meta"].get("tmux", ""))
    where = ["-S" if "/" in server else "-L", server] if server else []
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        r = subprocess.run(["tmux", *where, *words], capture_output=True, text=True, timeout=10, env=env)
    except FileNotFoundError:
        return None
    return r.stdout if r.returncode == 0 else None


def server(cfg):
    """The team's tmux server as [pid, start_time], or None when it doesn't run."""
    got = tmux(cfg, "list-panes", "-a", "-F", "#{pid} #{start_time}")
    words = got.splitlines()[0].split() if got and got.splitlines() else []
    return words if len(words) == 2 else None


def select_window(cfg, pane):
    """Select only a window listed in the dashboard's own session and server."""
    here = os.environ.get("TMUX_PANE")
    parts = os.environ.get("TMUX", "").rsplit(",", 2)
    if not here or len(parts) != 3 or not parts[2].isdigit():
        return False
    session = "$" + parts[2]
    rows = tmux(cfg, "list-panes", "-s", "-t", session, "-F", "#{pid} #{pane_id} #{window_id} #{pane_dead}")
    windows = {p: w for pid, p, w, dead in map(str.split, (rows or "").splitlines())
               if pid == parts[1] and dead == "0"}
    if here not in windows or pane not in windows:
        return False
    return tmux(cfg, "select-window", "-t", session + ":" + windows[pane]) is not None


def seats(cfg):
    """Finds the window of a program: seat(pid) is (pane, steps up to the pane's first program) or (None, 0).
    Pane numbers of two servers can be the same, a program's parents can't."""
    listed = tmux(cfg, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}") or ""
    panes = {}
    for row in listed.splitlines():
        fields = row.split()
        if len(fields) != 2:
            continue
        pane, pid = fields
        if PANE.fullmatch(pane) and re.fullmatch(r"[1-9][0-9]*", pid):
            panes[pid] = pane
    ps = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10, check=True).stdout
    parent = dict(line.split() for line in ps.splitlines())

    def seat(pid):
        pid, steps = str(pid), 0
        while pid in parent and steps < 50:
            if pid in panes:
                return panes[pid], steps
            pid, steps = parent[pid], steps + 1
        return None, 0
    return seat


def carriers(seat):
    """{pane: ids} of the programs that carry ENG_MEMBER=<id>. macOS: ps -E puts a program's variables behind its command.
    The plain ps gives the command alone, so that a command that only names the variable doesn't count. ps hides the
    variables of Apple's own programs, such as the shell, but the member's tool below it shows them."""
    def ps(*what):
        r = subprocess.run(["ps", "-ww", *what, "-o", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=10)
        return dict(row.split(None, 1) for row in r.stdout.splitlines() if len(row.split(None, 1)) == 2)
    full = {pid: row for pid, row in ps("-ax", "-E").items() if "ENG_MEMBER=" in row}
    bare, out = ps("-p", ",".join(full)) if full else {}, {}
    for pid, row in full.items():
        pane = seat(pid)[0]
        if pane and pid in bare and row.startswith(bare[pid].rstrip()):
            for who in re.findall(r"(?<!\S)ENG_MEMBER=(\S+)", row[len(bare[pid].rstrip()):]):
                out.setdefault(pane, set()).add(who)
    return out


def title(cfg):
    """Gives each member's window the member's name. Two members in one window: both names."""
    names = {}
    for who, m in cfg["members"].items():
        at = m.get("pane") and tmux(cfg, "display-message", "-p", "-t", m["pane"], "#{window_id}")
        if at and at.strip():
            names.setdefault(at.strip(), []).append(m["name"])
    for w, both in names.items():
        tmux(cfg, "rename-window", "-t", w, "+".join(both))


def wanted(cfg):
    """({member: (window, session, number)} where the number isn't the one that "window" says, all windows by pane)"""
    form = "#{pane_id} #{window_id} #{session_id} #{window_index} #{window_active}"
    listed = (tmux(cfg, "list-panes", "-a", "-F", form) or "").splitlines()
    at = {p: (w, s, int(i), a) for p, w, s, i, a in map(str.split, listed)}
    want = {}
    for who, m in cfg["members"].items():
        if "window" in m:
            w, s, i, _ = at.get(m.get("pane"), (None, None, None, None))
            if i != m["window"]:
                want[who] = (w, s, m["window"])
    return want, at


def moves(cfg):
    """([(window, session, number)] to move, why it can't be done)"""
    (want, at), wrong = wanted(cfg), []
    goes, has = {w: n for w, s, n in want.values()}, {(s, i): w for w, s, i, a in at.values()}
    for who, (w, s, n) in want.items():
        name, other = cfg["members"][who]["name"], has.get((s, n))
        if not w:
            wrong.append(f"{name}: " + (cfg.get("lost", {}).get(who) or f"its pane {cfg['members'][who].get('pane')} isn't there"))
        elif goes[w] != n:
            wrong.append(f"{name}: it shares its window with another member, and they want two numbers")
        elif other and other not in goes:
            wrong.append(f"{name}: window {n} is taken by another window")
        elif [x for x in want if x != who and want[x][1:] == (s, n) and want[x][0] != w]:
            wrong.append(f"{name}: two members want window {n}")
    return sorted(set(want.values()), key=str), wrong


def move(cfg, todo):
    """Moves windows by their ids, first all to free numbers. The window that somebody looks at stays selected."""
    at = wanted(cfg)[1].values()
    looked_at = {s: w for w, s, i, a in at if a == "1"}
    free = max((i for w, s, i, a in at), default=0) + 1
    for n, (w, s, _) in enumerate(todo):
        tmux(cfg, "move-window", "-d", "-s", w, "-t", f"{s}:{free + n}")
    for w, s, n in todo:
        tmux(cfg, "move-window", "-d", "-s", w, "-t", f"{s}:{n}")
    for s in {s for w, s, n in todo}:
        tmux(cfg, "select-window", "-t", f"{s}:{looked_at[s]}")


def strip_dim(row):
    """Drops dim text (the hint) and SGR colour codes from one screen row, without mistaking 38/48/58 colour parameters for dim."""
    out, dim, pos = [], False, 0
    for m in re.finditer(r"\x1b\[([0-9;]*)m", row):
        if not dim:
            out.append(row[pos:m.start()])
        pos = m.end()
        codes = [int(x) if x else 0 for x in m.group(1).split(";")]
        i = 0
        while i < len(codes):
            c = codes[i]
            if c in (38, 48, 58) and i + 1 < len(codes):
                i += 5 if codes[i + 1] == 2 else 3 if codes[i + 1] == 5 else 2
                continue
            if c == 2:
                dim = True
            elif c in (0, 22):
                dim = False
            i += 1
    if not dim:
        out.append(row[pos:])
    return "".join(out)


def input_line(cfg, pane, prompt=PROMPT):
    """The text in the input line, without any white space. '' is empty. None: no input line is to be seen, for example
    in a dialog, or while somebody scrolls. What isn't understood counts as text."""
    where = tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{pane_in_mode}")
    screen = tmux(cfg, "capture-pane", "-p", "-e", "-t", pane)
    if not where or screen is None or where.split()[1] != "0":
        return None
    rows = [strip_dim(row) for row in screen.split("\n")]
    y = int(where.split()[0])
    top = next((n for n in range(min(y, len(rows)) - 1, -1, -1) if rows[n].startswith(RULE)), None)
    end = next((n for n in range(y + 1, len(rows)) if rows[n].startswith(RULE)), None)
    if top is None or end is None or not rows[top + 1].startswith(prompt):
        return None
    return "".join("".join(rows[top + 1:end])[len(prompt):].split())


def type_line(cfg, pane, text, before_enter=None, prompt=PROMPT):
    """Types the text and Enter into an empty input line. Returns why it didn't, or None. Enter comes only when
    exactly this text stands there. If somebody typed at the same moment, all of it stays there for them to see."""
    return InputLineGuard.type_safely(pane, text, lambda: input_line(cfg, pane, prompt),
                                      lambda *args: tmux(cfg, *args), before_enter)


_TIMER_RE = re.compile(
    r"(?:\[(\d{2}):(\d{2}):(\d{2})\]\s+)?((?:\d+\s*h\s*)?(?:\d+\s*m\s*)?(?:\d+\s*s\s*)?)timer\s+running\b",
    re.IGNORECASE,
)


def timer_reading(text, now):
    """None for an unreadable footer, otherwise (deadline, duration if no start time was shown)."""
    if not text:
        return None
    now = time.time() if now is None else now
    rows = [r.strip() for r in text.splitlines() if r.strip()]
    prompt_idx = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith((">", PROMPT))), None)
    if prompt_idx is None:
        return None
    for row in reversed(rows[prompt_idx + 1:]):
        m = _TIMER_RE.search(row)
        if not m:
            continue
        dur_text = m.group(4) or ""
        h = int(x.group(1)) if (x := re.search(r"(\d+)\s*h", dur_text, re.I)) else 0
        mn = int(x.group(1)) if (x := re.search(r"(\d+)\s*m", dur_text, re.I)) else 0
        sec = int(x.group(1)) if (x := re.search(r"(\d+)\s*s", dur_text, re.I)) else 0
        dur = h * 3600 + mn * 60 + sec
        if dur <= 0:
            continue
        if m.group(1) is not None:
            day = time.localtime(now)
            start = time.mktime((*day[:3], int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, -1))
            if start > now + 60:
                start -= 86400
            end = start + dur
            return (end if end > now else None), None
        return now + dur, dur
    return None, None


def parse_timer_line(text, now=None):
    """The estimated deadline of a running timer below the last prompt, if present."""
    reading = timer_reading(text, now)
    return reading and reading[0]


def screen_timer(cfg, pane, now=None, *, details=False):
    """The current deadline, or the full reading to distinguish absence from failed capture."""
    if not pane:
        return None
    text = tmux(cfg, "capture-pane", "-p", "-t", pane)
    return timer_reading(text, now) if details else parse_timer_line(text, now)


@contextmanager
def dashboard_title(tty):
    previous = None
    try:
        socket, pid, _ = os.environ.get("TMUX", "").rsplit(",", 2)
        pane = os.environ.get("TMUX_PANE", "")
        if not socket or not pid.isdigit() or not re.fullmatch(r"%[0-9]+", pane):
            raise ValueError
        command = ["tmux", "-N", "-S", socket]

        def run(*args):
            return subprocess.run(command + list(args), capture_output=True, text=True,
                                  timeout=2, check=True).stdout.removesuffix("\n")

        identity = pid + " " + os.ttyname(tty.fileno())
        if run("display-message", "-p", "-t", pane, "#{pid} #{pane_tty}") != identity:
            raise ValueError
        previous = run("display-message", "-p", "-t", pane, "#{pane_title}")
        run("select-pane", "-t", pane, "-T", "AEM")
    except (ValueError, OSError, subprocess.SubprocessError):
        previous = None
    try:
        yield
    finally:
        if previous is not None:
            try:
                if run("display-message", "-p", "-t", pane, "#{pid} #{pane_tty} #{pane_title}") == identity + " AEM":
                    run("select-pane", "-t", pane, "-T", previous.replace("#", "##"))
            except (OSError, subprocess.SubprocessError):
                pass
