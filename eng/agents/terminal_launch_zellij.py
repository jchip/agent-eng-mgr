"""Launch into one new background tab of an existing Zellij session."""
import os
import re
import time
import uuid

from domain.errors import No
from domain.values import PANE, PLAIN
from . import shell, zellij
from .terminal_launch import COLUMNS


def _row(pane):
    return [pane[k] for k in COLUMNS]


def _shells(table, server):
    """A random positional argument identifies even a shell whose OS hides its environment."""
    found = {}
    for pid, (parent, _, _, tty, command) in table.items():
        if parent != server or command not in ("bash", "zsh") or tty in ("?", "??"):
            continue
        try:
            words = list(map(os.fsdecode, zellij._invocation(int(pid))[0]))
        except (OSError, ValueError):
            continue
        if (len(words) == 4 and words[0] in shell.SHELLS and words[1:3] == ["-is", "--"]
                and re.fullmatch("aem-[0-9a-f]{32}", words[3])):
            key = " ".join(words)
            found[key] = None if key in found else (pid, "/dev/" + tty)
    return found


class _Session(zellij.Zellij):
    """Include the shell token and directory in the native send recheck."""
    def _snapshot(self):
        rows = super()._snapshot()
        if not rows:
            return []
        try:
            raw = zellij._json_rows(self._action("list-panes", "--all", "--json"))
        except ValueError:
            return []
        terminals = [p for p in raw if p.get("is_plugin") is False]
        native = {"%" + zellij._number(p.get("id")): p for p in terminals}
        if len(native) != len(terminals) or native.keys() != {r["pane_id"] for r, _ in rows}:
            return []
        table = zellij._processes()
        server = rows[0][0]["pid"]
        if zellij._server(self.session, table) != [server, rows[0][0]["start_time"]]:
            return []
        roots = _shells(table, server)
        assigned = set()
        for row, _ in rows:
            item = native[row["pane_id"]]
            if row["window_id"] != "@" + zellij._number(item.get("tab_id")):
                return []
            command = item.get("terminal_command")
            if isinstance(command, str) and (root := roots.get(command)):
                marker = zellij._marker(root[0], self.session)
                if root in assigned or marker is not None and marker != int(row["pane_id"][1:]):
                    return []
                assigned.add(root)
                if row["pane_pid"] and (row["pane_pid"], row["pane_tty"]) != root:
                    return []
                row["pane_pid"], row["pane_tty"] = root
                if table[root[0]][2] == root[0]:
                    row["pane_current_command"] = table[root[0]][-1]
                row["shell_command"] = command
                row["cwd"] = item.get("pane_cwd")
        tabs = [r["window_id"] for r, _ in rows]
        return [(r, ok and tabs.count(r["window_id"]) == 1) for r, ok in rows]


class ZellijLaunch:
    name = "zellij"
    can_remove_dead = False
    title = None

    def __init__(self, session):
        self.client = _Session(session)

    def initial(self, state, pin):
        rows = self.panes()
        if (not rows or (pin and rows[0][:2] != pin)
                or state and (rows[0][:3] != state.get("session") or rows[0][7] != state.get("name"))):
            raise No("cannot verify the configured Zellij server and session")
        return rows[0]

    def reserved(self, session):
        return None

    def panes(self):
        return [_row(row) for row in self.client.panes()]

    def hint(self):
        number = os.environ.get("ZELLIJ_PANE_ID")
        return "%" + number if number is not None else None

    def caller(self, pane):
        name = os.environ.get("ZELLIJ_SESSION_NAME")
        if name is None and pane is None and self.hint() is None:
            return None
        pane = self.hint() if pane is None else pane
        if name != self.client.session or not pane or not PANE.fullmatch(pane):
            raise No("cannot verify Zellij caller session")
        matches = [r for r in self.panes() if r[4] == pane]
        if len(matches) != 1 or matches[0][6] != "0" or not matches[0][5].isdigit():
            raise No("cannot verify Zellij caller pane")
        return matches[0]

    def open(self, caller, spec, names):
        pin, _, title, repo = spec
        rows = self.client.panes()
        if (not rows or not any(r["window_active"] == "1" for r in rows)
                or (pin and _row(rows[0])[:3] != pin) or not PLAIN.fullmatch(title)
                or any(r["window_name"] in names for r in rows)
                or (caller and [_row(r) for r in rows if r["window_id"] == caller[3]] != [caller])):
            raise No("cannot verify Zellij caller or target session before launch")
        login = os.environ.get("SHELL", "/bin/bash")
        if login not in shell.SHELLS or not os.access(login, os.X_OK):
            raise No("cannot verify default shell")
        # -s reads from the terminal. The token after -- is data, never shell source.
        argv = [login, "-is", "--", "aem-" + uuid.uuid4().hex]
        result = self.client._action("new-tab", "--name", title, "--no-focus", "--cwd", repo,
                                     "--close-on-exit", "--", *argv)
        if not result or not result.strip().isdigit():
            raise No(f"cannot open {title}")
        tab = "@" + result.strip()
        if any(r["window_id"] == tab for r in rows):
            raise No("Zellij did not return a new tab")
        until = time.monotonic() + 6
        while time.monotonic() < until:
            group = [r for r in self.client.panes() if r["window_id"] == tab]
            if (len(group) == 1 and _row(group[0])[:3] == _row(rows[0])[:3] and group[0]["window_name"] == title
                    and group[0].get("shell_command") == " ".join(argv) and group[0]["pane_dead"] == "0"):
                return _row(group[0])
            time.sleep(.1)
        raise No("cannot verify the new shell tab")

    def verify_shell(self, pane, repo, title=None):
        self.repo, self.title = repo, title

    def check_shell(self, row):
        group = [(r, ok) for r, ok in self.client._snapshot() if r["window_id"] == row[3]]
        if len(group) != 1 or not group[0][1] or _row(group[0][0]) != row:
            raise No("cannot verify a single writable terminal")
        item = group[0][0]
        if not item.get("shell_command"):
            raise No("cannot verify the original shell")
        return item

    def prompt(self, row, parent, typed):
        item = self.check_shell(row)
        if self.title and item["window_name"] != self.title:
            raise No("shell tab name changed")
        if (item["pane_current_command"] != os.path.basename(parent["image"])
                or getattr(self, "repo", item["cwd"]) != item["cwd"] or not shell.editing(item["pane_tty"])
                or shell.foreground(parent["pid"], alone=True) != parent["pid"]):
            return None
        if not item["cursor_x"] or not item["cursor_y"] or not item["pane_width"]:
            return None
        x, width = int(item["cursor_x"]), int(item["pane_width"])
        screen = self.client._action("dump-screen", "--pane-id", "terminal_" + row[4][1:])
        if not screen or not width:
            return None
        text = screen.rstrip().split("\n")[-1]
        if typed:
            if x != len(typed) % width or text != typed:
                return None
        elif x != len(text) + 1 or not re.fullmatch(r"❯|[^❯%$#>]*[%$#>]", text):
            return None
        keys = (*COLUMNS, "pane_current_command", "pane_tty", "cursor_x", "cursor_y", "pane_width", "pane_height",
                "shell_command", "cwd")
        if self.title:
            keys += ("window_name",)
        return typed or text + " ", {k: item[k] for k in keys}

    def submit(self, pane, line, fields, enter):
        return type(line) is shell.LaunchLine and self.client.send(pane, None if enter else line, fields)

    def remove(self, pane, fields):
        found = self.client._snapshot()
        rows = [(row, ok) for row, ok in found if row["window_id"] == fields["window_id"]]
        if len(rows) != 1 or not rows[0][1] or rows[0][0]["pane_id"] != pane or not fields.items() <= rows[0][0].items():
            return False
        if self.client._action("close-pane", "--pane-id", "terminal_" + pane[1:]) is None:
            return False
        live = self.client.panes()
        return bool(live and _row(live[0])[:3] == [fields[k] for k in COLUMNS[:3]] and all(r["pane_id"] != pane for r in live))

    def legacy_exit(self, pane, keep, row=None):
        raise No("cannot end a Zellij process without a recorded shell")

    def login(self, pane):
        return None

    def index(self, pane):
        return next((r["window_index"] for r in self.client.panes() if r["pane_id"] == pane), "?")

    def base(self, pane):
        return 1

    def resize_rows(self):
        keys = ("pane_pid", "pane_dead", "session_id", "window_id", "window_index", "window_name")
        return {r["pane_id"]: [r[k] for k in keys] for r in self.client.panes()}

    def remove_dead(self, pane):
        raise No("cannot remove an unverified dead terminal")

    def titles(self, session):
        rows = [(r["pane_id"], r["window_name"]) for r in self.client.panes() if r["session_id"] == session]
        if not rows:
            raise No("cannot verify the target session's tabs")
        return rows

    def earlier(self, token):
        raise No("cannot recover an earlier Zellij launch without its shell record")
