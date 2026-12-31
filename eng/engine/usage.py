"""Sample each member's token counters once a round. Only the loop writes them."""
import os

from agents import usage_files
from domain.assistants import member
from domain.usage import day, day_start
from store.state import read, value


def sample(data, team, now):
    with data() as db:
        saved, seen = read(db, "token_use") or {}, read(db, "token_seen") or {}
        states = read(db, "states") or {}
    before = repr((saved, seen))
    sources = saved.get("sources", {})
    if saved.get("day") != day(now):
        for source in sources.values():
            source.update(total=[0, 0, 0], gap=False, lost=False)
        saved, seen = {"day": day(now), "since": now}, {}
    start, members, missing, current = day_start(now), team()["members"], {}, set()
    for who, has in members.items():
        agent, session = member(has).name, states.get(who, {}).get("session")
        if agent not in usage_files.SUPPORTED or not session:
            continue
        paths = usage_files.locate(agent, session)
        missing[who] = not paths
        current.update(paths)
        for path in paths:
            sources.setdefault(path, dict(usage_files.fresh(agent), who=who))
    for path, source in list(sources.items()):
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


def _totals(members, sources, missing):
    """Per member: the counts, or why there are none. A member without a counter never reads as zero."""
    found = {}
    for who, has in members.items():
        own = [s for s in sources.values() if s["who"] == who]
        if not own:
            found[who] = {"why": "no session file found" if member(has).name in usage_files.SUPPORTED
                          else "this assistant has no token counter that AEM reads"}
            continue
        why = [text for flag, text in (("behind", "still reading"), ("gap", "some records unreadable"),
                                       ("unread", "a session file is unreadable"), ("lost", "a session file was rewritten"))
               if any(s.get(flag) for s in own)]
        if missing.get(who):
            why.append("the current session file was not found")
        found[who] = {"total": [sum(s["total"][i] for s in own) for i in range(3)], "why": ", ".join(why)}
    return found
