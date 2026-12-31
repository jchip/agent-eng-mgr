"""Read agy's approval dialogs: a command to run and a permission to grant."""

import re
from unicodedata import category, east_asian_width

from agents.agy_status import _PERCENT, _model_status


_CONFIRM = "press enter to confirm or esc to cancel"
_FOOTER = re.compile(r"\s*(\? for shortcuts|esc to interrupt)\s{2,}(\S.*)", re.I)
_CANCEL_FOOTER = re.compile(r"esc to cancel\s{2,}(\S.*)", re.I)
_NEEDS_YOU = re.compile(r"(auto · .+) · ⚑ [1-9]\d* needs you · alt\+\[ agents")
_COMMAND_HINT = "↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"
_PERMISSION = re.compile(r"\s*Requesting permission for:\s*(.*)", re.I)
_CHOICE = re.compile(r"(>\s+)?([1-4])\.\s+(.+)")
_OPTION = re.compile(r"[>❯›]?\s*([1-9]\d*\.\s+.+)")
_MOVE = r"↑|↓|\barrows?\b|\bnavigate\b"
_MENU_KEY = r"\benter\b|↵|⏎|\btab\s+amend\b|\bctrl\+g\s+edit/expand\s+command\b"
_NAVIGATION = re.compile(rf"{_MOVE}|{_MENU_KEY}|\besc\b", re.I)
_ACTIVE = re.compile(r"(?:press )?esc to interrupt|.+ \((?:[^)]* )?esc to interrupt\)", re.I)
_RULE = re.compile(r"─+")
_DIVIDER = re.compile(rf"─+(?: *ctx {_PERCENT} *─*)?", re.I)
_PROMPT = re.compile(r">(?: .*)?")


def cells(text):
    return sum(2 if east_asian_width(c) in ("W", "F") else 1 for c in text if category(c) not in ("Mn", "Me", "Cf"))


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
