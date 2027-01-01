"""Shared display-cell column sizing and row rendering for the Members pane."""
from dataclasses import dataclass

from .cells import cells, clean, cut
from .context import compact_count, context_counts, context_metrics, model_label
from .navigation import Row

WORD = 8        # cells of the status word with its space
TAIL = 9        # cells that token counts leave for the task text, beside the width of the leads' inbox


@dataclass(frozen=True)
class RowSpec:
    key: object
    title: str
    lead: bool
    sign: str           # the assistant
    assistant: str
    label: str
    mark: str           # the end of the label. A cut keeps it
    badge: object
    model: str
    effort: str
    exact: bool
    status: str         # the sign of the word
    word: str
    colour: str
    since: str
    used: object
    brain_icon: str
    brain_val: str
    brain_colour: str
    quota: object
    low: bool
    battery_sign: str
    quota_val: str
    tail: list
    tail_cells: int
    details: list
    agent: object
    seen: dict


@dataclass(frozen=True)
class Columns:
    name: int
    badge: int
    base: int           # the model with its effort
    age: int
    brain: int
    count: int
    quota: int
    compact_lead: bool
    whole_model: bool   # an exact model drops its effort before it is cut
    words: bool         # the status has its word beside its sign
    lead_model: bool    # a compact lead has room for the model too


def name_cap(width):
    return 28 if width >= 100 else 18 if width >= 76 else 12


def cap_label(name, role, limit):
    text = clean(name)
    if cells(text) + cells(role) <= limit:
        return text + role
    return cut(text, max(4, limit - cells(role))).rstrip() + role


def fit_label(spec, width):
    """Exactly so many cells. The mark stays whole as long as one cell of the name fits beside it."""
    room = width - cells(spec.mark)
    return cut(spec.label + spec.mark, width) if room < 1 or cells(spec.label) <= room else cut(spec.label, room) + spec.mark


def context_value(seen, agent):
    used = seen.get("used")
    left, _ = context_metrics(seen)
    if seen.get("context_unknown") or (not used and agent.external):
        used = None
    if left is not None:
        return used, f"{left}% left"
    return used, f"{used // 1000:>4}k" if used is not None and not agent.percent else "   -"


def fit_model(spec, width, whole):
    """The model and its effort as one label. A cut keeps the whole effort or none of it."""
    effort = " " + spec.effort if spec.effort else ""
    room = width - cells(effort)
    if cells(spec.model) > room and (room < 4 or whole and spec.exact):
        effort, room = "", width
    model = cut(spec.model, min(room, cells(spec.model)))
    if model.count("(") > model.count(")") and model != spec.model:
        model = model[:model.rindex("(")].rstrip() + "…"
    return model + effort


def model_width(specs, room, width):
    """Cells for the longest model with its effort. 0 hides the column."""
    show = (any(r.model for r in specs) if width >= 100
            else any(r.model and (r.exact or r.effort) for r in specs) if width >= 60
            else any(r.model and r.exact for r in specs))
    if not show or room < 4:        # less tells nothing
        return 0
    cap = 32 if width >= 100 else 28
    shown = [r for r in specs if r.model]
    widest = max(min(cells(r.model), cap) + (1 + cells(r.effort) if r.effort else 0) for r in shown)
    effort = max(cells(r.effort) for r in shown)
    if effort and room < min(widest, effort + 5) and not (width < 80 and any(r.exact for r in shown)):
        return 0
    return max(cells(fit_model(r, min(widest, room), width < 80)) for r in shown)


def columns(specs, width, *, frame=False, min_name=4):
    compact = width < 60
    cap = name_cap(width)
    name_pool = [r for r in specs if not (compact and r.lead)]
    name_w = min(cap, max([min_name, *(cells(r.label + r.mark) for r in name_pool)]))
    badge_w = 7 if any(r.badge for r in specs) else 0
    age_w = max([1, *(cells(r.since) for r in specs)])
    brain_w = max([5, *(cells(r.brain_val) for r in specs)])
    quota_w = max([4, *(cells(r.quota_val) for r in specs)])
    inner = width - (4 if frame else 0)
    fixed = 3 + 1 + badge_w + 3 + (age_w + 1) + (2 + brain_w + 1) + (2 + quota_w + 1)
    leads, words = [r for r in specs if r.lead], not compact
    if leads and not compact:
        unread = max(cells(r.tail[0][0]) for r in leads)
        words = inner - fixed - WORD - unread >= min(name_w, 8)     # else the names of the leads need the room more
        name_w = min(name_w, max(1, inner - fixed - (WORD if words else 0) - unread))
    fixed += WORD if words else 0
    lead_tail = max((r.tail_cells for r in leads), default=0)
    base_w = model_width(specs, inner - fixed - name_w - lead_tail - 1, width)
    spare = inner - fixed - name_w - lead_tail - 1 - (base_w + 1 if base_w else 0)
    count_w = max((cells(compact_count(r.seen)) for r in specs), default=0)
    if width < 80 or spare < count_w + 1 + TAIL:
        count_w = 0
    lead_w = max((cells(r.label + r.mark + r.tail[0][0].rstrip() + r.brain_val) for r in leads), default=0) + 3 + 1 + 1 + 3 + 2
    return Columns(name_w, badge_w, base_w, age_w, brain_w, count_w, quota_w, compact, width < 80, words, lead_w + base_w + 1 <= inner)


def render_model(spec, cols):
    if not cols.base:
        return None
    return cut(fit_model(spec, cols.base, cols.whole_model), cols.base) + " ", "blue" if spec.model else ""


def render_row(spec, cols):
    label = (spec.label + spec.mark if cols.compact_lead and spec.lead else fit_label(spec, cols.name)) + " "
    row = [(spec.sign + " ", ""), (label, "bold")]
    if cols.badge and not (cols.compact_lead and spec.lead):
        row.append(spec.badge if spec.badge else (" " * cols.badge, ""))
    status = [(spec.status + " ", "")] + ([(cut(spec.word, WORD), spec.colour)] if cols.words else [])
    since = [(spec.since.rjust(cols.age) + " ", "dim")]
    brain = spec.brain_icon + spec.brain_val + " " * (cols.brain - cells(spec.brain_val)) + " "
    if cols.count:
        brain += compact_count(spec.seen).rjust(cols.count) + " "
    battery = spec.battery_sign + spec.quota_val.rjust(cols.quota) + " "
    metrics = [(brain, spec.brain_colour), (battery, "red" if spec.low else "")]
    tail = spec.tail
    if cols.compact_lead and spec.lead:
        unread, colour = tail[0]
        row += [(unread.rstrip() + " ", colour), *status]
        tail = tail[1:] + [(" ", "")] + since
    else:
        metrics = status + since + metrics
    if (segment := render_model(spec, cols)) and (cols.lead_model or not (cols.compact_lead and spec.lead)):
        row.append(segment)
    seen, agent = spec.seen, spec.agent
    model, effort = seen.get("model"), seen.get("effort")
    left, size = context_metrics(seen)
    return Row(row + metrics + tail, spec.key, spec.title, *spec.details,
               f"Status   {spec.word}", f"Agent   {spec.assistant}",
               f"Context   {spec.used:,} tokens" if spec.used is not None else "",
               f"Context remaining   {left}%" if left is not None else "",
               *(f"Context {label}   {n:,} tokens" for label, n in context_counts(seen).items()),
               f"Context window   {size:,} tokens" if size else "",
               f"Quota   {spec.quota}%" if spec.quota is not None else "", model_label(model, effort),
               f"Effort   {clean(effort)}" if effort and agent.token_adapter and not model else "", seen.get("why"))
