"""Sample each member's token counters once a round. Only the loop writes them."""
import os

from agents import usage_files
from domain.assistants import member
from domain.usage import day, day_start
from store.state import read, value


def _current(members, states, sources):
    """Only a unique current thread and rollout can add to a Codex member's count."""
    current, missing, claims = set(), {}, {}
    for who, has in members.items():
        agent, state = member(has).name, states.get(who, {})
        session = state.get("session")
        if agent == "codex":
            thread = state.get("_usage_session", session)
            if (not isinstance(thread, str) or not thread or (session and session != thread)
                    or state.get("state") not in ("idle", "busy", "waiting")):
                missing[who] = "the current thread is unverified"
                continue
            session = thread
        if agent not in usage_files.SUPPORTED or not session:
            continue
        paths = usage_files.locate(agent, session)
        if not paths:
            missing[who] = "the current session file was not found"
        elif agent == "codex" and len(paths) > 1:
            missing[who] = "multiple rollouts for the current thread"
        elif agent == "codex":
            claims.setdefault(paths[0], []).append(who)
        else:
            for path in paths:
                current.add(path)
                sources.setdefault(path, dict(usage_files.fresh(agent), who=who))
    for path, owners in claims.items():
        who = owners[0]
        if len(owners) > 1 or (path in sources and sources[path]["who"] != who):
            missing.update(dict.fromkeys(owners, "multiple members for the current thread"))
            continue
        current.add(path)
        sources.setdefault(path, dict(usage_files.fresh("codex"), who=who))
    return current, missing


def sample(data, team, now):
    with data() as db:
        if read(db, "mode") == "off":
            return                      # no fresh observations this round
        saved, seen = read(db, "token_use") or {}, read(db, "token_seen") or {}
        states = read(db, "states") or {}
    before = repr((saved, seen))
    sources = saved.get("sources", {})
    new_day = saved.get("day") != day(now)
    if new_day:
        for source in sources.values():
            source.update(total=[0, 0, 0], gap=False, lost=False)
        saved, seen = {"day": day(now), "since": now}, {}
    start, members = day_start(now), team()["members"]
    current, missing = _current(members, states, sources)
    for path, source in list(sources.items()):
        if path not in current and source["agent"] == "codex":
            if new_day:
                del sources[path]
            continue                    # retain today's count without following a previous thread
        try:
            if path not in current and os.path.getmtime(path) < start:
                del sources[path]       # an older session with nothing from today
                continue
            usage_files.scan(source, path, start, seen)
            source["unread"] = False
        except OSError:
            source["unread"] = True
    saved.update(sources=sources, members=_totals(members, sources, missing))
    if repr((saved, seen)) != before:
        with data() as db:
            value(db, "token_use", saved)
            value(db, "token_seen", seen)


def sample_or_log(data, team, log, /, now):
    try:
        sample(data, team, now)
    except Exception as error:      # a counter must never stop a round
        log(now, f"USAGE {type(error).__name__}")


def _totals(members, sources, missing):
    """Per member: the counts, or why there are none. A member without a counter never reads as zero."""
    found = {}
    for who, has in members.items():
        own = [s for s in sources.values() if s["who"] == who]
        if not own:
            why = ("no session file found" if member(has).name in usage_files.SUPPORTED
                   else "this assistant has no token counter that AEM reads")
            found[who] = {"why": missing.get(who, why)}
            continue
        why = [text for flag, text in (("behind", "still reading"), ("gap", "some records unreadable"),
                                       ("unread", "a session file is unreadable"), ("lost", "a session file was rewritten"))
               if any(s.get(flag) for s in own)]
        if missing.get(who):
            why.append(missing[who])
        found[who] = {"total": [sum(s["total"][i] for s in own) for i in range(3)], "why": ", ".join(why)}
    return found
