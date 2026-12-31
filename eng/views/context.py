"""Context readings for display, independent of context management policy."""

COUNTS = (("used", "context_used_tokens"), ("input", "context_input_tokens"), ("output", "context_output_tokens"))


def context_metrics(seen):
    """The remaining percentage and the window size, each None unless it was measured."""
    left, size = seen.get("context_left"), seen.get("context_window_size")
    return (left if type(left) is int and 0 <= left <= 100 else None,
            size if type(size) is int and size > 0 else None)


def context_counts(seen):
    """The measured token counts by label. They are never added up or derived from a percentage."""
    return {label: seen[key] for label, key in COUNTS if type(seen.get(key)) is int and seen[key] >= 0}


def _short(n):
    return str(n) if n < 1000 else f"{n // 1000}k" if n < 10**6 else f"{n / 10**6:.1f}".removesuffix(".0") + "M"


def compact_count(seen):
    """Used or input tokens and the window, like 189k/1M. Empty without a count."""
    counts, (_, size) = context_counts(seen), context_metrics(seen)
    count = counts.get("used", counts.get("input"))
    return "" if count is None else _short(count) + (f"/{_short(size)}" if size else "")
