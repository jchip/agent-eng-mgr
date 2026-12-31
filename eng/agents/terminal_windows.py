"""Window operations selected from the team's terminal settings."""
from functools import partial
import re
import subprocess
import sys

from domain.terminal import selection
from domain.values import PANE
from . import terminal


RULE, PROMPT = "─" * 10, "❯"


def operations(cfg, tmux):
    adapter, target = selection(cfg)
    if adapter == "tmux":
        from .terminal_windows_tmux import TmuxWindows
        return TmuxWindows(partial(tmux, cfg), target)
    from .terminal_windows_zellij import ZellijWindows
    return ZellijWindows(terminal.backend(cfg))


def name(cfg):
    return selection(cfg)[0]


def order_steps(order, team, active):
    from .terminal_windows_tmux import steps
    return steps(order, team, active)


def legacy_title(tty, socket=None):
    """The title for a team without a terminal setting."""
    from .terminal_windows_tmux import dashboard_title
    return dashboard_title(tty, socket)


def legacy_command(cfg, *words):
    """Raw words for the one terminal that takes them. None for any other."""
    adapter, target = selection(cfg)
    if adapter == "tmux":
        from .terminal_windows_tmux import command
        return command(target, *words)
    return None


tmux_compat = legacy_command


def dashboard_title(cfg, tty, legacy):
    if "terminal" not in cfg.get("meta", {}):
        return legacy(tty)
    return operations(cfg, tmux_compat).dashboard_title(tty)


def seats(pairs):
    panes = {pid: pane for pane, pid in pairs
             if PANE.fullmatch(pane) and re.fullmatch(r"[1-9][0-9]*", pid)}
    # On macOS the device number avoids a terminal name lookup for each process.
    terminal = "tdev" if sys.platform == "darwin" else "tty"
    ps = subprocess.run(["ps", "-axo", f"pid=,ppid=,{terminal}="],
                        capture_output=True, text=True, timeout=10, check=True).stdout
    processes = {pid: (parent, tty) for pid, parent, tty in map(str.split, ps.splitlines())}

    def seat(pid, *, same_terminal=False):
        pid, steps = str(pid), 0
        tty = processes.get(pid, (None, None))[1]
        while pid in processes and steps < 50:
            parent, current = processes[pid]
            if same_terminal and (tty in ("?", "??") or current != tty):
                break
            if pid in panes:
                return panes[pid], steps
            pid, steps = parent, steps + 1
        return None, 0
    return seat


def carriers(seat):
    """{pane: ids} of the programs on the pane's terminal that carry ENG_MEMBER=<id>.
    macOS: ps -E puts a program's variables behind its command.
    The plain ps gives the command alone, so that a command that only names the variable doesn't count. ps hides the
    variables of Apple's own programs, such as the shell, but the member's tool below it shows them.
    Both look at all processes: on macOS a list of IDs takes ps several times longer."""
    def ps(*what):
        r = subprocess.run(["ps", "-ww", *what, "-o", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=10)
        return dict(row.split(None, 1) for row in r.stdout.splitlines() if len(row.split(None, 1)) == 2)
    full = {pid: row for pid, row in ps("-ax", "-E").items() if "ENG_MEMBER=" in row}
    bare, out = ps("-ax") if full else {}, {}
    for pid, row in full.items():
        pane = seat(pid, same_terminal=True)[0]
        if pane and pid in bare and row.startswith(bare[pid].rstrip()):
            for who in re.findall(r"(?<!\S)ENG_MEMBER=(\S+)", row[len(bare[pid].rstrip()):]):
                out.setdefault(pane, set()).add(who)
    return out



def supervisor_pid(token):
    ps = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, errors="replace",
                        timeout=10, check=True).stdout
    pids = [row.split()[0] for row in ps.splitlines() if " _supervisor " in row and f" {token} " in row]
    return pids[0] if len(pids) == 1 else None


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



def composer_text(screen, y, prompt):
    if screen is None:
        return None
    rows = [strip_dim(row) for row in screen.split("\n")]
    top = next((n for n in range(min(y, len(rows)) - 1, -1, -1) if rows[n].startswith(RULE)), None)
    end = next((n for n in range(y + 1, len(rows)) if rows[n].startswith(RULE)), None)
    if top is None or end is None or not rows[top + 1].startswith(prompt):
        return None
    return "".join("".join(rows[top + 1:end])[len(prompt):].split())
