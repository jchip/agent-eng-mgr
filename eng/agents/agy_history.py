"""Read agy history from a captured terminal screen."""
from .agy_hint import AUTO_PROMPT


def screen_rows(text):
    rows = [row.rstrip("\r") for row in text.split("\n")]
    while rows and not rows[-1].strip():
        rows.pop()
    return rows


def _history_message(rows, i):
    if i and rows[i - 1] == "─" * 60 and rows[i].startswith("> "):
        return rows[i][2:]
    return None


def _history_start(rows):
    for i, row in enumerate(rows):
        if row.strip():
            return i + 1 if row in ("New chat", "New conversation") else None
    return None


def has_visible_history(screen):
    rows = screen.splitlines()
    prompt = next((i for i in range(len(rows) - 1, -1, -1)
                   if rows[i].strip() in (">", AUTO_PROMPT)), None)
    top = next((i for i in range((prompt or 0) - 1, -1, -1)
                if rows[i].strip() and set(rows[i].strip()) == {"─"}), None)
    return bool(top is not None and any(row.strip() for row in rows[:top]))
