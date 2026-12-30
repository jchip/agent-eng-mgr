"""Read the current agy composer and footer from a plain tmux capture."""

import re


_INTERRUPT = "esc to interrupt"
_CONFIRM = "press enter to confirm or esc to cancel"
_FOOTER = re.compile(r"\s*(\? for shortcuts|esc to interrupt)\s{2,}(\S.*)", re.I)
_EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_ACTIVE = re.compile(r"(?:press )?esc to interrupt|.+ \((?:[^)]* )?esc to interrupt\)", re.I)


def _status(footer):
    match = _FOOTER.fullmatch(footer)
    if not match:
        return None
    hint, label = match.groups()
    model, sep, effort = label.rpartition(" · ")
    if not sep:
        return None if label.endswith(" ·") else (hint.casefold(), {"model": label})
    if model.strip() and _EFFORT.fullmatch(effort.strip()):
        return hint.casefold(), {"model": model.rstrip(), "effort": effort.strip()}
    return None


def observe(text, cursor_y, cursor_x, in_mode):
    """Classify a single capture using the active frame and zero-based cursor coordinates."""
    if text is None:
        return {"state": "gone"}
    if in_mode or min(cursor_y, cursor_x) < 0:
        return {"state": "unreadable"}
    rows = [row.rstrip("\r") for row in text.rstrip().split("\n")]
    if cursor_y >= len(rows):
        return {"state": "unreadable"}
    if rows[-1].strip().casefold() == _CONFIRM:
        return {"state": "waiting"}
    if len(rows) < 4 or (status := _status(rows[-1])) is None:
        return {"state": "unreadable"}

    border = rows[-2]
    # The footer's ASCII characters alone must fit between the edges of the frame.
    if border.strip("─") or len(border) < sum(c.isascii() for c in rows[-1]) or not 2 <= cursor_x < len(border):
        return {"state": "unreadable"}
    top = next((y for y in range(len(rows) - 3, -1, -1) if rows[y] == border), -1)
    if top < 0 or not top < cursor_y < len(rows) - 2:
        return {"state": "unreadable"}
    draft = rows[top + 1:-2]
    if not draft or (draft[0] != ">" and not draft[0].startswith("> ")):
        return {"state": "unreadable"}
    if any(row and not row.startswith("  ") for row in draft[1:]):
        return {"state": "unreadable"}

    hint, result = status
    above = rows[top - 1].strip() if top else ""
    if above.casefold() == _CONFIRM:
        result["state"] = "waiting"
    elif hint == _INTERRUPT or _ACTIVE.fullmatch(above):
        result["state"] = "busy"
    elif draft not in ([">"], ["> "]) or cursor_x != 2:
        result["state"] = "waiting"
    else:
        result["state"] = "idle"
    return result
