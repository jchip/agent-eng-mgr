"""Read the current agy composer and footer from a plain tmux capture."""

import re


_INTERRUPT = "esc to interrupt"
_CONFIRM = "press enter to confirm or esc to cancel"
_FOOTER = re.compile(r"\s*(\? for shortcuts|esc to interrupt)\s{2,}(\S.*)", re.I)
_LEVELS = r"low|medium|high|xhigh|max"
_EFFORT = re.compile(_LEVELS, re.I)
_PAREN_EFFORT = re.compile(rf"(.+?)\s+\(({_LEVELS})\)", re.I)
_ACTIVE = re.compile(r"(?:press )?esc to interrupt|.+ \((?:[^)]* )?esc to interrupt\)", re.I)
_PERCENT = r"(?:100|[0-9]{1,2})%"
_DURATION = r"[0-9]+[dhms](?:\s*[0-9]+[dhms])*"
_USAGE = re.compile(rf"\s+(?:·\s+)?(?:[▀-▟]+\s+{_PERCENT}(?:\s*\({_DURATION}\)|\s+resets\s+{_DURATION})?"
                    rf"|resets\s+{_DURATION})$", re.I)
_USAGE_FRAGMENT = re.compile(r"[▀-▟]|\sresets\b", re.I)
_RULE = re.compile(r"─+")
_DIVIDER = re.compile(rf"─+(?: *ctx {_PERCENT} *─*)?", re.I)
_PROMPT = re.compile(r">(?: .*)?")
_CUSTOM_LABEL = re.compile(r"(?:model|effort|ctx|context|quota|reset|status|state|workspace)\s*:\s*\S", re.I)
_FIELD = re.compile(r"(model|effort)\s*:\s*(.*)", re.I)
_AD = re.compile(r"(?:advertisement|promoted|sponsored)\s*:", re.I)


def _status(footer):
    match = _FOOTER.fullmatch(footer)
    if not match:
        return None
    hint, label = match.groups()
    label = _USAGE.sub("", label)
    if not label or _USAGE_FRAGMENT.search(label) or _AD.match(label):
        return None
    model, sep, effort = label.rpartition(" · ")
    if not sep:
        return None if label.endswith(" ·") else (hint.casefold(), {"model": label})
    if model.strip() and _EFFORT.fullmatch(effort.strip()):
        return hint.casefold(), {"model": model.rstrip(), "effort": effort.strip()}
    return None


def _custom_status(rows):
    fields = {}
    for row in rows:
        parts = [part.strip() for part in row.split("|")]
        if not any(_CUSTOM_LABEL.match(part) for part in parts) or any(_AD.match(part) for part in parts):
            return None
        for part in parts:
            if match := _FIELD.fullmatch(part):
                key, val = match[1].casefold(), match[2]
                if key in fields or not val:
                    return None
                fields[key] = val
    model, effort = fields.get("model"), fields.get("effort", "").casefold()
    if effort and (not model or not _EFFORT.fullmatch(effort)):
        return None
    if model and (match := _PAREN_EFFORT.fullmatch(model)):
        model, suffix = match[1], match[2].casefold()
        if effort and effort != suffix:
            return None
        effort = suffix
    return {**({"model": model} if model else {}), **({"effort": effort} if effort else {})}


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
    frame = _frame(rows, cursor_y, cursor_x)
    if not frame:
        return {"state": "unreadable"}
    top, width, draft, footer = frame
    if not footer or any(sum(c.isascii() for c in row) > width for row in footer):
        return {"state": "unreadable"}
    if any(row.strip().casefold() == _CONFIRM for row in footer):
        return {"state": "waiting"}
    native = _status(footer[0].rstrip())
    extra = footer[1:] if native else footer
    lines = [row.strip() for row in extra if row.strip()]
    if any(_DIVIDER.fullmatch(row) or _PROMPT.fullmatch(row) or _FOOTER.fullmatch(row) or _AD.match(row)
           for row in lines):
        return {"state": "unreadable"}
    custom = _custom_status(lines)
    if not native:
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
    elif draft not in ([">"], ["> "]) or cursor_x != 2:
        result["state"] = "waiting"
    else:
        result["state"] = "idle"
    return result
