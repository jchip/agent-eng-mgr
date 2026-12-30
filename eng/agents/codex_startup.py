"""Strict recognition of optional centered startup art."""


_LENGTHS = (8, 20, 23, 27, 29, 30, 32, 32, 33, 30, 30, 28, 24, 20, 11)


def _braille(char):
    return "\u2800" <= char <= "\u28ff"


def without_art(rows, width):
    """Remove only a complete art block between the two header lines and local mode."""
    if not any(_braille(char) for row in rows for char in row):
        return rows
    if not isinstance(width, int) or width < 1:
        return None
    occupied = [i for i, row in enumerate(rows) if row.strip()]
    if len(occupied) != len(_LENGTHS) + 3:
        return None
    banner, location, mode = (rows[i].strip() for i in (occupied[0], occupied[1], occupied[-1]))
    if (not banner.startswith(">_ ") or not (location == "~" or location.startswith(("~/", "/")))
            or not mode.lower().startswith("local  ") or mode[5:].lstrip(" ") != "⌃x b cycle"):
        return None
    art = occupied[2:-1]
    if art != list(range(art[0], art[0] + len(_LENGTHS))):
        return None
    spans = []
    for at, length in zip(art, _LENGTHS):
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
