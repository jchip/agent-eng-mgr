"""What the dashboard reads from team chat. The caller gives a private copy of the database."""
import importlib
from dataclasses import dataclass
from typing import Callable, Optional

from domain.errors import No

PAGE = 30


@dataclass(frozen=True)
class Source:
    run: Optional[Callable]     # None: take engine.chat.run
    team: Callable
    copied: Callable            # a private copy of the database
    write: Callable             # one transaction on the real one


def service():
    """engine.chat.run, or None where this AEM has no chat."""
    try:
        return importlib.import_module("engine.chat").run
    except ModuleNotFoundError as e:
        if e.name != "engine.chat":
            raise
        return None


def refresh(view, source):
    """Chat for the view's identity. A fault stays on screen: its text may hold a message, so no log."""
    try:
        src = source()
        run = src.run or service()
        if run:
            cfg = src.team()
            with src.copied() as db:
                view.data = load(db, cfg, run, view)
    except Exception as e:
        view.notice = f"chat: {type(e).__name__}: {e}"        # the last good data stays


def perform(view, source):
    """Run what was asked for, each in its own transaction."""
    for who, op, kw in view.take():
        try:
            src = source()
            run, cfg = src.run or service(), src.team()
            with src.write() as db:
                result = run(db, cfg, who, op, **kw)
        except Exception as e:
            view.failed(op, str(e))
        else:
            view.succeeded(op, kw, result)


def people(cfg):
    leads = [{"id": who, "name": who, "role": "lead"} for who in cfg["meta"]["lead"]]
    return leads + [{"id": who, "name": m.get("name", who), "role": "member"} for who, m in cfg["members"].items()]


def load(db, cfg, run, view):
    """Fill the chat view for its identity. Reading marks nothing as read."""
    team = people(cfg)
    who = view.who if any(p["id"] == view.who for p in team) else team[0]["id"]
    data = {"who": who, "people": team, "names": {p["id"]: p["name"] for p in team}, "thread": None}
    data.update(run(db, cfg, who, "inbox"))
    data["rooms"] = run(db, cfg, who, "rooms")["rooms"]
    if view.want_unread:
        view.want_unread = False
        first = next((c for c in data["conversations"] if c["unread"]), None)
        if first:
            view.show(first["id"])
            view.selected["Chats"] = first["id"]
    if view.open:
        try:
            data["thread"] = _page(db, cfg, run, who, view)
        except No as e:
            view.close()
            view.notice = str(e)
    return data


def _page(db, cfg, run, who, view):
    def read():
        return run(db, cfg, who, "read", ref=view.open, limit=PAGE, **dict([view.page] if view.page else []))

    thread = read()
    if not thread["messages"] and view.page:
        older = view.page[0] == "before"
        view.page, view.scroll = (view.back, 0) if older else (None, 0)
        view.notice = "no older messages" if older else "newest messages"
        thread = read()
    return thread
