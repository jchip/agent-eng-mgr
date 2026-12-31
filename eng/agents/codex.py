"""Read the live Codex composer and status from a plain tmux capture."""

from itertools import product
import re
import subprocess

from agents.codex_startup import without_art
from domain.model_roles import BLOCKED
from domain.pane_wait import COMMAND, TEXT
from domain.values import FixedLine


_PROMPT = re.compile(r"( {0,2})([›»!])(?: (.*))?")
_CHOICE = re.compile(r" *(› +)?[1-9][0-9]*\. (?:yes|no)[, .]", re.I)
_NUMBERED = re.compile(r"[1-9][0-9]*\. ")
_CONFIRM = re.compile(r"press enter to confirm or esc to cancel(?: or \S+ to open thread)?", re.I)
_INTERRUPT = r" \([0-9]+[hms](?: [0-9]+[hms])* [•·] esc to interrupt\)"
_RUNNING = re.compile(r".+" + _INTERRUPT + r"(?: · .*)?", re.I)
_COMPACTING = re.compile(r"• Compacting context" + _INTERRUPT)
_TIP = re.compile(r" +└ Tip: .+")
_TERMINAL_DETAIL = re.compile(r" {2}└ (?!Tip: ).+")
_TERMINAL_STATUS = re.compile(r".+ · [0-9]+ background terminals? running(?: · /ps to view · /stop to close)?")
_MODEL = re.compile(rf"(?:model: )?(gpt-[0-9]+(?:\.[0-9]+)?(?:-[a-z0-9]+)*(?: [a-z][a-z0-9-]*)?|gpt-reserve|{BLOCKED})")
_EFFORT = re.compile(r"(?: (?:none|minimal|low|medium|high|xhigh|max|ultra|fast|flex|priority))+$")
_CONTEXT = re.compile(r"(?:context ([0-9]{1,3})% left|([0-9]{1,3})% context left)")
_FIELDS = re.compile(r" +[·•|] +| {2,}")
_SHORTCUTS = "? for shortcuts"
_WARNING = r"⚠ (?:1 warning|(?:[2-9]|[1-9][0-9]+) warnings) · f2 to view"
_WARNINGS = re.compile(r"( *(?:← for agents · )?\? for shortcuts) {2,}(" + _WARNING + ")")
_PLACEHOLDER = "Ask Codex to do anything"
_BUSY_HINTS = {"esc to interrupt", "tab to queue message"}
_PANE_FIELDS = "#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_width} #{history_size}"
_TIPS_INTRO = "To get started, describe a task or try one of these commands:"
_TIPS_CMDS = ("/init", "/status", "/permissions", "/model", "/review")


def separated(rows, cursor_y, width):
    """The rows with the full-width rules around the composer as blank separators. Only an exact pair with a footer
    below counts. Every other row, a draft too, keeps its text and place."""
    rows, rule = list(rows), "─" * (width or 0)
    prompt = _prompt(rows, cursor_y) if rule and 0 <= cursor_y < len(rows) else None
    if prompt and prompt[0] and rows[prompt[0] - 1] == rule and rule in rows[cursor_y + 1:]:
        below = rows.index(rule, cursor_y + 1)
        if any(rows[below + 1:]):
            rows[prompt[0] - 1] = rows[below] = ""
    return rows


def tips_welcome(rows):
    """True when rows (above the composer/rule) match the 0.180.0 first-launch tips layout."""
    if not rows or rows[-1] != "":
        return False
    header = [r.strip() for r in rows if r.strip()]
    return (len(header) == 8 and header[0].startswith(">_ ")
            and (header[1] == "~" or header[1].startswith(("~/", "/")))
            and header[2] == _TIPS_INTRO
            and all(re.fullmatch(rf"{re.escape(cmd)}\s+\S.*", line) for cmd, line in zip(_TIPS_CMDS, header[3:])))


def below_composer(rows):
    """Drop trailing blank rows and the passive warning count beside a final shortcuts row."""
    rows = list(rows)
    while rows and not rows[-1]:
        rows.pop()
    if rows and (match := _WARNINGS.fullmatch(rows[-1])):
        rows[-1] = match[1]
    return rows


def warning_echo(previous, current, line, end_x):
    """A fixed paste may hide only the shortcuts beside an idle warning."""
    if type(line) is not FixedLine or line.startswith("/") or not (idle := previous.idle()):
        return False
    if previous.layout and not (idle.thread_id and idle.ready and "state" in previous.layout.fields):
        return False
    rows = list(previous.rows)
    last = len(rows) - 1
    while not rows[last]:
        last -= 1
    warning = _WARNINGS.fullmatch(rows[last])
    if not warning or warning[1].lstrip(" ") == _SHORTCUTS:
        return False
    rows[previous.y] = "› " + line
    rows[last] = " " * warning.start(2) + warning[2]
    return current == previous._replace(rows=tuple(rows), x=end_x, native_placeholder=False)


def _footer(rows, input_x):
    """Read recognized fields from the bottom up, stopping at the composer."""
    start = len(rows)
    hints, models, efforts, percents = set(), set(), set(), set()
    # The composer allocates up to four visible rows for status and hints.
    for y in range(start - 1, max(0, start - 5), -1):
        if not rows[y] or _PROMPT.fullmatch(rows[y]):
            break
        fields = _FIELDS.split(rows[y].strip().lower())
        row_hints = set(fields) & (_BUSY_HINTS | {_SHORTCUTS})
        row_models, row_percents = set(), set()
        for field in fields:
            model = _EFFORT.sub("", field)
            if match := _MODEL.fullmatch(model):
                row_models.add(match[1].replace(" ", "-"))
                levels = set(field[len(model):].split()) - {"fast", "flex", "priority"}
                efforts.update(levels or {None})
            if match := _CONTEXT.fullmatch(field):
                percent = int(match[1] or match[2])
                if percent <= 100:
                    row_percents.add(percent)
        if not (row_hints or row_models or row_percents):
            break
        start = y
        hints.update(row_hints)
        models.update(row_models)
        percents.update(row_percents)
    # An indented row directly after the input can be a wrapped draft.
    if start < len(rows) and rows[start - 1] and rows[start].startswith(" " * input_x):
        return len(rows), set(), {}
    result = {}
    if len(models) == 1:
        result["model"] = next(iter(models))
        if len(efforts) == 1 and None not in efforts:
            result["effort"] = next(iter(efforts))
    if len(percents) == 1:
        result["context_left"] = next(iter(percents))
    return start, hints, result


def _prompt(rows, cursor_y):
    for y in range(cursor_y, -1, -1):
        row = rows[y]
        if (match := _PROMPT.fullmatch(row)) and not _CHOICE.match(row):
            return y, len(match[1]) + 2, match[2], match[3]
        if row and not row.startswith("  "):
            break
    return None


def _running_above(rows, prompt_y, empty):
    for y in range(prompt_y - 1, max(-1, prompt_y - 4), -1):
        row = rows[y]
        if row:
            if y > 0 and _TIP.fullmatch(row):
                y -= 1
                row = rows[y]
            if y > 0 and _TERMINAL_DETAIL.fullmatch(row):
                status = rows[y - 1].strip()
                if empty and row == "  └ Making room to continue." and _COMPACTING.fullmatch(status):
                    return True
                return bool(_TERMINAL_STATUS.fullmatch(status) and _RUNNING.fullmatch(status))
            return _RUNNING.fullmatch(row.strip()) is not None
    return False


def _draft_kind(marker, rows):
    """Tell a complete fixed Run line, maybe wrapped, from other text. A numbered row can be a menu."""
    rows = [row.strip() for row in rows]
    if any(_NUMBERED.match(row) for row in rows) or rows == [_PLACEHOLDER]:
        return {}
    if marker != "!" and len(rows) <= 4:
        for gaps in product((" ", ""), repeat=len(rows) - 1):      # a wrap can fall on a space or inside a path
            line = FixedLine.unlabelled("".join(part for pair in zip(rows, (*gaps, "")) for part in pair))
            if line.startswith("Run: ") and FixedLine.is_fixed(line):
                return {"draft": COMMAND}
    return {"draft": TEXT}


def observe(text, cursor_y, cursor_x, in_mode, *, width=None):
    """Classify one capture using zero-based cursor coordinates. None means no pane."""
    if text is None:
        return {"state": "gone"}
    if in_mode or min(cursor_y, cursor_x) < 0:
        return {"state": "unreadable"}
    rows = [row.rstrip(" \r") for row in text.rstrip(" \r\n").split("\n")]
    if _CONFIRM.fullmatch(rows[-1].strip()):
        choices = [m for row in rows[-8:-1] if (m := _CHOICE.match(row))]
        if len(choices) >= 2 and any(m[1] for m in choices):
            return {"state": "waiting"}
        return {"state": "unreadable"}
    rows = separated(rows, cursor_y, width)
    if cursor_y >= len(rows) or (prompt := _prompt(rows, cursor_y)) is None:
        return {"state": "unreadable"}
    y, input_x, marker, input_text = prompt
    if cursor_x < input_x:
        return {"state": "unreadable"}

    footer, hints, result = _footer(rows, input_x)
    if cursor_y >= footer:
        return {"state": "unreadable"}
    draft = rows[y + 1:footer]
    if footer < len(rows) and draft and not draft[-1]:
        draft.pop()
    if any(row and not row.startswith(" " * input_x) for row in draft):
        return {"state": "unreadable"}
    placeholder = input_text == _PLACEHOLDER and _SHORTCUTS in hints
    has_draft = marker == "!" or draft or cursor_x > input_x or (input_text and not placeholder)
    busy = hints & _BUSY_HINTS or _running_above(rows, y, not has_draft)
    # The built-in hint can sit above a blank separator and an unrecognized custom footer.
    hint_only = (marker != "!" and cursor_y == y and cursor_x == input_x and input_text == _PLACEHOLDER
                 and (not draft or (footer == len(rows) and not draft[0])))
    if busy and (not has_draft or hint_only):
        result["state"] = "busy"
    elif has_draft:
        if result or hints:                 # without a known footer this may be a menu
            result.update(_draft_kind(marker, [input_text or "", *draft]))
        result["state"] = "waiting"
    elif result or _SHORTCUTS in hints:
        result["state"] = "idle"
    else:
        result["state"] = "unreadable"
    return result


def _history_message(rows, i):
    row = rows[i]
    if row.startswith("› ") and not _CHOICE.match(row):
        return FixedLine.unlabelled(row[2:])
    return None


def _history_start(rows, width):
    first = next((row.strip() for row in rows if row.strip()), "")
    if not first.startswith((">_ ", "╭")):
        return None
    for end, row in enumerate(rows, 1):
        modern = row.strip().lower() == "local  ⌃x b cycle"
        boxed = first.startswith("╭") and row.strip().startswith("╰")
        header = rows[:end]
        if (modern or boxed) and any(line.strip(" │").startswith(">_ ") for line in header):
            return end if _startup_header(header, width) else None
    return None


def _identity(frame, state):
    """The thread and run state from a footer whose layout the foreground process declares."""
    footer = frame and frame.footer()
    if not footer:
        return {}
    if frame.idle():
        state = "idle"
    elif state == "idle" and not footer.ready:
        state = "busy"
    return {"state": state, **({"session": footer.thread_id} if footer.thread_id else {})}


def _clean_composer(rows, y, x):
    if y >= len(rows) or (prompt := _prompt(rows, y)) is None:
        return False
    _, input_x, marker, input_text = prompt
    footer, hints, _ = _footer(rows, input_x)
    if hints & _BUSY_HINTS:
        return False
    draft = rows[y + 1:footer]
    if footer < len(rows) and draft and not draft[-1]:
        draft.pop()
    return marker != "!" and not draft and x == input_x and (not input_text or input_text == _PLACEHOLDER)


def _hook_activity(tmux, cfg, pane, folder, text, y, x, where, width):
    from agents import codex_hook

    rows = separated([row.rstrip(" \r") for row in text.rstrip(" \r\n").split("\n")], y, width)
    if any(_CONFIRM.search(row) or _CHOICE.match(row) for row in rows[y:]):
        return {}
    # An unanswered prompt on the screen may already be newer than the saved Stop.
    last = next((row for row in reversed(rows[:y]) if row and not row.startswith("  ")), "")
    allow_stop = _clean_composer(rows, y, x) and _history_message([last], 0) is None

    def same_screen():
        return (tmux(cfg, "display-message", "-p", "-t", pane, _PANE_FIELDS) == where
                and tmux(cfg, "capture-pane", "-p", "-t", pane) == text)

    return codex_hook.observed(tmux, cfg, pane, folder, "\n".join(rows[y + 1:]), allow_stop=allow_stop, same_screen=same_screen)


def codex_state(tmux, /, cfg, pane, *, observe_frame, activity=None, metrics=None, folder=None):
    """Read the marked pane on this team's server. Never infer tokens or quota from a percentage."""
    if not pane:
        return dict(state="gone")
    try:
        where = tmux(cfg, "display-message", "-p", "-t", pane, _PANE_FIELDS)
        if not where:
            return dict(state="gone")
        y, x, mode, dead, *size = map(int, where.split())
        if dead:
            return dict(state="gone")
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        seen = observe(text, y, x, mode, width=size[0])
        if seen["state"] in ("idle", "busy", "waiting"):
            frame = observe_frame(tmux, cfg, pane, text, y, x, size[0])
            seen.update(_identity(frame, seen["state"]))
            if seen["state"] != "waiting":
                seen.pop("draft", None)
        if activity and seen["state"] in ("idle", "busy", "waiting"):
            rows = separated([row.rstrip(" \r") for row in text.rstrip(" \r\n").split("\n")], y, size[0])
            if not _CONFIRM.fullmatch(rows[-1].strip()) and (prompt := _prompt(rows, y)):
                history = rows[:prompt[0]]
                start = _history_start(history, size[0]) if seen["state"] == "idle" and size[1:] == [0] else None
                seen.update(activity(tmux, cfg, pane, text, history, start, _history_message, {"1", "2"}))
        screen_state = seen["state"]
        metrics_added = metrics(tmux, cfg, pane, seen, "\n".join(text.split("\n")[y + 1:])) if metrics else {}
        if metrics_added:
            seen.update(metrics_added)
            seen = {key: item for key, item in seen.items() if item is not None}
        if (folder and screen_state in ("idle", "busy") and seen["state"] in ("idle", "busy")
                and not (mode or seen.get("session") or metrics_added or seen.get("draft") or seen.get("dialog"))):
            seen.update(_hook_activity(tmux, cfg, pane, folder, text, y, x, where, size[0]))
        return seen
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def codex_empty(screen, width=None):
    """Recognize the blank composer and its standard startup box, not a token estimate."""
    rows = screen.splitlines()
    prompt = next((i for i in range(len(rows) - 1, -1, -1)
                   if rows[i].strip() in ("›", "› Ask Codex to do anything")), None)
    if prompt is None:
        return False
    return _startup_header(separated(rows, prompt, width)[:prompt], width)


def _startup_header(rows, width):
    prefix = without_art(rows, width)
    if prefix is None:
        return False
    header = [item for row in prefix if (item := row.strip(" ╭╮╰╯│─"))]
    if not header:
        return True
    if not header[0].startswith(">_ "):
        return False
    old = all(row.lower().startswith(("model:", "directory:")) for row in header[1:])
    new = (len(header) == 3 and (header[1] == "~" or header[1].startswith(("~/", "/")))
           and header[2].lower() == "local  ⌃x b cycle")
    return old or new or tips_welcome(prefix)
