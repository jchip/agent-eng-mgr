import unicodedata

# --- text in cells of the terminal
def clean(text):
    """Without what has no cell or an unsure one: control characters, joiners, marks, U+FE0F, skin colours."""
    text = "".join(" " if c.isspace() else c for c in str(text))
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me") and not "🏻" <= c <= "🏿")


def cells(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def cut(text, width):
    """Exactly so many cells: cut with …, or filled up."""
    text = clean(text)
    if cells(text) > width:
        room, kept = width - 1, ""
        for c in text:
            room -= cells(c)
            if room < 0:
                break
            kept += c
        text = kept + "…" if width > 0 else ""
    return text + " " * (width - cells(text))


def line(parts, width):
    """One line of exactly so many cells, from (text, colour) parts."""
    out = []
    for text, colour in parts:
        text = clean(text)
        text = cut(text, min(cells(text), width))
        out.append((text, colour))
        width -= cells(text)
    return out + [(" " * width, "")]


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02}" if s < 86400 else f"{s // 86400}d{s % 86400 // 3600:02}"
