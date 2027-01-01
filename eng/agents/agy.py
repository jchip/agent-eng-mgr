"""Read the current agy composer and footer from a plain tmux capture."""

import os
import re
import subprocess
from unicodedata import category

from agents import terminal_read
from agents.agy_approval import (
    _ACTIVE, _CANCEL_FOOTER, cells, _CONFIRM, _DIVIDER, _FOOTER, _grant_status, _OPTION,
    _permission_status, _PROMPT, _RULE,
)
from agents.agy_hint import AUTO_PROMPT, auto_hint
from agents.agy_history import _history_message, _history_start, has_visible_history, screen_rows
from agents.agy_status import _AD, _AUTO_PREFIX, _CUSTOM_LABEL, _custom_status, _model_status
from domain.assistants import PROFILES


_INTERRUPT = "esc to interrupt"
_TOOL = re.compile(r"(?:^|[|│·]\s*|\s{2,})(?:(?i:status|state):\s*)?(?:TOOL|\[TOOL\])(?=$|\s*[|│·]|\s{2,})")
_QUESTION = re.compile(r"Question [1-9]\d*/[1-9]\d*:\s*\S.*", re.I)
_CONTROLS = re.compile(r"[↑↓/ ]*(?:to )?navigate[, ·]+enter (?:to )?select[, ·]+esc (?:to )?skip", re.I)
_APPROVAL = re.compile(r"requesting permission for:.*|run this command\?|grant requested permission\?|"
                       r"press enter to confirm or esc to cancel", re.I)
_UNSAFE = re.compile(r"\b(?:busy|working|thinking|running|waiting|unknown|unreadable|needs you|esc to (?:cancel|interrupt))\b", re.I)
_POSITION = ("#{cursor_y} #{cursor_x} #{pane_in_mode} #{pane_dead} #{pane_current_command}\t#{history_size}")
_SURVEY_CHOICES = "the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"
_SURVEYS = ("How is " + _SURVEY_CHOICES, "How's " + _SURVEY_CHOICES)


def _status(footer):
    match = _FOOTER.fullmatch(footer)
    if match and (result := _model_status(match[2])):
        return match[1].casefold(), result
    return None


def active_survey(footer):
    return len(footer) == 2 and footer[1] in _SURVEYS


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


def _frame(rows, cursor_y, cursor_x):
    top = next((y for y in range(cursor_y - 1, -1, -1) if _RULE.fullmatch(rows[y])), -1)
    bottom = next((y for y in range(cursor_y + 1, len(rows)) if _DIVIDER.fullmatch(rows[y])), -1)
    if top < 0 or bottom < 0:
        return None
    width = len(rows[top])
    if len(rows[bottom]) != width or not 2 <= cursor_x < width:
        return None
    draft = rows[top + 1:bottom]
    if not _PROMPT.fullmatch(draft[0]) or any(row and not row.startswith("  ") for row in draft[1:]):
        return None
    return top, width, draft, rows[bottom + 1:]


def empty_custom(rows, frame, x, *, styled=None):
    """An unrecognized footer proves nothing. Only an independent idle reading can use this frame."""
    if not frame or x != 2:
        return False
    top, width, draft, footer = frame
    empty = draft in ([">"], ["> "]) or (len(draft) == 1 and auto_hint(rows, top + 1, styled))
    if not empty or not footer or any(cells(row) > width for row in footer):
        return False
    above = rows[top - 1].strip() if top else ""
    if _UNSAFE.search(above) or _APPROVAL.fullmatch(above) or _CONTROLS.fullmatch(above) or _TOOL.search(above):
        return False
    if native := _status(footer[0].rstrip()):
        if native[0] == _INTERRUPT:
            return False
        footer = footer[1:]
    for line in map(str.strip, footer):
        if (_DIVIDER.fullmatch(line) or _PROMPT.fullmatch(line) or _OPTION.fullmatch(line)
                or _APPROVAL.fullmatch(line) or _QUESTION.fullmatch(line) or _CONTROLS.fullmatch(line)
                or _TOOL.search(line) or _UNSAFE.search(line) or _AD.match(line) or line in _SURVEYS
                or line.casefold().startswith("? for shortcuts") or any(category(c) == "Cc" for c in line)):
            return False
    return True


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


def _unique_native_prompt(tmux, cfg, pane, text, where, *, painted=None):
    """Verify an exact native unique AUTO_PROMPT via styled capture when cursor is omitted."""
    if not text:
        return None
    rows = screen_rows(text)
    matches = [i for i, row in enumerate(rows) if row.rstrip() == AUTO_PROMPT]
    if len(matches) != 1:
        return None
    y = matches[0]
    if _frame(rows, y, 2) is None:
        return None
    if painted is None:
        painted = terminal_read.capture(tmux, cfg, pane, styled=True)
        if where is not None:
            again = terminal_read.agy_pane(tmux, cfg, pane, _POSITION)
            if again is None or again[0] != where:
                return None
    if not painted or not auto_hint(rows, y, painted):
        return None
    return y, 2, painted


def agy_state(tmux, /, cfg, pane, *, activity=None, on_screen=None):
    """Observe only a live foreground agy in the selected pane. on_screen(text, y, x) gets each readable screen."""
    if not pane:
        return dict(state="gone")
    try:
        info = terminal_read.agy_pane(tmux, cfg, pane, _POSITION)
        if not info:
            return dict(state="gone")
        where, y, x, mode, dead, command, scrolled = info
        if dead:
            return dict(state="gone")
        if mode or os.path.basename(command) != PROFILES["agy"].foreground:
            return dict(state="unreadable", _blocked=True)
        text = terminal_read.capture(tmux, cfg, pane)
        if text is None:
            return dict(state="gone")
        styled = None
        if y is None or x is None:
            found = _unique_native_prompt(tmux, cfg, pane, text, where)
            if not found:
                return dict(state="unreadable")
            y, x, styled = found
        elif x == 2 and 0 <= y < len(rows := text.split("\n")) and rows[y].rstrip("\r") == AUTO_PROMPT:
            styled = terminal_read.agy_styled_proof(tmux, cfg, pane, _POSITION, where)
        seen = observe(text, y, x, mode, styled=styled)
        if seen["state"] in ("busy", "unreadable") and (rows := screen_rows(text)) and 0 <= y < len(rows):
            frame = _frame(rows, y, x)
            if seen["state"] == "unreadable":
                if mode == 0 and empty_custom(rows, frame, x, styled=styled):
                    if terminal_read.agy_pane(tmux, cfg, pane, _POSITION) != info:
                        return dict(state="unreadable", _blocked=True)
                    seen["_empty_composer"] = True
                else:
                    seen["_blocked"] = True
            elif frame and (x != 2 or frame[2] not in ([">"], ["> "])):
                seen["_blocked"] = True
        if on_screen and seen["state"] in ("idle", "busy", "waiting"):
            on_screen(text, y, x)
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
    return has_visible_history(screen)


def _agy_merge(seen, observed):
    if observed.get("dialog"):
        seen.update(state="waiting", dialog=observed["dialog"])
    elif seen["state"] == "idle" and not (observed["state"] == "unreadable" and observed.get("_empty_composer")):
        seen["state"] = observed["state"]
    fields = ("user_prompt", "context_left", "context_window_size", "context_input_tokens", "context_output_tokens",
              "agy_quota")
    seen.update({k: observed[k] for k in fields if k in observed})
    if seen.get("model") and seen["model"] != observed.get("model"):
        return seen  # The footer's effort belongs to a different model.
    return {**seen, **{k: observed[k] for k in ("model", "effort") if k in observed}}
