"""Context readings for display, independent of context management policy."""


def context_metrics(seen, agent):
    left = seen.get("context_left")
    if agent.percent:
        return left, None
    if agent.name != "agy":
        return None, None
    size = seen.get("context_window_size")
    return (left if type(left) is int and 0 <= left <= 100 else None,
            size if type(size) is int and size > 0 else None)
