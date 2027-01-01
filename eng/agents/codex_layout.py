"""Trust a Codex footer only in the layout that its own process declares."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple, Optional

from agents import codex, codex_input, codex_provider, terminal_read
from agents.claude_probe import process_started
from agents.codex_input import Footer, THREAD_ID
from agents.codex_startup import AGENTS_HINT, LOCAL_MODE
from domain.model_roles import MODEL_ID, blocked
from domain.values import ActionKind, FixedLine, SESSION_ID


LAUNCH_OPTIONS = ("-c", 'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]')
_FIELDS = {
    "model": re.compile(r"[^·]+"),
    "dir": re.compile(r"~|~?/[^·]*"),
    "branch": re.compile(rf"(?!{THREAD_ID}$)[\w./@-]+", re.IGNORECASE),
    "context": re.compile(r"Context ([0-9]|[1-9][0-9]|100)% left"),
    "thread": re.compile(THREAD_ID),
    "state": re.compile(r"[A-Z][A-Za-z ]*"),
}
# Codex omits these while it has no value for them.
_OPTIONAL = {"branch", "context", "thread"}
_ITEMS = {"model": "model", "model-name": "model", "model-with-reasoning": "model", "current-dir": "dir",
          "git-branch": "branch", "context-remaining": "context", "thread-id": "thread", "session-id": "thread",
          "run-state": "state", "status": "state"}
_ARRAY = r"\[([^\[\]]*)\][ \t]*(?:#.*)?$"
_NAME = r"(?:\"[\w-]+\"|'[\w-]+')"
_NAMES = re.compile(rf"\s*{_NAME}(?:\s*,\s*{_NAME})*\s*,?\s*")
_SCOPE = ("HOME", "CODEX_HOME", "CODEX_SQLITE_HOME")
_CONFIG_LIMIT = 1 << 20


class PlaceholderRedraw(codex_input.Refused):
    """The composer changed during the styled placeholder capture."""


class Layout(NamedTuple):
    fields: tuple
    resume_thread: Optional[str] = None  # Only for recognizing art-free startup.

    def read(self, tail):
        """Read the status row below the composer. Every shown field must stand in its declared place."""
        rows = [row.strip() for row in codex.below_composer(tail) if row.strip()]
        hint = [part.lower() for row in rows[1:] for part in row.split(" · ")]
        if not rows or hint not in ([], [codex._SHORTCUTS], [AGENTS_HINT, codex._SHORTCUTS]):
            return None
        left, *right = re.split(r" {2,}", rows[0], maxsplit=1)
        if right and right[0] != "Local" and not LOCAL_MODE.fullmatch(right[0]):
            return None
        shown = left.split(" · ")
        if shown[-1] == AGENTS_HINT:
            shown.pop()
        found = {}
        for field in self.fields:
            if shown and _FIELDS[field].fullmatch(shown[0]):
                found[field] = shown.pop(0)
            elif field not in _OPTIONAL:
                return None
        name = codex._MODEL.fullmatch(codex._EFFORT.sub("", found["model"].lower()))
        if shown or not name:
            return None
        if "thread" in found and "branch" in self.fields and "branch" not in found:
            start, end = sorted(self.fields.index(field) for field in ("branch", "thread"))
            # A lone UUID can fill either slot unless a visible field separates them.
            if not any(field in found for field in self.fields[start + 1:end]):
                return None
        context = _FIELDS["context"].fullmatch(found.get("context", ""))
        location = tuple(found[key] for key in ("dir", "branch") if key in found)
        return Footer(name[1], int(context[1]) if context else None, location, bool(hint), found.get("thread"),
                      found.get("state", "Ready") == "Ready")


def _layout(array):
    if not _NAMES.fullmatch(array):
        return None
    fields = tuple(_ITEMS.get(name) for name in re.findall(r"[\w-]+", array))
    known = None not in fields and len(set(fields)) == len(fields) and {"model", "thread"} <= set(fields)
    return Layout(fields) if known else None


def _configured(text):
    """Read tui.status_line from plain TOML. Python 3.9 has no TOML reader, so anything unusual counts as absent."""
    if '"""' in text or "'''" in text or "status_line_provider" in text:
        return None
    parts = re.split(r"(?m)^[ \t]*(\[\[?[^\[\]\n]+\]\]?)[ \t]*(?:#.*)?$", text)
    if re.search(r"(?m)^[ \t]*profile[ \t]*=", parts[0]):
        return None                 # a profile can select another status line
    tables = [(r"tui[ \t]*\.[ \t]*", parts[0])]
    tables += [("", body) for name, body in zip(parts[1::2], parts[2::2]) if name[1:-1].strip() == "tui"]
    found = [array for prefix, body in tables
             for array in re.findall(rf"(?m)^[ \t]*{prefix}status_line[ \t]*=[ \t]*{_ARRAY}", body)]
    return _layout(re.sub(r"#.*", "", found[0])) if len(found) == 1 else None


def _invocation(pid):
    if sys.platform == "darwin":
        return codex_input._mac_args(pid)
    if sys.platform.startswith("linux"):
        return (Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1],
                Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"))
    raise OSError("process arguments unavailable")


def _absolute(path):
    return os.path.isabs(path) and path.isprintable() and os.path.normpath(path) == path


def _launch_tail(args, scope, env):
    """Only the model and initial notices command emitted by the launcher may follow its override.
    A resume instead names its folder and one session, and carries no command."""
    resumed = args[:1] == ["resume"]
    if resumed:
        if len(args) < 4 or args[1] != "-C" or not _absolute(args[2]) or not SESSION_ID.fullmatch(args[-1]):
            return False
        args = args[3:-1]
    if args[:1] == ["--model"]:
        if len(args) < 2 or not MODEL_ID.fullmatch(args[1]) or blocked(args[1]):
            return False
        args = args[2:]
    if not args:
        return True
    if resumed or len(args) != 1 or len(scope["ENG_DIR"]) != 1 or scope["ENG_MEMBER"] not in ([], [""]):
        return False
    folder = scope["ENG_DIR"][0]
    if not _absolute(folder) or os.path.realpath(env.get("ENG_DIR", folder)) != folder:
        return False
    program = str(Path(__file__).resolve().parents[1] / "eng.py")
    try:
        return args[0] == FixedLine(ActionKind.WAKE_LEAD, args[0].rsplit(" ", 1)[-1], program=program, folder=folder)
    except ValueError:
        return False


def builtin(args):
    """Whether AEM's own footer provider leads these arguments. Any difference from the launcher's words counts as another one."""
    if len(args) < 6 or args[4] != "-c" or not args[5].startswith("tui.status_line_provider="):
        return False
    try:
        return args[:6] == codex_provider.builtin_overrides(json.loads(args[3].partition("=")[2])[2])
    except (ValueError, LookupError, TypeError, RecursionError):
        return False


def local(pid, env):
    """The arguments, launch scope and home of a local Codex that uses this user's home, or None."""
    argv, entries = _invocation(pid)
    if not argv:
        return None
    binary = os.fsdecode(argv[0])
    if not codex_input._NATIVE.fullmatch(os.path.basename(binary)) or ("/" in binary and not _absolute(binary)):
        return None
    scope = {key: [] for key in (*_SCOPE, "ENG_DIR", "ENG_MEMBER")}
    for entry in entries:
        name, sep, value = os.fsdecode(entry).partition("=")
        if sep and name in scope:
            scope[name].append(value)
    for key in _SCOPE:
        values, expected = scope[key], env.get(key)
        if values != ([] if expected is None else [expected]) or (expected is not None and not _absolute(expected)):
            return None
    home = env.get("CODEX_HOME") or (env.get("HOME") and os.path.join(env["HOME"], ".codex"))
    return (list(map(os.fsdecode, argv[1:])), scope, home) if home else None


def declared(pid, env):
    """The layout of a plain local Codex in this user's home, or None. Other arguments can change the layout."""
    found = local(pid, env)
    if not found:
        return None
    args, scope, home = found
    resume_thread = None
    ours = builtin(args)
    if ours:                        # its footer has the launch layout, so the launch options must follow
        args = args[6:]
    if ours or len(args) > 2:
        if tuple(args[:2]) != LAUNCH_OPTIONS or not _launch_tail(args[2:], scope, env):
            return None
        if args[2:3] == ["resume"]:
            resume_thread = args[-1]
        args = args[:2]
    if len(args) == 2 and args[0] in ("-c", "--config"):
        option = re.fullmatch(rf"\s*tui\.status_line\s*=\s*{_ARRAY}", args[1].rstrip())
        layout = _layout(option[1]) if option else None
        return layout._replace(resume_thread=resume_thread) if layout and resume_thread else layout
    if args:
        return None
    file = Path(home, "config.toml")
    if not file.is_file() or file.stat().st_size > _CONFIG_LIMIT:
        return None
    return _configured(file.read_text(encoding="utf-8"))


def verified_frame(frame, declaration):
    """Attach the declared layout when the row below the composer fits it. Most footers need no declaration."""
    tail = codex.separated(frame.rows, frame.y, frame.width)[frame.y + 1:]
    if not any(re.search(THREAD_ID, row) or "Ready" in row for row in tail):
        return frame
    try:
        layout = declaration()
    except (OSError, ValueError):
        return frame
    return frame._replace(layout=layout) if layout and layout.read(tail) else frame


def dim_placeholder(row, styled):
    """Prove the renderer's dim placeholder, distinct from identical user text."""
    parts = codex_input._SGR.split(styled)
    if row != codex_input._PLACEHOLDER or "".join(parts[::2]) != row or len(parts[0]) > 2:
        return False
    column, dim, reverse = len(parts[0]), False, False
    for state, text in zip(parts[1::2], parts[2::2]):
        for attr in codex_input._SGR_PARAMETER.findall(state or "0"):
            if attr in ("0", "2", "22"):
                dim = attr == "2"
            if attr in ("0", "7", "27"):
                reverse = attr == "7"
        end = column + len(text)
        if text and (reverse or (column < 1 and dim) or (end > 2 and not dim)):
            return False
        column = end
    return True


def captured_frame(screen, geometry, lead, declaration, recheck):
    """Read a plain capture, or return the frame and styled row on a placeholder recheck."""
    y, x, width, height = map(int, geometry)
    if recheck is None:
        screen, styled, _ = screen.rsplit("\n", 2)
        screen += "\n"
    frame = codex_input.Frame(tuple(screen.splitlines()), y, x, width, height, lead)
    frame = verified_frame(frame, declaration)
    if recheck is None:
        return frame, styled
    if frame.layout and frame._empty_composer() and frame.rows[y] == codex_input._PLACEHOLDER:
        current, styled = recheck(y)
        if current != frame:
            raise PlaceholderRedraw("Codex composer changed before the placeholder could be verified", 2)
        return frame._replace(native_placeholder=dim_placeholder(frame.rows[y], styled))
    return frame


def native_prompt(tmux, cfg, pane, text):
    """(y, x) of the one placeholder prompt that a styled capture proves, for a pane that reports no cursor. Else None."""
    if not text:
        return None
    rows = [row.rstrip(" \r") for row in text.rstrip(" \r\n").split("\n")]
    candidates = [i for i in range(len(rows))
                  if (p := codex._prompt(rows, i)) is not None and p[2] == "›" and p[3] == codex._PLACEHOLDER]
    if len(candidates) != 1:
        return None
    y = candidates[0]
    prompt = codex._prompt(rows, y)
    styled = terminal_read.capture(tmux, cfg, pane, styled=True)
    if not styled or codex_input._SGR.sub("", terminal_read.without_links(styled)).rstrip() != text.rstrip():
        return None
    styled_rows = styled.split("\n")
    if y >= len(styled_rows) or not dim_placeholder(rows[y], styled_rows[y].rstrip(" \r")):
        return None
    return y, prompt[1]


def observed_frame(tmux, cfg, pane, text, y, x, width):
    """The verified frame of the foreground Codex in this pane, or None. The capture must not have changed since."""
    rows = tuple(row.rstrip(" \r") for row in text.rstrip(" \r\n").split("\n"))
    if not any(re.search(THREAD_ID, row) or "Ready" in row for row in rows[y + 1:]):
        return None
    try:
        root, tty = terminal_read.pane_process(tmux, cfg, pane)
        table = codex_input.process_table(
            lambda *words: subprocess.run(words, capture_output=True, text=True, check=True, timeout=10).stdout)
        found = codex_input.foreground(int(root), tty.replace("/dev/", "", 1), table)
        birth = found and process_started(found[0])
        frame = found and verified_frame(codex_input.Frame(rows, y, x, width, 0), lambda: declared(found[0], os.environ))
        styled = frame and frame.layout and terminal_read.capture(tmux, cfg, pane, styled=True)
    except (AttributeError, OSError, ValueError, subprocess.SubprocessError):
        return None
    if not styled or codex_input._SGR.sub("", terminal_read.without_links(styled)).rstrip() != text.rstrip():
        return None
    if birth and process_started(found[0]) != birth:
        return None
    process = [found[0], birth] if birth else None
    return frame._replace(process=process, native_placeholder=dim_placeholder(rows[y], styled.split("\n")[y].rstrip(" \r")))
