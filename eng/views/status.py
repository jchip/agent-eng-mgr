"""Render a text status from a supplied snapshot."""
from domain import assistants
from domain.machine import holder_label
from domain.model_roles import UNKNOWN
from .context import context_counts, context_metrics
from .timed import terminal_text


def _model_effort(seen):
    return " ".join(terminal_text(seen[key]).replace("\n", " ").replace("\t", " ")
                    for key in ("model", "effort") if seen.get(key))


def _exact(seen):
    _, size = context_metrics(seen)
    return [f"context {label} {n:,} tokens" for label, n in context_counts(seen).items()] + (
        [f"context window {size:,} tokens"] if size else [])


def _member_context(seen, role, *, lead=False):
    used = None if seen.get("context_unknown") else seen.get("used")
    agent = assistants.member(seen)
    remaining, _ = context_metrics(seen)
    if agent.percent:
        context = "  ".join([f"{remaining}% left" if remaining is not None else "-", *_exact(seen)])
    elif agent.token_adapter:
        metric = f"{used // 1000:>4}k" if used else "-"
        if remaining is not None:
            metric = f"{remaining}% context left" if lead else f"{remaining}% left"
        items = [metric, *_exact(seen), agent.label]
        items.extend(terminal_text(seen[key]) for key in ("model", "effort") if seen.get(key))
        if (quota := seen.get("quota")) is not None:
            items.append(f"quota {quota:g}%")
        context = "  ".join(items)
    else:
        context = "  ".join([f"{used // 1000:>4}k" if used is not None else "-",
                             *([f"{remaining}% left"] if remaining is not None else []), *_exact(seen)])
    if seen.get("model_source") == "state" and not agent.token_adapter:
        context += "  " + terminal_text(seen["model"])
    elif (not agent.external or (agent.percent and role)) and seen.get("model"):
        context += "  " + _model_effort(seen)
    if role and not seen.get("model"):
        context += "  " + terminal_text(role["model"])
    return context


def members(s, title, hm):
    out = []
    for name, pane in s.get("leads", {}).items():
        lead = s.get("lead_context", {}).get(name, {})
        agent = assistants.member(lead)
        if agent.token_adapter:
            context = "  " + _member_context(lead, None, lead=True)
        else:
            left, _ = context_metrics(lead)
            context = "".join("  " + item for item in [*([f"{left}% context left"] if left is not None else []), *_exact(lead)])
        if lead.get("state") == "shell":
            context += "  idle (background command running)"
            if not lead.get("context_unknown") and (used := lead.get("used")) is not None:
                context += f"  {used // 1000}k context"
        if not agent.external and lead.get("model"):
            context += "  " + _model_effort(lead)
        unavailable = s["lead_wake"].get("cache_unavailable", {}).get(name)
        if unavailable:
            context += f"  {unavailable}"
        out.append(f"  {name:<18}lead  {pane or 'no pane'}  {s['lead_wake']['count']} unread{context}")
    for who, has in s["members"].items():
        seen = s["states"].get(who)
        role = s.get("model_roles", {}).get(who)
        look = f"{seen['state'] + ' ':<8}{_member_context(seen, role)}  " if seen else ""
        work = "; ".join(title[n] for n in has) or "-"
        tags = []
        if role and not seen:
            tags.append(terminal_text(role["model"]))
        if role and role["family_rank"] == UNKNOWN and role["seniority"] != UNKNOWN:
            tags.append("unknown model family")
        if who in s["out"]:
            tags.append(f"out: {s['out'][who]}")
        if who in s.get("idle_ok", {}):
            q = s["idle_ok"][who]
            tags.append(f"idle-ok since {hm(q['since'])} until {hm(q['until'])}: {q['why']}")
        if who in s.get("rest", {}):
            tags.append(f"rests until {hm(s['rest'][who])}")
        tag = f" ({'; '.join(tags)})" if tags else ""
        out.append(f"  {s['names'][who]:<18}{look}{work}{tag}")
        out.append(f"      {s['plain'][who]}")
        if risk := s.get("idle_cache", {}).get(who):
            out.append(f"      {risk['message']}")
    return out


def machines(s, hm):
    out = []
    for m, u in s["machines"].items():
        until = f" until {hm(u['until'])}" if u["until"] else ""
        if u["task"]:
            tail = f"{holder_label(u['task'])}{until}" + (f" (busy: {u['busy']})" if u.get("busy") else "")
        elif u.get("hold"):
            tail = f"held{until}: {u['hold']}" + (f" (busy: {u['busy']})" if u.get("busy") else "")
        elif u.get("busy"):
            tail = f"busy: {u['busy']}"
        else:
            tail = "free"
        observed = u.get("observation")
        if observed:
            reach = observed["reachability"]
            usage = "in use by " + observed["in_use_by"] if observed["in_use"] else "free" if reach == "reachable" else "use unknown"
            tail = (tail + "; reported " if u["task"] or u.get("hold") or u.get("busy") else "") + f"{reach}, {usage}"
            if observed.get("conflict"):
                tail += " (conflicting reports)"
        out.append(f"  {m:<18}{tail}")
    return out


def render(s, hm, away):
    title = {t["id"]: f"{t['id']} {t['title'][:60]}" for t in s["tasks"]}
    out = [f"{s['project']}, loop {s['loop']['mode']}, last round {hm(s['loop']['beat']) or 'never'}"]
    out += s["dead"] + ["MEMBERS"]
    out += members(s, title, hm)
    if away:
        out.append(away)
    out.append("TASKS")
    for t in s["tasks"]:
        if t["state"] != "RUNNING":
            why = f" ({t['why'][:80]})" if t["why"] else ""
            out.append(f"  {t['state']:<6}{t['id']:>5} P{t['priority']} {t['title'][:60]}{why}")
    out += [f"  {s['ended'].get('DONE', 0)} done, {s['ended'].get('DROPPED', 0)} dropped", "MACHINES"]
    out += machines(s, hm)
    return "\n".join(out)
