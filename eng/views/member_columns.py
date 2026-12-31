"""Shared display-cell column sizing and row rendering for the Members pane."""
from dataclasses import dataclass

from .cells import cells, clean, cut
from .context import compact_count, context_counts, context_metrics
from .navigation import Row

TAIL = 12       # cells that token counts leave for the task text, beside the width of the leads' inbox


@dataclass(frozen=True)
class RowSpec:
    key: object
    title: str
    lead: bool
    sign: str
    label: str
    badge: object
    model: str
    effort: str
    exact: bool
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
    base: int
    effort: int
    age: int
    brain: int
    count: int
    quota: int
    compact_lead: bool


def name_cap(width):
    return 28 if width >= 100 else 18 if width >= 76 else 12


def cap_label(name, role, limit):
    text = clean(name)
    if cells(text) + cells(role) <= limit:
        return text + role
    return cut(text, max(4, limit - cells(role))).rstrip() + role


def context_value(seen, agent):
    used = seen.get("used")
    left, _ = context_metrics(seen)
    if seen.get("context_unknown") or (not used and agent.external):
        used = None
    if left is not None:
        return used, f"{left}% left"
    return used, f"{used // 1000:>4}k" if used is not None and not agent.percent else "   -"


def model_widths(specs, room, width):
    show = (any(r.model for r in specs) if width >= 100
            else any(r.model and (r.exact or r.effort) for r in specs) if width >= 60
            else any(r.model and r.exact for r in specs))
    if not show or room <= 0:
        return 0, 0
    shown = [r for r in specs if r.model]
    base_cap = 32 if width >= 100 else 28
    max_base = min(max(cells(r.model) for r in shown), base_cap)
    max_effort = max((cells(r.effort) for r in shown), default=0)
    if max_effort:
        if width < 80 and any(r.exact and r.effort for r in shown) and max_base + 1 + max_effort > room:
            return min(max_base, room), 0
        if max_base + 1 + max_effort <= room:
            return max_base, max_effort
        if room >= max_effort + 5:
            return room - 1 - max_effort, max_effort
        return 0, 0
    return min(max_base, room), 0


def columns(specs, width, *, frame=False, min_name=4):
    compact = width < 60
    cap = name_cap(width)
    name_pool = [r for r in specs if not (compact and r.lead)]
    name_w = min(cap, max([min_name, *(cells(r.label) for r in name_pool)]))
    badge_w = 7 if any(r.badge for r in specs) else 0
    age_w = max([1, *(cells(r.since) for r in specs)])
    brain_w = max([5, *(cells(r.brain_val) for r in specs)])
    quota_w = max([4, *(cells(r.quota_val) for r in specs)])
    inner = width - (4 if frame else 0)
    fixed = 3 + 1 + badge_w + 8 + (age_w + 1) + (2 + brain_w + 1) + (2 + quota_w + 1)
    leads = [r for r in specs if r.lead]
    if leads and not compact:
        unread = max(cells(r.tail[0][0]) for r in leads)
        name_w = min(name_w, max(1, inner - fixed - unread))
    lead_tail = max((r.tail_cells for r in leads), default=0)
    base_w, effort_w = model_widths(specs, inner - fixed - name_w - lead_tail - 1, width)
    spare = inner - fixed - name_w - lead_tail - 1 - (base_w + 1 if base_w else 0) - (effort_w + 1 if effort_w else 0)
    count_w = max((cells(compact_count(r.seen)) for r in specs), default=0)
    if width < 80 or spare < count_w + 1 + TAIL:
        count_w = 0
    return Columns(name_w, badge_w, base_w, effort_w, age_w, brain_w, count_w, quota_w, compact)


def render_model(spec, cols):
    if not cols.base:
        return None
    total = cols.base + (1 + cols.effort if cols.effort else 0)
    if not spec.model:
        return " " * (total + 1), ""
    base = cut(spec.model, cols.base)
    if cols.effort:
        eff = cut(spec.effort, cols.effort) if spec.effort else " " * cols.effort
        return f"{base} {eff} ", "blue"
    return f"{base} ", "blue"


def render_row(spec, cols):
    label = spec.label + " " if cols.compact_lead and spec.lead else cut(spec.label, cols.name) + " "
    row = [(spec.sign + " ", ""), (label, "bold")]
    if cols.badge and not (cols.compact_lead and spec.lead):
        row.append(spec.badge if spec.badge else (" " * cols.badge, ""))
    activity = [(cut(spec.word, 8), spec.colour), (spec.since.rjust(cols.age) + " ", "dim")]
    brain = spec.brain_icon + spec.brain_val + " " * (cols.brain - cells(spec.brain_val)) + " "
    if cols.count:
        brain += compact_count(spec.seen).rjust(cols.count) + " "
    battery = spec.battery_sign + spec.quota_val.rjust(cols.quota) + " "
    metrics = [(brain, spec.brain_colour), (battery, "red" if spec.low else "")]
    tail = spec.tail
    if cols.compact_lead and spec.lead:
        unread, colour = tail[0]
        row.append((unread.rstrip() + " ", colour))
        tail = tail[1:] + [(" ", "")] + activity
    else:
        metrics = activity + metrics
    if segment := render_model(spec, cols):
        row.append(segment)
    seen, agent = spec.seen, spec.agent
    model, effort = seen.get("model"), seen.get("effort")
    left, size = context_metrics(seen)
    return Row(row + metrics + tail, spec.key, spec.title, *spec.details,
               f"Agent   {agent.label}" if agent.label else "",
               f"Context   {spec.used:,} tokens" if spec.used is not None else "",
               f"Context remaining   {left}%" if left is not None else "",
               *(f"Context {label}   {n:,} tokens" for label, n in context_counts(seen).items()),
               f"Context window   {size:,} tokens" if size else "",
               f"Quota   {spec.quota}%" if spec.quota is not None else "", model,
               f"Effort   {clean(effort)}" if effort and (agent.token_adapter or model) else "", seen.get("why"))
