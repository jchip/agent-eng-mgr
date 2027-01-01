"""Tmux window extensions and the legacy raw command entry point."""
from contextlib import contextmanager
import os
import re
import shlex
import subprocess

from domain.errors import No
from domain.values import PANE, PLAIN
from .guard import InputLineGuard
from .terminal_windows import composer_text, seats
from .tmux import Tmux


# The server compares the entire plan before running its queued moves.
_WINDOW = "#{window_index} #{window_id} #{window_active} #{window_linked_sessions} #{P:#{pane_id} };"
STATE = ("#{pid} #{start_time} #{session_id} #{session_grouped} #{base-index};"
         "#{W:" + _WINDOW + "," + _WINDOW + "}")


def _target(socket):
    path = os.path.expanduser(socket) if socket else ""
    return ["-S" if "/" in path else "-L", path] if path else []


def command(socket, *words):
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        result = subprocess.run(["tmux", *_target(socket), *words], capture_output=True, text=True, timeout=10, env=env)
    except FileNotFoundError:
        return None
    return result.stdout if result.returncode == 0 else None


class TmuxWindows(Tmux):
    def __init__(self, run, socket):
        super().__init__(socket)
        self._run = run

    def server(self):
        rows = self._run("list-panes", "-a", "-F", "#{pid} #{start_time}")
        words = (rows or "").partition("\n")[0].split()
        return words if len(words) == 2 and all(re.fullmatch(r"[0-9]+", v) for v in words) else None

    def client_activity(self):
        """Each client's last activity in epoch seconds, or None when unverified."""
        try:
            text = self._run("list-clients", "-F", "#{client_activity}")
            if text is not None:
                rows = text.splitlines()
                if all(re.fullmatch(r"[1-9][0-9]*", row) for row in rows):
                    return tuple(map(int, rows))
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        return None

    def seats(self):
        listed = self._run("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}") or ""
        return seats(words for line in listed.splitlines() if len(words := line.split()) == 2)

    def pane_ids(self):
        return (self._run("list-panes", "-a", "-F", "#{pane_id}") or "").split()

    def windows(self):
        form = "#{pane_id} #{window_id} #{session_id} #{window_index} #{window_active}"
        listed = (self._run("list-panes", "-a", "-F", form) or "").splitlines()
        return {p: (w, s, int(i), a) for p, w, s, i, a in map(str.split, listed)}

    def rename(self, window, members, *, pin=None):
        pin = self.server() if pin is None else pin
        if not (pin and re.fullmatch(r"@[0-9]+", window) and members
                and all(PANE.fullmatch(pane) and PLAIN.fullmatch(name) for pane, name in members)):
            return
        pid, born = pin
        server = f"#{{&&:#{{==:#{{pid}},{pid}}},#{{==:#{{start_time}},{born}}}}}"
        gate = f"#{{&&:{server},#{{==:#{{window_id}},{window}}}}}"
        for pane, _ in members:
            # Expand the pane loop in the same server command as the rename.
            exists = f"#{{P:#{{?#{{==:#{{pane_id}},{pane}}},1,}},#{{?#{{==:#{{pane_id}},{pane}}},1,}}}}"
            gate = f"#{{&&:{gate},#{{==:{exists},1}}}}"
        command = shlex.join(("rename-window", "-t", window, "+".join(name for _, name in members)))
        self._run("if-shell", "-F", "-t", members[0][0], gate, command)

    def move_issues(self, todo):
        return []

    def capture(self, pane, styled=False):
        if isinstance(pane, str) and PANE.fullmatch(pane):
            return self._run("capture-pane", "-p", *(("-e",) if styled else ()), "-t", pane)
        return None

    def location(self, pane):
        if not isinstance(pane, str) or not PANE.fullmatch(pane):
            return None
        text = self._run("display-message", "-p", "-t", pane,
                         "#{pane_dead} #{session_name}:#{window_index} #{window_name} #{pane_id}")
        if text and text.startswith("0 ") and text.rstrip().endswith(" " + pane):
            return text[2:]
        return None

    def input_line(self, pane, prompt):
        if not isinstance(pane, str) or not PANE.fullmatch(pane):
            return None
        where = self._run("display-message", "-p", "-t", pane, "#{cursor_y} #{pane_in_mode}")
        screen = self.capture(pane, styled=True)
        fields = (where or "").split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1] == "0":
            return composer_text(screen, int(fields[0]), prompt)
        return None

    def type_line(self, pane, text, before_enter, prompt, read):
        return InputLineGuard.type_safely(pane, text, read, self._run, before_enter)

    def dashboard_title(self, tty):
        return dashboard_title(tty, self.socket or "")

    def apply_order(self, pane, snapshot, after, owned, plan):
        text, _, rows = snapshot
        before = [row[1] for row in rows]
        active = next(row[1] for row in rows if row[2] == "1")
        self._apply_order(pane, text, plan(before, owned, active))

    def move(self, todo):
        """Moves windows by their ids, first all to free numbers. The window that somebody looks at stays selected."""
        at = self.windows().values()
        looked_at = {s: w for w, s, i, a in at if a == "1"}
        free = max((i for w, s, i, a in at), default=0) + 1
        for n, (w, s, _) in enumerate(todo):
            self._run("move-window", "-d", "-s", w, "-t", f"{s}:{free + n}")
        for w, s, n in todo:
            self._run("move-window", "-d", "-s", w, "-t", f"{s}:{n}")
        for s in {s for w, s, n in todo}:
            self._run("select-window", "-t", f"{s}:{looked_at[s]}")

    def read_order(self, pane):
        """(the text, base-index, [[number, window, active, sessions, pane...]]) of the session with this pane."""
        text = (self._run("display-message", "-p", "-t", pane, STATE) or "").strip("\n")
        head, *rows = [part.split() for part in text.split(";")[:-1]] or [[]]
        if len(head) != 5 or not any(pane in r[4:] for r in rows):
            raise No(f"the lead's pane {pane} isn't there")
        if head[3] != "0":
            raise No("the team's session is in a session group: another session shares its windows")
        return text, int(head[4]), rows


    def _apply_order(self, pane, text, todo):
        """All moves in one step of the tmux server, and only while everything is as it was planned."""
        words = [f"move-window -d {side} -s {w} -t {target}" for w, side, target in todo]
        words.append(f"move-window -r -t {pane}")               # closes the gaps, from base-index on
        same = "#{==:" + STATE + "," + text + "}"
        try:
            done = self._run("if-shell", "-F", "-t", pane, same, " ; ".join(words), "display-message -p changed")
        except subprocess.TimeoutExpired:
            done = None
        if done is None:
            moved = self.read_order(pane)[0] != text
            raise No("tmux refused a move. "
                     + ("They are not as they were" if moved else "Nothing was moved")
                     + ". team.json is unchanged. Run it again")
        if done.strip():
            raise No("the windows changed meanwhile. Nothing was moved, and team.json is unchanged. Run it again")


def steps(order, team, active):
    """[(window, -a or -b, target)]. The window that somebody looks at never moves, so it stays selected.
    The other windows keep their order after every single step."""
    order, others, out = list(order), [w for w in order if w not in team], []

    def put(w, side, target):
        n = order.index(target) + (1 if side == "-a" else -1)
        if n < 0 or order[n:n + 1] != [w]:
            order.remove(w)
            order.insert(order.index(target) + (side == "-a"), w)
            out.append((w, side, target))

    if active in team:
        for n in range(len(others) - 1, -1, -1):
            if order.index(others[n]) < order.index(active):
                put(others[n], *(("-b", others[n + 1]) if n + 1 < len(others) else ("-a", order[-1])))
        middle = team.index(active)
        for n in range(middle + 1, len(team)):
            put(team[n], "-a", team[n - 1])
        left = team[:middle + 1]
    else:
        left = [*team, others[0]]
    for n in range(len(left) - 2, -1, -1):
        put(left[n], "-b", left[n + 1])
    return out


@contextmanager
def dashboard_title(tty, configured_socket=None):
    previous = None
    try:
        socket, pid, _ = os.environ.get("TMUX", "").rsplit(",", 2)
        pane = os.environ.get("TMUX_PANE", "")
        if not socket or not pid.isdigit() or not re.fullmatch(r"%[0-9]+", pane):
            raise ValueError
        target = _target(configured_socket) if configured_socket is not None else ["-S", socket]
        command = ["tmux", "-N", *target]

        def run(*args):
            env = {k: v for k, v in os.environ.items() if k != "TMUX"}
            return subprocess.run(command + list(args), capture_output=True, text=True,
                                  timeout=2, check=True, env=env).stdout.removesuffix("\n")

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
