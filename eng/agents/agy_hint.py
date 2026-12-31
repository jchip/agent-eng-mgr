"""Tell agy's own grey composer hint from typed text by its style in a tmux capture."""
import re

AUTO_PROMPT = "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
_SGR = r"\x1b\[([0-9;:]*)m"
_LINK = r"\x1b\]8;[^\x1b\x07]*(?:\x1b\\|\x07)"
_DEFAULT = {"39": "color", "49": "background", "59": "58"}
_FIELD = re.compile(r"(?:38|48|58);(?:2;[0-9]+;[0-9]+;[0-9]+|5;[0-9]+)|[0-9]+")


def plain_capture(styled):
    return re.sub(f"{_SGR}|{_LINK}", "", styled)


def _grey(color):
    kind, *values = color.split(";")
    if kind != "38" or not values:
        return kind == "90"
    if values[0] == "5":
        return values[1] == "8" or 238 <= int(values[1]) <= 249
    levels = [int(level) for level in values[1:]]
    return 64 <= min(levels) and max(levels) <= 192 and max(levels) - min(levels) <= 16


def _cells(styled, row):
    """The visible characters of one row with their styles. tmux carries a style over from earlier rows."""
    style, cells, y = {}, [], 0
    parts = re.split(_SGR, re.sub(_LINK, "", styled))
    for change, text in zip(["", *parts[1::2]], parts[::2]):
        for field in _FIELD.findall(change) or ["0"]:
            code = field.partition(";")[0]
            if code == "0":
                style = {}
            elif code in _DEFAULT:
                style = {key: value for key, value in style.items() if key != _DEFAULT[code]}
            else:
                key = "color" if re.fullmatch(r"3[0-8]|9[0-7]", code) else (
                    "background" if re.fullmatch(r"4[0-8]|10[0-7]", code) else code)
                style = {**style, key: field}
        for char in text:
            if char == "\n":
                y += 1
            elif y == row and char != "\r":
                cells.append((char, style))
    return cells


def auto_hint(rows, y, styled):
    """Whether row y holds only the known hint, dim or grey, in the same frame as the plain rows."""
    if not styled or rows[y].rstrip() != AUTO_PROMPT:
        return False
    plain = [row.rstrip() for row in plain_capture(styled).rstrip().split("\n")]
    if plain != [row.rstrip() for row in rows]:
        return False
    (_, prompt), *text = [cell for cell in _cells(styled, y) if cell[0] != " "]
    hint = text[0][1]
    dim, color = hint.get("2"), hint.get("color")
    return bool(all(style == hint for _, style in text) and hint != prompt
                and hint.keys() <= {"2", "color"} and prompt.keys() <= {"1", "color"}
                and (_grey(color) if color else dim))
