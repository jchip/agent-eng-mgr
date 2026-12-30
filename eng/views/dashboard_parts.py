"""Render the dashboard's member, task, machine, and activity rows."""
import re
import time

from domain import assistants
from domain.machine import holder_label
from domain.pane_wait import unsent
from domain.task import is_dependency_reason
from .cells import ago, cells, clean, cut
from .dashboard_layout import share
from .navigation import Row, Rows
from .timers import stamp

# Only signs with a consistent two-cell terminal width.
STATES = {"works": ("🟢", "working", "green"), "waits": ("⏳", "waiting", "yellow"),
          "free": ("💤", "idle", "cyan"), "out": ("🌙", "out", "dim")}
GROUPS = {"running": ("🏃", "running", "green"), "ready": ("📥", "ready", "cyan"), "after": ("🔗", "waiting", "yellow"),
          "red": ("🚨", "red", "red"), "held": ("🧊", "on hold", "dim"), "done": ("✅", "done today", "dim")}
TYPED = {"next": "👉", "clear": "🧹", "compact": "📦", "save": "💾", "rename": "🔖", "restart": "🔄", "stop": "🛑",
         "later": "⏰", "end-wait": "🔔"}


def group(t):
    if t["state"] == "RUNNING":
        return "running"
    if t["hold"]:
        return "held"
    if t["state"] == "READY":
        return "after" if is_dependency_reason(t["why"]) else "ready"
    return "red" if t["state"] == "RED" else None


def lead_part(s, now):
    rows = [[("💀 ", ""), (text, "red")] for text in s["dead"]]
    if gap := s.get("loop", {}).get("gap"):
        rows.append([("⏰ ", ""), (gap, "yellow")])
    lw = s.get("lead_wake") or {}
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
        rows.append([(sign, ""), (f"#{t['id']} ", "bold"), (s["called"].get(t["member"], "-"), colour),
                     (f" {ago(now - t['changed'])} {read} ", "dim"), (t["note"] or t["title"], colour)])
    for i, row in enumerate(rows):
        text = "".join(t for t, _ in row)
        rows[i] = Row(row, (row[0][0], row[1][0] if len(row) > 2 or row[0][0] == "💀 " else ""), "Needs the lead", text)
    if rows:
        return "🔥", "NEEDS THE LEAD", "alarm", str(len(rows)), rows
    return "🎉", "Nothing needs the lead", "green", "", []


def _inline_effort(seen):
    if seen.get("model") and seen.get("effort"):
        return " " + clean(seen["effort"])
    return ""


def _abbreviated(seen, agent):
    if not agent.token_adapter and seen.get("model_source") != "state":
        model = (seen.get("model") or "").removeprefix(assistants.profile().name + "-")
        return model + _inline_effort(seen)


def lead_rows(s, names, *, now=None, width=80, quota=None, wide=0):
    wake, rows = s["lead_wake"], []
    for name, pane in s.get("leads", {}).items():
        alarm = "gone" if pane and wake["lead_gone"] else "blocked" if wake["blocked"] else "unanswered" if wake["unanswered"] else ""
        count = wake["count"]
        seen = s.get("lead_context", {}).get(name, {})
        if "agent" not in seen and "context_left" in seen:
            seen = dict(seen, agent=assistants.LEGACY_PERCENT)
        background = seen.get("state") == "shell"
        status = {"busy": "works", "idle": "free", "shell": "free", "waiting": "waits"}.get(seen.get("state"))
        role = "" if name.lower() == "lead" else " (lead)"
        if background:
            role += " [bg]"
        inbox = [(f"{count} unread ", "yellow" if count else "dim"), (alarm, "red")]
        # Leave room for the selection marker, sign, inbox and context in compact rows.
        room = width - 6 - cells(role + inbox[0][0] + "🧠100% left")
        label = cut(name, min(cells(name), max(4, room), 22 if width >= 100 else 12)) + role
        if width >= 60:
            label = cut(label, max(names, cells(label)))
        details = [f"Pane   {pane or 'not configured'}", "Shared lead inbox", f"Unread   {count}",
                   f"Attempts   {wake['tries']}", f"Last attempt   {stamp(wake['last_at'])}" if wake["last_at"] else "",
                   alarm, wake.get("blocked_why")]
        if background:
            details.append("Background command running")
        rows.append(_member_row(("lead", name), f"Lead · {name}", label, seen, status, inbox, details,
                                at=seen.get("since"), now=now, width=width, quota=quota, wide=wide))
    return rows


def _model_segment(row, metrics, width, seen, wide, agent):
    abbreviated = _abbreviated(seen, agent)
    effort = _inline_effort(seen)
    # Leave space for the frame, selection marker, and model separator.
    room = width - sum(cells(clean(part)) for part, _ in row + metrics) - 7
    if agent.token_adapter and effort:
        full = cells(clean(seen["model"]) + effort)
        if full > room and (width < 80 or room < cells(effort) + 4):
            effort = ""  # A tight row keeps as much of the model as it can.
    model = clean(seen.get("model") or "") + effort if abbreviated is None else abbreviated
    size = cells(model) if abbreviated is None else wide
    if not size and width >= 60 and effort:
        size = cells(model)
    if size:
        if effort and cells(model) > room:
            if room < cells(effort) + 4:
                return None
            model = cut(model, room - cells(effort)) + effort
        if room > 0:
            return cut(model, min(size, room)) + " ", "blue"


def _context(seen, agent):
    used, left = seen.get("used"), seen.get("context_left")
    if seen.get("context_unknown") or (not used and agent.external):
        used = None
    if agent.percent and left is not None:
        return used, f"🧠{left}% left "
    return used, f"🧠{used // 1000:>4}k " if used is not None and not agent.percent else "🧠   - "


def _member_row(key, title, label, seen, status, tail, details, *, at, now, width, quota, wide, limit=None, risk=None):
    agent = assistants.member(seen)
    sign, word, colour = STATES.get(status, ("❔", "unknown", "dim"))
    if status == "gone":
        sign, word, colour = "👻", "gone", "red"
    lead = isinstance(key, tuple)
    row = [(("🧭" if lead else sign) + " ", ""), (label + " ", "bold")]
    if risk and risk["warn"]:
        row.append(("CACHE! ", "red" if risk["risk"] == "expired" else "yellow"))
    used, brain = _context(seen, agent)
    left = seen.get("quota")
    low = left is not None and quota is not None and left < quota
    battery = ("🆘" if low else "🔋") + (f"{left:>3.0f}% " if left is not None else "   - ")
    since = ago(now - at) if at and now is not None and word != "out" else "-"
    if seen.get("model_source") != "state":
        since = since.rjust(6)
    activity = [(cut(word, 8), colour), (since + " ", "dim")]
    metrics = [(brain, "red" if not agent.percent and limit and used is not None and used >= limit else ""),
               (battery, "red" if low else "")]
    if width < 60 and lead:
        # Keep unread count and context visible on the selected lead.
        row.append(tail[0])
        tail = tail[1:] + [(" ", "")] + activity
    else:
        metrics = activity + metrics
    model, effort = seen.get("model"), seen.get("effort")
    segment = _model_segment(row, metrics + tail if lead else metrics, width, seen, wide, agent)
    if segment:
        row.append(segment)
    return Row(row + metrics + tail, key, title, *details,
               f"Agent   {agent.label}" if agent.label else "",
               f"Context   {used:,} tokens" if used is not None else "",
               f"Context remaining   {seen['context_left']}%" if agent.percent and seen.get("context_left") is not None else "",
               f"Quota   {left}%" if left is not None else "", model,
               f"Effort   {clean(effort)}" if effort and (agent.token_adapter or model) else "", seen.get("why"))


def members_part(s, now, width, *, quota, lead_rows=lead_rows):
    names = min(max([cells(clean(n)) for n in s["names"].values()] or [4]), 22 if width >= 100 else 12)
    states = [s["states"].get(w) or {} for w in s["members"]] + list(s.get("lead_context", {}).values())
    wide = max((cells(_abbreviated(s, assistants.member(s)) or "") for s in states), default=0) if width >= 100 else 0
    rows = lead_rows(s, names, now=now, width=width, quota=quota, wide=wide)
    title = {t["id"]: t["title"] for t in s["tasks"]}
    for who, has in s["members"].items():
        seen, plain = s["states"].get(who) or {}, s["plain"][who]
        status = re.split(r"[ :,]", plain)[0]
        if seen.get("state") == "gone" and who not in s["out"]:
            status = "gone"
        at = s.get("activity_since", {}).get(who, seen.get("since"))
        text = "; ".join(f"#{n} {title[n]}" for n in has) or plain
        if has and status == "waits" and plain.startswith("waits, could take side task "):
            text = plain.removeprefix("waits, ")
        elif has and status == "waits" and width >= 100:
            text = f"{clean(text)[:30].rstrip()} · {plain}"
        risk = s.get("idle_cache", {}).get(who)
        details = [plain, text if has else "", risk["message"] if risk else "", s["out"].get(who)]
        if role := s.get("model_roles", {}).get(who):
            if not seen.get("model"):
                seen = {**seen, "model": role["model"]}
            details.append(f"Seniority   {role['seniority']}")
            if role["family_rank"] == "unknown" and role["seniority"] != "unknown":
                details.append("Unknown model family")
        rows.append(_member_row(who, f"Member · {s['names'][who]}", cut(s["names"][who], names), seen, status,
                                [(text, "" if has else "dim")], details, at=at, now=now, width=width, quota=quota, wide=wide,
                                limit=s["context"].get(who), risk=risk))
    return "👥", "Members", "blue", "", rows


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
        parts = [(GROUPS[g][0] + " ", ""), (f"#{t['id']:<4} P{t['priority']} ", GROUPS[g][2]),
                 (f"{tail} · " if g == "after" else "", "yellow"), (t["title"], "dim" if g == "done" else ""),
                 (more, "blue"), (f" ({tail})" if tail and g != "after" else "", "dim")]
        return Row(parts, t["id"], f"Task #{t['id']} · {t['state']}", t["title"],
                   f"Priority {t['priority']}   {t['kind']}   {t['level']}", who,
                   t["done_when"], t.get("why") or t["note"], t["job"],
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
