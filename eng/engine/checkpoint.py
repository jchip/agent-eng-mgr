"""The lead asks a warm, idle member once to save. The loop's own save and clear path does the rest."""
from dataclasses import dataclass
from typing import Callable

from domain.assistants import member as assistant
from domain.errors import No
from domain.idle_cache import deadline
from domain.team import called, lead_only
from domain.values import ActionKind as Action
from store import loop_notices
from store.db import note
from store.state import value
from . import idle_rotation, wait_compact
from .eligibility import external_send_allowed
from .member_context import CHECKPOINTS, checkpoint_wanted
from .session_activity import fresh


@dataclass(frozen=True)
class Checkpoint:
    can_type: Callable
    never_type: Callable
    allowed: Callable           # a saved handoff may clear this session
    command: Callable
    hm: Callable

    def refusal(self, db, cfg, who, s, now):
        """Why no save can reach this member now, or None."""
        m = cfg["members"][who]
        end, _ = deadline(cfg, who, s or {})
        if value(db, "mode") != "live":
            return "the loop is not live"
        if m.get("out"):
            return "it is out"
        if not s or s.get("since") is None or not idle_rotation.screen_idle(s):
            return f"it is {(s or {}).get('state') or 'not seen yet'}, not idle with an empty input line"
        if not self.can_type(m):
            return "it needs manage_context, send and answer_send for a save" if assistant(m).external else "it needs send and answer_send for a save"
        if "env" in cfg and not external_send_allowed(db, cfg, who, m, s):
            return "its pane is not verified"
        if end is None:
            return "its cache expiry is unknown"
        if end <= now:
            return "its cache has expired"

    def progress(self, db, who, s, now):
        """What already happens to this session, or None. Nothing does while a failed reset blocks it."""
        phase = idle_rotation.entry(db, who).get("phase")
        if phase == "blocked":
            return None
        sent = loop_notices.latest_typed(db, who, Action.SAVE, Action.CLEAR, Action.COMPACT, Action.RESTART)
        if phase == "clearing" or self.allowed((value(db, "saved") or {}).get(who), s, now, db, who):
            return "Its handoff is saved, and AEM clears it"
        if sent >= s["since"]:
            return f"AEM sent it a context command at {self.hm(sent)}"
        if checkpoint_wanted(db, who, s):
            return "A save is requested already"

    def blocked(self, db, cfg, who, s):
        """What must come first in this member's own work, or None."""
        history, m = fresh(db, who, s), cfg["members"][who]
        if history or m.get("manage_context") and history is None:
            return "its session shows no work to save"
        if s.get("timer_end"):
            return "a timer of its own runs"
        if any(u["member"] == who and u.get("ended") for u in (value(db, "untils") or {}).values()):
            return "its log wait has ended, and it goes on with its task"
        if m.get("manage_context") and idle_rotation.entry(db, who).get("phase") == "blocked":
            return "an earlier reset was not verified. It must save a new handoff itself"
        return self.never_type(db, who, s["state"], what=Action.SAVE)

    def advice(self, db, cfg, who, s, now, risk):
        """What the lead can do about a large idle context, and why its wait gets no /compact."""
        return self._save_advice(db, cfg, who, s, now, risk) + wait_compact.explain(db, cfg, who, s, now)

    def _save_advice(self, db, cfg, who, s, now, risk):
        """Only while the cache is still warm."""
        if risk not in ("warm", "expiring"):
            return ""
        why = self.refusal(db, cfg, who, s, now)
        if not why and (going := self.progress(db, who, s, now)):
            return f" {going}."
        if why := why or self.blocked(db, cfg, who, s):
            return f" AEM can't save it now: {why}."
        return f" To save it while warm: {self.command('checkpoint', cfg['meta']['lead'][0])} {who}"

    def request(self, data, team, whose, placed, dead, now, lead, name):
        cfg = team()
        lead_only(cfg, lead, "ask for a checkpoint")
        who = whose(name)
        if who not in cfg["members"]:
            raise No(f"{name} is not a member. For the lead: aem compact")
        cfg = placed(cfg)
        with data() as db:
            s, title = (value(db, "states") or {}).get(who), called(cfg, who)
            why = "; ".join(dead(db)) or self.refusal(db, cfg, who, s, now)
            if not why and (going := self.progress(db, who, s, now)):
                return f"{going}. Nothing more is sent to {title}"
            if why := why or self.blocked(db, cfg, who, s):
                raise No(f"no checkpoint for {title}: {why}")
            value(db, CHECKPOINTS, {**(value(db, CHECKPOINTS) or {}), who: {"episode": idle_rotation.episode(who, s), "at": now}})
            note(db, lead, None, f"checkpoint {who}")
        return f"checkpoint requested. The next round asks {title} to save, if it is still idle in this session. After a valid handoff, AEM clears it"
