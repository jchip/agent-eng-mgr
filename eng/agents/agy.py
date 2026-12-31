"""Read the current agy composer and footer from a plain tmux capture."""

import os
import re
import subprocess
from unicodedata import category, east_asian_width

from agents.agy_hint import AUTO_PROMPT, auto_hint
from agents.agy_status import _AD, _AUTO_PREFIX, _CUSTOM_LABEL, _PERCENT, _custom_status, _model_status
from domain.assistants import PROFILES


_INTERRUPT = "esc to interrupt"
_CONFIRM = "press enter to confirm or esc to cancel"
_FOOTER = re.compile(r"\s*(\? for shortcuts|esc to interrupt)\s{2,}(\S.*)", re.I)
_CANCEL_FOOTER = re.compile(r"esc to cancel\s{2,}(\S.*)", re.I)
_NEEDS_YOU = re.compile(r"(auto · .+) · ⚑ [1-9]\d* needs you · alt\+\[ agents")
_COMMAND_HINT = "↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"
_PERMISSION = re.compile(r"\s*Requesting permission for:\s*(.*)", re.I)
_CHOICE = re.compile(r"(>\s+)?([1-4])\.\s+(.+)")
_TOOL = re.compile(r"(?:^|[|│·]\s*|\s{2,})(?:(?i:status|state):\s*)?(?:TOOL|\[TOOL\])(?=$|\s*[|│·]|\s{2,})")
_QUESTION = re.compile(r"Question [1-9]\d*/[1-9]\d*:\s*\S.*", re.I)
_OPTION = re.compile(r"[>❯›]?\s*([1-9]\d*\.\s+.+)")
_CONTROLS = re.compile(r"[↑↓/ ]*(?:to )?navigate[, ·]+enter (?:to )?select[, ·]+esc (?:to )?skip", re.I)
_MOVE = r"↑|↓|\barrows?\b|\bnavigate\b"
_MENU_KEY = r"\benter\b|↵|⏎|\btab\s+amend\b|\bctrl\+g\s+edit/expand\s+command\b"
_NAVIGATION = re.compile(rf"{_MOVE}|{_MENU_KEY}|\besc\b", re.I)
_ACTIVE = re.compile(r"(?:press )?esc to interrupt|.+ \((?:[^)]* )?esc to interrupt\)", re.I)
_RULE = re.compile(r"─+")
_DIVIDER = re.compile(rf"─+(?: *ctx {_PERCENT} *─*)?", re.I)
_PROMPT = re.compile(r">(?: .*)?")
_POSITION = ("#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_current_command}\t#{history_size}")
_SURVEY = "How is the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"


def _status(footer):
    match = _FOOTER.fullmatch(footer)
    if match and (result := _model_status(match[2])):
        return match[1].casefold(), result
    return None


def active_survey(footer):
    return len(footer) == 2 and footer[1] == _SURVEY


def screen_rows(text):
    rows = [row.rstrip("\r") for row in text.split("\n")]
    while rows and not rows[-1].strip():
        rows.pop()
    return rows


def _command_block(rows, start, inline, command):
    rule = start - 1
    if rule >= 0 and not rows[rule].strip():
        rule -= 1
    if rule > 0 and _RULE.fullmatch(rows[rule].strip()) and rows[rule - 1].strip() != "Command":
        return False
    # A word may wrap to column zero only if it and its separator would not fit.
    width = cells(rows[-1])
    previous, ended = 0, False
    for i, row in enumerate([rows[start], *command]):
        line = row.strip() if i else inline
        if not line:
            ended = bool(previous)
            continue
        size = cells(row)
        if (ended or size > width
                or (previous and not row.startswith(" ") and previous + 1 + cells(line.split(maxsplit=1)[0]) <= width)
                or line.casefold() in ("interrupted", _CONFIRM)
                or _PROMPT.fullmatch(line) or _DIVIDER.fullmatch(line) or _OPTION.fullmatch(line)
                or _ACTIVE.fullmatch(line) or _FOOTER.fullmatch(line) or _CANCEL_FOOTER.fullmatch(line)):
            return False
        previous = size
    return True


def _permission_status(rows, cursor_y, label):
    start = next((y for y in range(len(rows) - 2, -1, -1) if _PERMISSION.fullmatch(rows[y])), -1)
    if not 0 <= start <= cursor_y:
        return None
    body = rows[start + 1:-1]
    question = next((i for i, row in enumerate(body) if row.strip().casefold() == "run this command?"), -1)
    inline = _PERMISSION.fullmatch(rows[start])[1]
    if question < 0 or not (inline or any(row.strip() for row in body[:question])):
        return None
    menu = [row.strip() for row in body[question + 1:] if row.strip()]
    matched = [_CHOICE.fullmatch(row) for row in menu]
    split = next((i for i, match in enumerate(matched) if match is None), len(menu))
    choices, hints = matched[:split], menu[split:]
    numbers = [choice[2] for choice in choices]
    if numbers != sorted(set(numbers)) or numbers[:1] != ["1"] or numbers[-1:] != ["4"]:
        return None
    if choices[0][3].casefold() != "yes, run command" or choices[-1][3].casefold() != "no, cancel":
        return None
    if sum(choice[1] is not None for choice in choices) != 1 or any(matched[split:]):
        return None
    if "⚑" in label:
        match = _NEEDS_YOU.fullmatch(label)
        yes = ("Yes, and ", "Yes, allow ", "Yes, always ")
        if (not match or len(choices) != 4 or hints != [_COMMAND_HINT]
                or not choices[1][3].startswith(yes)
                or not (choices[2][3].startswith(yes) or choices[2][3] == "Change the command")
                or not _command_block(rows, start, inline, body[:question])):
            return None
        result = _model_status(match[1])
        return {"dialog": "Run this command?", **result} if result and " · " not in result["model"] else None
    controls = " ".join(hints)
    if (not re.search(_MOVE, controls, re.I) or not re.search(_MENU_KEY, controls, re.I)
            or not all(_NAVIGATION.search(hint) for hint in hints)):
        return None
    result = _model_status(label)
    return result if result and "effort" in result else None


def _grant_status(rows, cursor_y, label):
    match = _NEEDS_YOU.fullmatch(label)
    panel = [line.strip() for line in rows[-15:]]
    size = 15 if [i for i, line in enumerate(panel) if not line] == [2, 4, 12] else 12  # spaced or compact
    if not match or len(rows) < size or cursor_y < len(rows) - size or not (result := _model_status(match[1])):
        return None
    title, rule, tool, question, *choices, hint = [line for line in panel if line][:-1] if size == 15 else panel[-12:-1]
    if (title != "Tool" or not _RULE.fullmatch(rule) or not re.fullmatch(r"tool:[\w.-]+", tool)
            or question != "Grant requested permission?" or hint != "↑/↓ Navigate · tab Amend"
            or sum(line.startswith("> ") for line in choices) != 1):
        return None
    options = ("Yes, grant permission", r"(?:Yes, (?:and )?)?always grant\b.*\bconversation\b.*",
               r"(?:Yes, (?:and )?)?always grant\b.*\bsettings\b.*", "No, deny permission",
               r"(?:No, (?:and )?)?always deny\b.*\bconversation\b.*", r"(?:No, (?:and )?)?always deny\b.*\bsettings\b.*")
    for i, (line, option) in enumerate(zip(choices, options), 1):
        if not re.fullmatch(rf"(?:> )?{i}\. {option}", line, re.I):
            return None
    return {"state": "waiting", "dialog": f"{tool} {question}", **result}


def _tool_status(rows):
    """Only a contiguous menu at the active tool footer is a question."""
    footer = rows[-1].strip()
    controls_last = _CONTROLS.fullmatch(footer) and len(rows) > 1
    if controls_last:
        footer = rows[-2].strip()
    status = _TOOL.search(footer)
    if not status:
        return None
    result = {"state": "busy", **(_custom_status([footer]) or {})}
    body = [line.strip() for line in rows[:(-2 if controls_last else -1)] if line.strip()]
    if not controls_last and not _CONTROLS.fullmatch(footer[:status.start()].strip()):
        if not body or not _CONTROLS.fullmatch(body.pop()):
            return result
    choices = []
    while body and (option := _OPTION.fullmatch(body[-1])):
        choices.append(option[1])
        body.pop()
    choices.reverse()
    if (len(choices) >= 2 and body and _QUESTION.fullmatch(body[-1])
            and all(choice.startswith(f"{i}.") for i, choice in enumerate(choices, 1))):
        text = " ".join([body[-1], *choices])
        clean = "".join(c if c.isprintable() else " " for c in text)
        result.update(state="waiting", dialog=" ".join(clean.split()))
    return result


def cells(text):
    return sum(2 if east_asian_width(c) in ("W", "F") else 1 for c in text if category(c) not in ("Mn", "Me", "Cf"))


def _draft_status(footer, width, draft):
    if len(footer) != 1 or not footer[0].startswith("  "):
        return None
    if not any(row.strip() for row in [draft[0][1:], *draft[1:]]):
        return None
    row = footer[0]
    if cells(row) != width or _CUSTOM_LABEL.match(row.lstrip()):
        return None
    result = _model_status(row.strip())
    return result if result and "effort" in result else None


def _frame(rows, cursor_y, cursor_x, *, pane_width=None):
    top = next((y for y in range(cursor_y - 1, -1, -1) if _RULE.fullmatch(rows[y])), -1)
    bottom = next((y for y in range(cursor_y + 1, len(rows)) if _DIVIDER.fullmatch(rows[y])), -1)
    if top < 0 or bottom < 0:
        return None
    width = len(rows[top])
    if len(rows[bottom]) != width or not 2 <= cursor_x < (width if pane_width is None else pane_width):
        return None
    draft = rows[top + 1:bottom]
    if not _PROMPT.fullmatch(draft[0]) or any(row and not row.startswith("  ") for row in draft[1:]):
        return None
    return top, width, draft, rows[bottom + 1:]


def _hint_only(rows, frame, model, styled):
    """The composer holds only agy's own hint. Without the auto prefix, the footer must name a plain model."""
    top, _, draft, footer = frame
    auto = _FOOTER.fullmatch(footer[0].rstrip())[2].startswith(_AUTO_PREFIX)
    return len(draft) == 1 and (auto or " · " not in model) and auto_hint(rows, top + 1, styled)


def _framed_status(rows, frame, cursor_x, styled):
    top, width, draft, footer = frame
    if not footer or any(sum(c.isascii() for c in row) > width for row in footer):
        return {"state": "unreadable"}
    if any(row.strip().casefold() == _CONFIRM for row in footer):
        return {"state": "waiting"}
    native = _status(footer[0].rstrip())
    extra = footer[1:] if native else footer
    if native and active_survey(footer):
        extra = []
    lines = [row.strip() for row in extra if row.strip()]
    if any(_DIVIDER.fullmatch(row) or _PROMPT.fullmatch(row) or _FOOTER.fullmatch(row) or _AD.match(row)
           for row in lines):
        return {"state": "unreadable"}
    custom = _custom_status(lines)
    if not native:
        if not custom and (result := _draft_status(footer, width, draft)):
            return {"state": "waiting", **result}
        return {"state": "unreadable", **(custom or {})}
    hint, result = native
    if custom is None:
        if not extra[0].strip() or _CUSTOM_LABEL.match(lines[0]):
            return {"state": "unreadable", **result}
        return {"state": "unreadable"}
    above = rows[top - 1].strip() if top else ""
    if above.casefold() == _CONFIRM:
        result["state"] = "waiting"
    elif hint == _INTERRUPT or _ACTIVE.fullmatch(above):
        result["state"] = "busy"
    elif cursor_x != 2 or (draft not in ([">"], ["> "]) and not _hint_only(rows, frame, result["model"], styled)):
        result["state"] = "waiting"
    else:
        result["state"] = "idle"
    return result


def observe(text, cursor_y, cursor_x, in_mode, *, styled=None):
    """Classify a single capture using the active frame and zero-based cursor coordinates."""
    if text is None:
        return {"state": "gone"}
    if in_mode or min(cursor_y, cursor_x) < 0:
        return {"state": "unreadable"}
    rows = screen_rows(text)
    if cursor_y >= len(rows):
        return {"state": "unreadable"}
    if tool := _tool_status(rows):
        return tool
    if rows[-1].strip().casefold() == _CONFIRM:
        return {"state": "waiting"}
    if match := _CANCEL_FOOTER.fullmatch(rows[-1].rstrip()):
        if grant := _grant_status(rows, cursor_y, match[1]):
            return grant
        if result := _permission_status(rows, cursor_y, match[1]):
            return {"state": "waiting", **result}
        # Auto also shows cancel while working. Only the live, empty composer distinguishes it.
        if cursor_x == 2 and match[1].startswith(_AUTO_PREFIX) and (frame := _frame(rows, cursor_y, cursor_x)):
            top, width, draft, footer = frame
            label = match[1]
            if tasks := re.fullmatch(r"(.+) · [1-9]\d* task\(s\) · /tasks", label):
                if (len(footer) != 3 or footer[1] != rows[top] or cells(footer[0]) > width
                        or not re.fullmatch(r"  ● \[(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d\] \S.*", footer[0])):
                    return {"state": "unreadable"}
                label, footer = tasks[1], footer[2:]
            if (draft in ([">"], ["> "]) and footer == [rows[-1]] and cells(rows[-1]) == width
                    and (not top or rows[top - 1].strip().casefold() != _CONFIRM)
                    and (result := _model_status(label))):
                return {"state": "busy", **result}
        return {"state": "unreadable"}
    frame = _frame(rows, cursor_y, cursor_x)
    return _framed_status(rows, frame, cursor_x, styled) if frame else {"state": "unreadable"}


def _history_message(rows, i):
    if i and rows[i - 1] == "─" * 60 and rows[i].startswith("> "):
        return rows[i][2:]
    return None


def _history_start(rows):
    for i, row in enumerate(rows):
        if row.strip():
            return i + 1 if row in ("New chat", "New conversation") else None
    return None


def agy_state(tmux, /, cfg, pane, *, activity=None):
    """Observe only a live foreground agy in the selected pane."""
    if not pane:
        return dict(state="gone")
    try:
        position_args = ("display-message", "-p", "-t", pane, _POSITION)
        where = tmux(cfg, *position_args)
        if not where:
            return dict(state="gone")
        position, separator, scrolled = where.rstrip("\r\n").rpartition("\t")
        y, x, mode, dead, command = (position if separator else where).split()
        if int(dead):
            return dict(state="gone")
        if int(mode) or os.path.basename(command) != PROFILES["agy"].foreground:
            return dict(state="unreadable", _blocked=True)
        text = tmux(cfg, "capture-pane", "-p", "-t", pane)
        y, x = int(y), int(x)
        styled = None
        if text and x == 2 and 0 <= y < len(rows := text.split("\n")) and rows[y].rstrip("\r") == AUTO_PROMPT:
            proof = tmux(cfg, *position_args, ";", "capture-pane", "-p", "-e", "-t", pane)
            same, _, painted = (proof or "").partition("\n")
            if same == where.rstrip("\r\n"):
                styled = painted
        seen = observe(text, y, x, int(mode), styled=styled)
        if seen["state"] in ("busy", "unreadable") and (rows := screen_rows(text)) and 0 <= y < len(rows):
            frame = _frame(rows, y, x)
            if ((frame and (x != 2 or frame[2] not in ([">"], ["> "])))
                    or (seen["state"] == "unreadable" and _CANCEL_FOOTER.fullmatch(rows[-1].rstrip()))):
                seen["_blocked"] = True
        if activity and seen["state"] in ("idle", "busy", "waiting"):
            rows = [row.rstrip("\r") for row in text.rstrip().split("\n")]
            if (rows[-1].strip().casefold() != _CONFIRM and not _CANCEL_FOOTER.fullmatch(rows[-1])
                    and (frame := _frame(rows, y, x))):
                history = rows[:frame[0]]
                start = _history_start(history) if seen["state"] == "idle" and scrolled == "0" else None
                seen.update(activity(tmux, cfg, pane, text, history, start, _history_message, {"1"}))
        return seen
    except (ImportError, ValueError, OSError, subprocess.TimeoutExpired):
        return dict(state="unreadable")


def _agy_nonempty(screen, _width):
    rows = screen.splitlines()
    prompt = next((i for i in range(len(rows) - 1, -1, -1)
                   if rows[i].strip() in (">", AUTO_PROMPT)), None)
    top = next((i for i in range((prompt or 0) - 1, -1, -1)
                if rows[i].strip() and set(rows[i].strip()) == {"─"}), None)
    return bool(top is not None and any(row.strip() for row in rows[:top]))


def _agy_merge(seen, observed):
    if observed.get("dialog"):
        seen.update(state="waiting", dialog=observed["dialog"])
    elif seen["state"] == "idle" and observed["state"] != "idle":
        seen["state"] = observed["state"]
    fields = ("user_prompt", "context_left", "context_window_size", "context_input_tokens", "context_output_tokens")
    seen.update({k: observed[k] for k in fields if k in observed})
    if seen.get("model") and seen["model"] != observed.get("model"):
        return seen  # The footer's effort belongs to a different model.
    return {**seen, **{k: observed[k] for k in ("model", "effort") if k in observed}}
