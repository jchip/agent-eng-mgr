"""Recognize Codex startup headers and optional centered art."""

import re

AGENTS_HINT = "← for agents"
LOCAL_MODE = re.compile(r"Local {2,}⌃x b cycle")
LOCATION = re.compile(r"(?:~|~?/[^\n]+)")
_BANNER = re.compile(r">_ OpenAI Codex \(v([0-9]+\.[0-9]+\.[0-9]+(?:-[\w.-]+)?)\)")
_LENGTHS = (8, 20, 23, 27, 29, 30, 32, 32, 33, 30, 30, 28, 24, 20, 11)
_TIPS_INTRO = "To get started, describe a task or try one of these commands:"
_TIPS_CMDS = ("/init", "/status", "/permissions", "/model", "/review")
_NO_LOCAL_LENGTHS = (5, 17, 22, 23, 28, 29, 31, 32, 32, 33, 30, 30, 29, 25, 22, 18, 8)


def _braille(char):
    return "\u2800" <= char <= "\u28ff"


def without_art(rows, width, *, allow_no_local=False):
    """Remove only a complete art block after the two header lines. Normally local mode follows it."""
    if not any(_braille(char) for row in rows for char in row):
        return rows
    if not isinstance(width, int) or width < 1:
        return None
    occupied = [i for i, row in enumerate(rows) if row.strip()]
    header_end = 2
    if allow_no_local and tips_welcome([rows[i] for i in occupied[:8]] + [""]):
        header_end = 8
    lengths = _LENGTHS
    if len(occupied) == len(_LENGTHS) + header_end + 1:
        mode = rows[occupied.pop()].strip()
        if not mode.lower().startswith("local  ") or mode[5:].lstrip(" ") != "⌃x b cycle":
            return None
    elif allow_no_local and len(occupied) == len(_NO_LOCAL_LENGTHS) + header_end:
        lengths = _NO_LOCAL_LENGTHS
    elif not allow_no_local or len(occupied) != len(_LENGTHS) + header_end:
        return None
    banner, location = (rows[i].strip() for i in occupied[:2])
    if not banner.startswith(">_ ") or not (location == "~" or location.startswith(("~/", "/"))):
        return None
    art = occupied[header_end:]
    if art != list(range(art[0], art[0] + len(lengths))):
        return None
    spans = []
    for at, length in zip(art, lengths):
        row = rows[at]
        content = row.strip(" ")
        if (len(content) != length or not any(_braille(c) for c in content)
                or any(c != " " and not _braille(c) for c in row)):
            return None
        start = len(row) - len(row.lstrip(" "))
        spans.append((start, start + len(content)))
    left = min(start for start, _ in spans)
    right = max(end for _, end in spans)
    if right - left > 64 or abs(left + right - width) > 2:
        return None
    return [row for i, row in enumerate(rows) if i not in art]


def tips_welcome(rows):
    """True when rows (above the composer/rule) match the first-launch tips layout."""
    if not rows or rows[-1] != "":
        return False
    header = [r.strip() for r in rows if r.strip()]
    return (len(header) == 8 and header[0].startswith(">_ ")
            and (header[1] == "~" or header[1].startswith(("~/", "/")))
            and header[2] == _TIPS_INTRO
            and all(re.fullmatch(rf"{re.escape(cmd)}\s+\S.*", line) for cmd, line in zip(_TIPS_CMDS, header[3:])))


def empty_header(rows, width):
    """Recognize a startup header for the plain pane observer."""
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


def fresh(frame, separated, footer, *, allow_no_local):
    """Verify the startup header above a known idle placeholder."""
    rows = without_art(separated[:frame.y], frame.width, allow_no_local=allow_no_local)
    if rows is None:
        return False
    has_art = len(rows) != frame.y
    agents_hint = any(AGENTS_HINT in row.strip().split(" · ") for row in frame.rows[frame.y + 1:])
    if has_art and not agents_hint:
        return False
    header = [r.strip() for r in rows if r.strip()]
    native_header = has_art and (len(header) == 2 or tips_welcome(rows))
    resumed = frame.layout and frame.layout.resume_thread if not has_art and len(header) == 2 else None
    if native_header or resumed:
        # A declared layout without a state field also defaults to ready.
        return bool(frame.layout and frame.native_placeholder and footer.thread_id and "state" in frame.layout.fields
                    and (not resumed or footer.thread_id == resumed)
                    and footer.shortcuts and agents_hint
                    and separated[frame.y - 1] != frame.rows[frame.y - 1]
                    and separated[frame.y + 1] != frame.rows[frame.y + 1]
                    and (banner := _BANNER.fullmatch(header[0])) and banner[1] == "0.180.0"
                    and LOCATION.fullmatch(header[1])
                    and (not footer.location or header[1] == footer.location[0]))
    if footer.location or (frame.layout and len(header) == 3 and LOCATION.fullmatch(header[1])):
        return (len(header) == 3 and bool(_BANNER.fullmatch(header[0]))
                and (not footer.location or header[1] == footer.location[0]) and bool(LOCAL_MODE.fullmatch(header[2])))
    if header and re.fullmatch(r"╭─+╮", header[0]):
        if not re.fullmatch(r"╰─+╯", header[-1]) or not all(r.startswith("│") and r.endswith("│") for r in header[1:-1]):
            return False
        header = [r[1:-1].strip() for r in header[1:-1] if r[1:-1].strip()]
    if not header or not _BANNER.fullmatch(header[0]):
        return False
    labels = [r.partition(":")[0] for r in header[1:]]
    return tips_welcome(rows) or labels in ([], ["model"], ["directory"], ["model", "directory"])
