"""Terminal lifecycle operations used by team startup and resize."""
from functools import partial
import os
import re
import shlex

from domain.errors import No
from domain.terminal import selection
from domain.values import PANE, PLAIN
from . import shell
from .guard import InputLineGuard


COLUMNS = ("pid", "start_time", "session_id", "window_id", "pane_id", "pane_pid", "pane_dead", "session_name")
FORM = " ".join("#{" + key + "}" for key in COLUMNS)


def own_program(image):
    """Whether a pane process is still the terminal itself or its starter, not yet the program that it runs."""
    return os.path.basename(image) in ("env", "tmux", "zellij")


def lifecycle(cfg, window):
    kind, target = selection(cfg)
    if kind == "zellij":
        from .terminal_launch_zellij import ZellijLaunch
        return ZellijLaunch(target)
    return TmuxLaunch(cfg, window.tmux)


class TmuxLaunch:
    name = "tmux"
    can_remove_dead = True
    title = None

    def __init__(self, cfg, tmux):
        self.cfg = cfg
        self.run = partial(tmux, cfg)

    def initial(self, state, pin):
        return None

    def reserved(self, session):
        """The session name that only aem start may create here, or None."""
        return session

    def panes(self):
        listed = self.run("list-panes", "-a", "-F", FORM)
        return [line.split(" ", 7) for line in (listed or "").splitlines()]

    def hint(self):
        return os.environ.get("TMUX_PANE")

    def caller(self, pane):
        if pane is None and "TMUX" not in os.environ and self.hint() is None:
            return None
        parts = os.environ.get("TMUX", "").rsplit(",", 2)
        pane = (self.hint() or "") if pane is None else pane
        if len(parts) != 3 or not PANE.fullmatch(pane) or not os.path.isabs(parts[0]):
            raise No("incomplete tmux caller identity")
        socket, pid, number = parts
        meta = self.cfg["meta"]
        if "terminal" in meta:
            meta["terminal"].setdefault("socket", socket)
        else:
            meta.setdefault("tmux", socket)
        matches = [row for row in self.panes() if row[4] == pane]
        if len(matches) != 1 or matches[0][6] != "0" or matches[0][0] != pid or matches[0][2] != "$" + number:
            raise No("cannot verify tmux caller pane, server or session")
        actual = self.run("display-message", "-pt", pane, "#{socket_path}")
        if not actual or os.path.realpath(actual.strip()) != os.path.realpath(socket):
            raise No("tmux caller socket does not match the team server")
        listed = self.run("list-windows", "-t", matches[0][2], "-F",
                          "#{session_grouped} #{window_linked_sessions} #{window_id}")
        rows = (listed or "").splitlines()
        if not rows or len(set(rows)) != len(rows) or any(not r.startswith("0 1 @") for r in rows):
            raise No("tmux caller session has shared or ambiguous windows")
        return matches[0]

    def open(self, caller, spec, names):
        pin, name, title, repo = spec
        create = ["new-window", "-t", pin[2] + ":"] if pin else ["new-session", "-s", name]
        argv = [*create, "-d", "-P", "-F", FORM, "-n", title, "-c", repo, "-e", "ENG_MEMBER="]
        if caller:
            result = self._guarded(caller, argv, names)
        elif pin:
            anchor = next((row for row in self.panes() if row[:3] == pin and row[6] == "0" and row[7] == name), None)
            if anchor is None:
                raise No("cannot verify the team session before launch")
            result = self._change(anchor, shlex.join(argv))
        else:
            result = self.run(*argv)
        if not result:
            raise No(f"cannot start {title} in {name}, check tmux and session ownership")
        return result.rstrip("\n").split(" ", 7)

    def _identity_gate(self, row):
        if len(row) != len(COLUMNS):
            raise No("incomplete tmux target")
        gate = "1"
        for name, expected in zip(COLUMNS, row[:7]):
            empty_pid = name == "pane_pid" and expected == "" and row[6] == "1"
            if not empty_pid and not re.fullmatch(r"[$@%]?[0-9]+", expected):
                raise No("cannot verify the tmux target")
            gate = f"#{{&&:{gate},#{{==:#{{{name}}},{expected}}}}}"
        return gate

    def _change(self, row, command, gate=None):
        result = self.run("if-shell", "-F", "-t", row[4], gate or self._identity_gate(row), command,
                          "display-message -p refused")
        return None if result is None or result.strip() == "refused" else result

    def _guarded(self, caller, argv, names):
        shared = "#{&&:#{==:#{session_grouped},0},#{==:#{W:#{?#{==:#{window_linked_sessions},1},,1}},}}"
        gate = f"#{{&&:{self._identity_gate(caller)},{shared}}}"
        for name in sorted(names - {shell.LOOP}):
            if not PLAIN.fullmatch(name):
                raise No("invalid launch name")
            duplicates = f"#{{W:#{{?#{{==:#{{window_name}},{name}}},1,}}}}"
            gate = f"#{{&&:{gate},#{{==:{duplicates},}}}}"
        result = self._change(caller, shlex.join(argv), gate)
        if not result:
            raise No("tmux caller or target session changed before launch")
        return result

    def verify_shell(self, pane, repo, title=None):
        self.repo, self.title = repo, title
        if title and self.run("display-message", "-pt", pane, "#{window_name}") != title + "\n":
            raise No("shell window name changed")
        original = self.run("display-message", "-pt", pane, "#{pane_start_command}")
        if not original or original.strip() not in ("", *(s + " -il" for s in shell.SHELLS)):
            raise No("expected a normal shell window")
        if self.run("display-message", "-pt", pane, "#{pane_current_path}") != repo + "\n":
            raise No("cannot verify shell directory")

    def check_shell(self, row):
        if [r for r in self.panes() if r[3] == row[3]] != [row]:
            raise No("shell identity changed before launch")

    def prompt(self, row, parent, typed):
        self.check_shell(row)
        frame = shell.prompt(self.run, row, parent, typed)
        if frame and self.title:
            self.verify_shell(row[4], self.repo, self.title)
            frame[1].append(("window_name", self.title))
        if frame and not typed and frame[0].startswith(" ") and os.path.basename(parent["image"]) == "zsh":
            # A cursor-positioning escape can indent the prompt without ZLE counting those cells.
            if self.run("display-message", "-pt", row[4], "#{bracket_paste_flag}") != "1\n":
                raise No("cannot verify bracketed paste for an indented zsh prompt")
            frame[1].append(("bracket_paste_flag", "1"))
        return frame

    def submit(self, pane, line, fields, enter):
        return InputLineGuard.launch(pane, line, fields, self.run, enter=enter)

    def remove(self, pane, fields):
        return InputLineGuard.remove_shell(pane, fields, self.run)

    def legacy_exit(self, pane, keep, row):
        option = ["-t", pane, "remain-on-exit"]
        prior = self.run("show-options", "-pv", *option)
        original = self.run("display-message", "-pt", pane, "#{pane_start_command}")
        command = shlex.join(("set-option", "-p", *option, "on" if keep else "off"))
        if prior is None or not original or self._change(row, command) is None:
            raise No(f"cannot set exit behavior for {pane}")
        return original, ["-p", *option, prior.strip()] if prior.strip() else ["-pu", *option]

    def restore(self, pane, restore, row):
        if self._change(row, shlex.join(("set-option", *restore))) is None:
            raise No(f"cannot restore remain-on-exit for {pane}")

    def login(self, pane):
        return (self.run("display-message", "-pt", pane, "#{default-shell}") or "").strip()

    def respawn(self, pane, original, repo, login, row):
        if row[6] != "1" or self.run("display-message", "-pt", pane, "#{pane_start_command}") != original:
            raise No(f"cannot verify dead pane {pane}")
        command = shlex.join(("respawn-pane", "-t", pane, "-c", repo, "-e", "ENG_MEMBER=", login, "-il"))
        result = self._change(row, command + " ; " + shlex.join(("display-message", "-pt", pane, FORM)))
        if not result:
            raise No(f"cannot restart in {pane}")
        return result.rstrip("\n").split(" ", 7)

    def index(self, pane):
        return (self.run("display-message", "-pt", pane, "#{window_index}") or "?").strip()

    def base(self, pane):
        return int(self.run("display-message", "-p", "-t", pane, "#{base-index}") or 0)

    def resize_rows(self):
        form = "#{pane_id} #{pane_pid} #{pane_dead} #{session_id} #{window_id} #{window_index} #{window_name}"
        listed = self.run("list-panes", "-a", "-F", form) or ""
        return {pane: rest for pane, *rest in (row.split(" ", 6) for row in listed.splitlines())}

    def remove_dead(self, row):
        if row[6] != "1":
            return False
        return self._change(row, shlex.join(("kill-pane", "-t", row[4]))) is not None

    def titles(self, session):
        listed = self.run("list-panes", "-s", "-t", session, "-F", "#{pane_id}\t#{window_name}")
        if listed is None:
            raise No("cannot verify the target session's windows")
        return [line.partition("\t")[::2] for line in listed.splitlines()]

    def earlier(self, token):
        listed = self.run("list-panes", "-a", "-F", "#{pane_id}\t#{pane_start_command}")
        if listed is None:
            raise No("cannot verify earlier launch panes")
        field = "ENG_LAUNCH=" + token
        try:
            rows = (line.partition("\t") for line in listed.splitlines())
            return {pane for pane, _, cmd in rows if field in cmd and field in shlex.split(cmd)}
        except ValueError:
            raise No("cannot verify earlier launch commands") from None
