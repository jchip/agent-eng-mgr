"""What keeps a waiting pane from taking a line. Only the kind is known, never the text."""
COMMAND, TEXT = "command", "text"
_IN_INPUT = {COMMAND: "an unsent AEM command in its input", TEXT: "an unsent draft in its input"}


def unsent(seen):
    return _IN_INPUT.get(seen.get("draft")) if seen.get("state") == "waiting" else None
