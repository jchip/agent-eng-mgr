"""The members' tmux windows: whose window a program runs in, what stands in the input line, and typing one line."""
import os, re, subprocess, time

RULE, PROMPT = "─", "❯"        # Claude Code draws its input line between two rules, behind this prompt


def tmux(cfg, *words):
    """The output of one tmux command on the team's own server, or None. $TMUX doesn't count: it names the server of
    the window that eng runs in."""
    server = os.path.expanduser(cfg["meta"].get("tmux", ""))
    where = ["-S" if "/" in server else "-L", server] if server else []
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        r = subprocess.run(["tmux", *where, *words], capture_output=True, text=True, timeout=10, env=env)
    except FileNotFoundError:
        return None
    return r.stdout if r.returncode == 0 else None


def seats(cfg):
    """Finds the window of a program: seat(pid) is (pane, steps up to the pane's first program) or (None, 0).
    Pane numbers of two servers can be the same, a program's parents can't."""
    panes = dict(line.split()[::-1] for line in (tmux(cfg, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}") or "").splitlines())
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


def input_line(cfg, pane):
    """The text in the input line, without any white space. '' is empty. None: no input line is to be seen, for example
    in a dialog, or while somebody scrolls. What isn't understood counts as text."""
    where = tmux(cfg, "display-message", "-p", "-t", pane, "#{cursor_y} #{pane_in_mode}")
    screen = tmux(cfg, "capture-pane", "-p", "-e", "-t", pane)
    if not where or screen is None or where.split()[1] != "0":
        return None
    rows = [re.sub(r"\x1b\[2m.*?(\x1b\[0m|$)", "", row) for row in screen.split("\n")]        # dim: only a hint
    rows = [re.sub(r"\x1b\[[0-9;]*m", "", row) for row in rows]
    y = int(where.split()[0])
    top = next((n for n in range(min(y, len(rows)) - 1, -1, -1) if rows[n].startswith(RULE)), None)
    end = next((n for n in range(y + 1, len(rows)) if rows[n].startswith(RULE)), None)
    if top is None or end is None or not rows[top + 1].startswith(PROMPT):
        return None
    return "".join("".join(rows[top + 1:end])[len(PROMPT):].split())


def type_line(cfg, pane, text):
    """Types the text and Enter into an empty input line. Returns why it didn't, or None. Enter comes only when
    exactly this text stands there. If somebody typed at the same moment, all of it stays there for them to see."""
    before = input_line(cfg, pane)
    if before is None:
        return "no input line is to be seen"
    if before:
        return "a text stands in its input line"
    tmux(cfg, "send-keys", "-t", pane, "-l", "--", text)
    for _ in range(30):
        time.sleep(0.1)
        if input_line(cfg, pane) == "".join(text.split()):
            tmux(cfg, "send-keys", "-t", pane, "Enter")
            return None
    return "the typed line doesn't stand there as it should"
