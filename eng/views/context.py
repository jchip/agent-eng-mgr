"""Context readings for display, independent of context management policy."""
import re

COUNTS = (("used", "context_used_tokens"), ("input", "context_input_tokens"), ("output", "context_output_tokens"))
EFFORTS = "low|medium|high|xhigh"     # "max" can also be part of a name, so it counts only in parentheses or when it matches


def model_parts(model, effort):
    """The model's name and one effort in parentheses. An effort that the name already ends with is kept."""
    model, effort = str(model or "").strip(), str(effort or "").strip()
    if not model or not effort:
        return model, ""
    word = f"{EFFORTS}|{re.escape(effort)}"
    if named := re.fullmatch(rf"(.+?)(?:[\s_:-]*\((max|{word})\)|[\s_:-]+({word}))", model, re.I):
        model, effort = named[1], named[2] or named[3]
    return model, f"({effort})"


def model_label(model, effort):
    return " ".join(part for part in model_parts(model, effort) if part)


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
