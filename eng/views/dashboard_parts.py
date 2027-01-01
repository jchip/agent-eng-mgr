"""Render the dashboard's member, task, machine, and activity rows."""
import re
import time

from domain import assistants
from domain.machine import holder_label
from domain.pane_wait import unsent
from domain.task import is_dependency_reason, review_status
from domain.values import PANE
from .agy_quota import quota_rows
from .cells import ago, cells, clean
from .context import model_parts
from .dashboard_layout import share
from .jobs import job_lead_rows
from .member_columns import RowSpec, cap_label, columns, context_value, name_cap, render_row
from .navigation import Row, Rows
from .timers import stamp

# Only signs with a consistent two-cell terminal width.
STATES = {"works": ("🟢", "working", "green"), "waits": ("⏳", "waiting", "yellow"),
          "free": ("💤", "idle", "cyan"), "out": ("🌙", "out", "dim")}
ASSISTANTS = {"codex": ("🌀", "Codex"), "claude": ("🔶", "Claude Code"), "agy": ("✨", "agy")}
# An adapter knows no tasks, so its states map to the words of a member or lead without one.
ADAPTER_STATES = {"busy": "works", "idle": "free", "shell": "free", "waiting": "waits", "gone": "gone"}
LEAD, REMOTE = " 🧭", " 🌐"
GROUPS = {"running": ("🏃", "running", "green"), "ready": ("📥", "ready", "cyan"), "after": ("🔗", "waiting", "yellow"),
          "red": ("🚨", "red", "red"), "held": ("🧊", "on hold", "dim"), "done": ("✅", "done today", "dim")}
TYPED = {"next": "👉", "clear": "🧹", "compact": "📦", "save": "💾", "rename": "🔖", "restart": "🔄", "stop": "🛑",
         "later": "⏰", "end-wait": "🔔"}


def group(t):
    if t["state"] == "RUNNING":
        return "running"
    if t["hold"]:
        return "held"
    if t["state"] == "NOGO":
        return "after" if t["repair"] else None
    if t["state"] == "READY":
        return "after" if is_dependency_reason(t["why"]) else "ready"
    return "red" if t["state"] == "RED" else None


def lead_part(s, now):
    rows = [[("💀 ", ""), (text, "red")] for text in s["dead"]]
    if gap := s.get("loop", {}).get("gap"):
        rows.append([("⏰ ", ""), (gap, "yellow")])
    lw = s.get("lead_wake") or {}
    for who, reset in lw.get("resets", {}).items():
        if problem := reset.get("problem"):
            rows.append([("🚫 ", ""), (f"{who}: lead reset stalled. {problem}", "red")])
    for who, reason in s.get("refresh_failed", {}).items():
        rows.append([("🚫 ", ""), (s["called"][who], "bold"), (" " + reason, "red")])
    for who, reason in lw.get("cache_unavailable", {}).items():
        rows.append([("🚫 ", ""), (f"{who}: {reason}", "red")])
    for who, left in lw.get("low_context", {}).items():
        rows.append([("🧠 ", ""), (who, "bold"), (f" has only {left}% context left. Save its work, then compact or start fresh", "yellow")])
    if lw.get("lead_gone"):
        rows.append([("👻 ", ""), (f"Lead pane {lw.get('pane') or ''} is gone or its agent has ended", "red")])
    if lw.get("unanswered"):
        n, age = lw["count"], ago(now - lw["oldest"])
        rows.append([("🔕 ", ""), (f"Lead doesn't answer ({lw['tries']} tries, {n} notice{'s' if n != 1 else ''} waiting, oldest {age})", "red")])
    if lw.get("blocked"):
        n, age = lw["count"], ago(now - lw["blocked_since"])
        why = lw.get("blocked_why") or "unknown reason"
        rows.append([("🚫 ", ""), (f"Can't wake lead for {age} ({n} notice{'s' if n != 1 else ''} waiting): {why}", "red")])
    for who, seen in s["states"].items():
        if seen.get("state") == "waiting" and who in s["members"] and who not in s["out"]:
            rows.append([("💬 ", ""), (s["called"][who], "bold"), (f" has {unsent(seen) or 'an open dialog in its window'}", "yellow")])
    for t in s["lead"]:
        read = (time.strftime("read %H:%M", time.localtime(t["read_at"])) + f" {t['read_count']}x"
                if t.get("read_at") is not None else "unread")
        sign, colour = ("❓ ", "yellow") if t["state"] == "WAITS" else ("🚨 ", "red")
        if t["state"] == "NOGO":
            sign, colour = "NO GO ", "yellow"
        rows.append([(sign, ""), (f"#{t['id']} ", "bold"), (s["called"].get(t["member"], "-"), colour),
                     (f" {ago(now - t['changed'])} {read} ", "dim"), (t["note"] or t["title"], colour)])
    rows.extend(job_lead_rows(s, now))
    for i, row in enumerate(rows):
        text = "".join(t for t, _ in row)
        rows[i] = Row(row, (row[0][0], row[1][0] if len(row) > 2 or row[0][0] == "💀 " else ""), "Needs the lead", text)
    if rows:
        return "🔥", "NEEDS THE LEAD", "alarm", str(len(rows)), rows
    return "🎉", "Nothing needs the lead", "green", "", []


def _identified(s, kind, who, seen):
    """(the reading, its assistant). The settings fill in what the reading does not say. An older snapshot has no settings,
    and there a reading without a name is that of Claude Code. None: nobody knows. A model or member name is no evidence."""
    settings = s.get("adapters", {}).get(kind, {})
    name = seen.get("agent") or (settings[who]["assistant"] if who in settings else assistants.profile().name if seen else None)
    return dict(seen, agent=name) if name and not seen.get("agent") else seen, name


def _row_spec(key, title, label, mark, seen, assistant, status, tail, details, *, at, now, quota, limit=None, risk=None):
    agent = assistants.member(seen)
    sign, name = ASSISTANTS.get(assistant, ("🤖", agent.label if assistant else "unknown"))
    status_sign, word, colour = ("👻", "gone", "red") if status == "gone" else STATES.get(status, ("❔", "unknown", "dim"))
    lead = isinstance(key, tuple)
    badge = ("CACHE! ", "red" if risk["risk"] == "expired" else "yellow") if risk and risk["warn"] else None
    used, brain_val = context_value(seen, agent)
    brain_colour = "red" if not agent.percent and limit and used is not None and used >= limit else ""
    left = seen.get("quota")
    low = left is not None and quota is not None and left < quota
    battery_sign = "🆘" if low else "🔋"
    quota_val = f"{left:>3.0f}%" if left is not None else "   -"
    since = ago(now - at) if at and now is not None and word != "out" else "-"
    raw_model = clean(seen.get("model") or "")
    exact = agent.token_adapter or seen.get("model_source") == "state"
    model = raw_model if exact else raw_model.removeprefix(assistants.profile().name + "-")
    model, effort = model_parts(model, clean(seen.get("effort") or ""))
    tail_cells = sum(cells(clean(t)) for t, _ in tail) if lead else 0
    return RowSpec(key, title, lead, sign, name, label, mark, badge, model, effort, exact,
                   status_sign, word, colour, since, used, "🧠", brain_val, brain_colour, left, low, battery_sign,
                   quota_val, tail, tail_cells, details, agent, seen)


def _lead_label(name, background, room, limit):
    """The mark already tells that it is a lead. So its role never cuts a short name. The background sign can."""
    role, bg = "" if name.lower() == "lead" else " (lead)", " [bg]" if background else ""
    role = next((text for text, need in ((role + bg, min(cells(clean(name)), 12)), (bg, 4)) if room - cells(text) >= need), "")
    return cap_label(name, role, min(limit, max(4, room - cells(role))) + cells(role))


def _lead_specs(s, width, now, quota):
    wake, specs = s["lead_wake"], []
    for name, pane in s.get("leads", {}).items():
        alarm = "gone" if pane and wake["lead_gone"] else "blocked" if wake["blocked"] else "unanswered" if wake["unanswered"] else ""
        count = wake["count"]
        seen = s.get("lead_context", {}).get(name, {})
        if "agent" not in seen and "context_left" in seen and name not in s.get("adapters", {}).get("leads", {}):
            seen = dict(seen, agent=assistants.LEGACY_PERCENT)
        seen, assistant = _identified(s, "leads", name, seen)
        background = seen.get("state") == "shell"
        status = {"busy": "works", "idle": "free", "shell": "free", "waiting": "waits"}.get(seen.get("state"))
        unread = f"{count} unread"
        inbox = [(unread + (" " if alarm else ""), "yellow" if count else "dim"), (alarm, "red")]
        room = name_cap(width) if width >= 60 else width - 9 - cells(unread + " 🧠" + context_value(seen, assistants.member(seen))[1])
        label = _lead_label(name, background, room - cells(LEAD), 22 if width >= 100 else 12)
        details = [f"Pane   {pane or 'not configured'}", "Shared lead inbox", f"Unread   {count}",
                   f"Attempts   {wake['tries']}", f"Last attempt   {stamp(wake['last_at'])}" if wake["last_at"] else "",
                   alarm, wake.get("blocked_why"), "Background command running" if background else ""]
        if reset := wake.get("resets", {}).get(name):
            details.append(f"Lead reset   {reset['phase']}")
            for step, key, at in (("Clear", "before", "clear_at"), ("Restore", "after", "restore_at")):
                if reset.get(at):
                    details.append(f"{step}   {stamp(reset[at])}   {reset[key + '_text']}")
            if problem := reset.get("problem") or reset.get("waiting"):
                details.append(problem)
        specs.append(_row_spec(("lead", name), f"Lead · {name}", label, LEAD, seen, assistant, status, inbox, details,
                               at=seen.get("since"), now=now, quota=quota))
    return specs


def _member_spec(who, name, seen, assistant, status, tail, details, width, *, mark="", **more):
    """The mark is only in the row. The title keeps the plain name."""
    label = cap_label(name, "", (22 if width >= 100 else 12) - cells(mark))
    return _row_spec(who, f"Member · {name}", label, mark, seen, assistant, status, tail, details, **more)


def _member_specs(s, width, now, quota):
    title = {t["id"]: t["title"] for t in s["tasks"]}
    specs = []
    for who, has in s["members"].items():
        seen, plain = s["states"].get(who) or {}, s["plain"][who]
        seen, assistant = _identified(s, "members", who, seen)
        status = "gone" if seen.get("state") == "gone" and who not in s["out"] else re.split(r"[ :,]", plain)[0]
        at = s.get("activity_since", {}).get(who, seen.get("since"))
        text = "; ".join(f"#{n} {title[n]}" for n in has) or plain
        if has and status == "waits" and plain.startswith("waits, could take side task "):
            text = plain.removeprefix("waits, ")
        elif has and status == "waits" and width >= 100:
            text = f"{clean(text)[:30].rstrip()} · {plain}"
        risk = s.get("idle_cache", {}).get(who)
        details = [plain, text if has else "", risk["message"] if risk else "", s["out"].get(who)]
        if failed := s.get("refresh_failed", {}).get(who):
            details.append(failed)
        if link := s.get("remote", {}).get(who):
            text = f"{link['host']} {link['presence']} via {link['connector']} · {text}"
            details.append(text)
        if role := s.get("model_roles", {}).get(who):
            if not seen.get("model"):
                seen = {**seen, "model": role["model"]}
            details.append(f"Seniority   {role['seniority']}")
            if role["family_rank"] == "unknown" and role["seniority"] != "unknown":
                details.append("Unknown model family")
        specs.append(_member_spec(who, s["names"][who], seen, assistant, status, [(text, "" if has else "dim")], details, width,
                                  mark=REMOTE if link else "", at=at, now=now, quota=quota, limit=s["context"].get(who), risk=risk))
    return specs


def _adapter_spec(who, row, width):
    """Only known fields of the right type reach the row. What an adapter did not report stays empty."""
    text = lambda key: clean(row[key]) if isinstance(row.get(key), str) else ""
    number = lambda key: row[key] if type(row.get(key)) is int and row[key] > 0 else None
    agent = text("assistant") if text("assistant") in assistants.PROFILES else None
    state = text("state")
    seen = {key: value for key, value in dict(agent=agent, model=text("model"), effort=text("effort"), used=number("used"),
                                              context_left=row.get("percent")).items() if value not in (None, "")}
    delivery = f"delivery {row['delivery']}" if row.get("delivery") in ("pending", "uncertain") else ""
    waiting = " · ".join(filter(None, (delivery, "request pending" if row.get("pending") is True else "")))
    background = "background command running" if state == "shell" else ""
    pane = text("pane") if PANE.fullmatch(text("pane")) else ""
    details = [f"State   {state or 'unreadable'}", waiting,
               f"PID   {number('pid')}" if number("pid") else "", f"Pane   {pane}" if pane else ""]
    return _member_spec(who, text("name") or who, seen, agent, ADAPTER_STATES.get(state),
                        [(waiting + (" " if waiting and background else ""), "yellow"), (background, "dim")], details, width,
                        at=None, now=None, quota=None)


def lead_rows(s, names, *, now=None, width=80, quota=None, wide=0, layout=None):
    specs = _lead_specs(s, width, now, quota)
    cols = layout or columns(specs, width, min_name=names)
    return [render_row(spec, cols) for spec in specs]


def members_part(s, now, width, *, quota, lead_rows=lead_rows, frame=False):
    leads = _lead_specs(s, width, now, quota)
    members = _member_specs(s, width, now, quota)
    cols = columns([*leads, *members], width, frame=frame)
    rows = lead_rows(s, cols.name, now=now, width=width, quota=quota, wide=cols.base, layout=cols)
    rows.extend(render_row(spec, cols) for spec in members)
    seen = [*((("lead", name), name, s.get("lead_context", {}).get(name, {})) for name in s.get("leads", {})),
            *((who, s["names"][who], s["states"].get(who) or {}) for who in s["members"])]
    limits, warns = quota_rows(seen, now, width)
    rows = [shown for row in rows for shown in (row, limits.get(row.key)) if shown is not None]
    return _members_pane(rows, "🚨 weekly limit" if warns else "")


def _members_pane(rows, more=""):
    return "👥", "Members", "blue", more, rows


def adapter_members_part(rows, width, *, frame=False):
    """The same pane for the members of one adapter: {member: a row of adapter.models() or remote_display.member()}."""
    specs = [_adapter_spec(who, row, width) for who, row in rows.items()]
    cols = columns(specs, width, frame=frame)
    return _members_pane([render_row(spec, cols) for spec in specs])


def tasks_part(s, now, width, *, group=group, share=share):
    """Keep a fair open-work summary and an unabridged list for navigation."""
    groups = {g: [] for g in GROUPS}
    for t in s["tasks"]:
        if g := group(t):
            groups[g].append(t)
    groups["done"] = s["done"]
    open_groups = [ts for g, ts in groups.items() if g != "done"]
    items = [t for ts in groups.values() for t in ts]

    def preview(count):
        got = share([len(ts) for ts in open_groups], count)
        visible = [t for ts, n in zip(open_groups, got) for t in ts[:n]]
        return visible + groups["done"][:count - len(visible)]

    def render(t):
        g = "done" if t["state"] == "DONE" else group(t)
        who = s["called"].get(t["member"]) if g in ("running", "red", "done") else None
        more = f" 👤 {who}" if who else ""
        tail = t.get("why") if g in ("ready", "after", "held") else ago(now - t["changed"]) if g in ("running", "done") else t["note"]
        verdict = review_status(t) if t.get("verdict") else ""
        prefix = t["why"] if t.get("unattended") else verdict or (tail if g == "after" else "")
        parts = [(GROUPS[g][0] + " ", ""), (f"#{t['id']:<4} P{t['priority']} ", GROUPS[g][2]),
                 (f"{prefix} · " if prefix else "", "yellow"), (t["title"], "dim" if g == "done" else ""),
                 (more, "blue"), (f" ({tail})" if tail and g != "after" else "", "dim")]
        return Row(parts, t["id"], f"Task #{t['id']} · {t['state']}", t["title"],
                   f"Priority {t['priority']}   {t['kind']}   {t['level']}", who,
                   t["done_when"], verdict, t["note"] if verdict else t.get("why") or t["note"], t["job"],
                   f"Due   {stamp(t['due'])}" if t["due"] else "")
    rows = Rows(items, render, preview=preview)
    counts = "  ".join(f"{sign} {len(groups[g])}" + (f" {word}" if width >= 100 else "") for g, (sign, word, _) in GROUPS.items())
    return "📋", "Tasks", "cyan", counts, rows


def machines_part(s, *, hm):
    member, rows, free = {t["id"]: s["called"].get(t["member"]) for t in s["tasks"]}, [], []
    used, reported_free = 0, 0
    for name, m in s["machines"].items():
        until = f" until {hm(m['until'])}" if m["until"] else ""
        observed = m.get("observation")
        if observed:
            reach = observed["reachability"]
            external = ("in use by " + observed["in_use_by"] if observed["in_use"] else
                        "free" if reach == "reachable" else "use unknown")
            report = f"{reach}, {external}" + (" (conflicting reports)" if observed.get("conflict") else "")
        else:
            report = ""
        if m["task"]:
            who = member.get(m["task"])
            rows.append([("🔒 ", ""), (name, "bold"), (f" 👤 {who}" if who else "", "blue"), (f" {holder_label(m['task'])}{until}", "")])
        elif m["hold"]:
            rows.append([("✋ ", ""), (name, "bold"), (f" held{until}: {m['hold']}", "yellow")])
        elif m["busy"]:
            rows.append([("🚧 ", ""), (name, "bold"), (f" busy: {m['busy']}", "yellow")])
        elif observed:
            rows.append([("💻 ", ""), (name, "bold"), (" " + report, "")])
            used += int(observed["in_use"])
            reported_free += int(not observed["in_use"] and observed["reachability"] == "reachable")
            rows[-1] = Row(rows[-1], name, "Machine · " + name, report)
            continue
        else:
            free.append(name)
            continue
        used += 1
        if report:
            rows[-1].append((" · reported " + report, "dim"))
        rows[-1] = Row(rows[-1], name, "Machine · " + name, "".join(t for t, _ in rows[-1]), m.get("busy"))
    if free:
        rows.append(Row([("🆓 ", ""), (", ".join(free), "green")], "free", "Free machines", *free))
    return "💻", "Machines", "yellow", f"{used} in use, {len(free) + reported_free} free", rows


def typed_part(s):
    def render(n):
        parts = [(TYPED.get(n["types"], "🤖") + " ", ""), (time.strftime("%H:%M ", time.localtime(n["typed"])), "dim"),
                 (f"{n['types']} ", "cyan"), (s["called"].get(n["member"], n["member"] or "-"), "bold"),
                 (f" #{n['task']}" if n["task"] else "", ""), (f" {n['text']}", "dim")]
        return Row(parts, n["id"], f"Typed · {n['types']}", stamp(n["typed"]), n["member"],
                   f"Task #{n['task']}" if n["task"] else "", n["text"])
    rows = Rows(s["typed"], render)
    return "🤖", "Typed", "blue", "" if rows else "nothing yet", rows
