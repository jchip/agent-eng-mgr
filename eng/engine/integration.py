"""Set up this team's assistants with one lead command. Only members that run without the change restart."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Callable

from domain.assistants import member as assistant, profile
from domain.errors import No
from domain.job_gate import job_enforcement_enabled, jobs_enabled
from domain.notice import notice
from domain.team import called, lead_only
from engine.progress import completed
from store.state import discard, read, value

PENDING = "integration_restarts"    # {member: the launch record of the process that needs a restart}
OPTED = "integration_opt_in"          # {lead, agents, place}: a live loop of this place sets up these assistants again
FAILURES = (No, OSError, ValueError, subprocess.SubprocessError)
STATES = {"ready": "configured", "change": "would change", "changed": "changed", "absent": "not configured"}


def _configure(agent, apply, restore):
    from agents.integration_setup import configure
    return configure(agent, apply=apply, restore=restore)


def _summary(agent, folder, since):
    from agents.integration_check import summary
    return summary(agent, folder, since=since)


def _footer(agent):
    from agents.integration_setup import replaced_footer
    return replaced_footer(agent)


def _overrides(status_file):
    from agents.codex_provider import provider_overrides
    return provider_overrides(status_file)


def _relayed(pid):
    """Whether this process was launched with AEM's status relay. None when ps can't tell."""
    from agents.codex_provider import RELAY
    ps = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, errors="replace", timeout=10)
    return RELAY.name in ps.stdout if ps.returncode == 0 and ps.stdout.strip() else None


def _place(folder):
    """What must be the same when the loop repeats the lead's choice."""
    home = Path.home()
    return dict(folder=os.path.realpath(folder), checkout=str(Path(__file__).resolve().parents[2]), user=os.getuid(),
                home=str(home.resolve()), codex=os.path.realpath(os.environ.get("CODEX_HOME") or home / ".codex"))


@dataclass(frozen=True)
class IntegrationIO:
    team: Callable
    data: Callable
    folder: Callable
    placed: Callable
    records: Callable       # the verified launch records of team_launch
    owned: Callable
    restart: Callable       # member -> "restarted" or "deferred: why"
    configure: Callable = _configure
    summary: Callable = _summary
    overrides: Callable = _overrides
    relayed: Callable = _relayed
    footer: Callable = _footer      # assistant -> the settings file that replaces its footer, or None


@contextmanager
def _alone(folder, apply):
    if not apply:
        yield
        return
    with open(os.path.join(folder, "integrate.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise No("another aem team integrate is running") from None
        yield


def _agy_sign(m):
    """The command of a member without "agent" that points to agy, or None. A sign is no proof."""
    for key in ("state", "send", "answer_send", "restart"):
        words = " ".join(m.get(key) or ()).split()
        named = [os.path.basename(w) for before, w in zip(["", *words], words) if before not in ("--from", "--dir")]
        aem_sender = "type_line.py" in named and ("--prompt", ">") in zip(words, words[1:])
        if aem_sender or any(re.search(r"(?<![a-z0-9])agy(?![a-z0-9])", w, re.I) for w in named):
            return key
    return None


def run(io, who, apply=False, restore=False):
    lead_only(io.team(), who, "set up the assistants")
    with _alone(io.folder(), apply):
        if apply and restore:
            with io.data() as db:
                discard(db, OPTED)      # first, so that a refused restore also ends it
        job = Integration(io, apply, restore)
        lines = [line for agent in job.agents() for line in [*job.agent(agent), *job.footer(agent)]]
        lines += job.manual()
        if not restore:
            lines.append(job.hosting())
        if apply and not restore and not job.refused:
            with io.data() as db:
                value(db, OPTED, dict(lead=who, agents=job.agents(), place=_place(io.folder())))
    if job.refused:
        raise No("\n  ".join(["some assistants were refused" + (", the others are done" if apply else ""), *lines]))
    return "\n".join(lines if apply else ["PLAN, nothing was changed. To do it: --apply", *lines])


def _opted(io):
    """The lead's saved choice, only for a live loop."""
    with io.data() as db:
        return read(db, OPTED) if value(db, "mode") == "live" else None


def _again(io):
    """What was done, and what the lead must know as (mark, text) or None."""
    if not _opted(io):
        return None, None
    with _alone(io.folder(), True):
        chosen = _opted(io)             # a restore may have ended it meanwhile
        if not chosen:
            return None, None
        if chosen["place"] != _place(io.folder()) or chosen["lead"] not in io.team()["meta"]["lead"]:
            return "not checked, the lead, checkout, team folder, user or home is another one now", None
        job = Integration(io, True, False)
        lines = [line for agent in job.agents() if agent in chosen["agents"] for line in job.agent(agent)]
    wrong = job.refused + job.deferred
    return "\n".join(lines), ("NOW" if job.refused else "LATER", "; ".join(wrong)) if wrong else None


def startup(io, log, keep):
    """Repeat the lead's aem team integrate --apply once, before the first round. Only problems become a notice."""
    try:
        done, problem = _again(io)
    except Exception as e:              # the loop must start
        done, problem = None, ("NOW", f"{type(e).__name__}: {e}")
    now = time.time()
    if done:
        log(now, f"integrations: {done}")
    if problem:
        mark, text = problem
        with io.data() as db:
            keep(db, [notice(mark, f"integration startup {now}", None, None,
                             f"assistant setup at loop start: {text}. See aem team integrate", "lead")], now)


class Integration:
    def __init__(self, io, apply, restore):
        self.io, self.apply, self.restore = io, apply, restore
        self.cfg, self.refused, self.deferred = io.placed(io.team()), [], []
        members = self.cfg["members"]
        self.custom = [i for i, m in members.items()
                       if not assistant(m).external and any(m.get(k) for k in ("state", "send", "restart"))]
        self.members = {i: m for i, m in members.items() if i not in self.custom}
        launch = io.records()
        self.records = launch.get("panes", {})
        self.owned = {i for i, m in self.members.items() if m.get("pane") and io.owned(self.cfg, i, m["pane"])}
        with io.data() as db:
            saved = read(db, PENDING) or {}
        # A new process already has the change. An ended one keeps its record until its next launch.
        self.pending = {i: r for i, r in saved.items() if i in self.members and self.records.get(i) == r}
        self.returned = {i for i in self.pending if i in launch.get("relaunch", {})}

    def leads(self):
        agents = self.cfg["meta"].get("lead_agents", {})
        return {who: profile(agents.get(who)).name for who in self.cfg["meta"]["lead"]}

    def agents(self):
        return list(dict.fromkeys([*self.leads().values(), *(assistant(m).name for m in self.members.values())]))

    def hosting(self):
        if not jobs_enabled(self.cfg):
            return ("Hosted jobs are off. Set meta.shell_gate to a trusted synchronous command wrapper in "
                    "the output of aem config and apply it with aem config FILE --from LEAD. See notes/team-json.md.")
        if job_enforcement_enabled(self.cfg):
            return "Hosted jobs use meta.shell_gate. The lead opted in to background-work enforcement for this team."
        return ("Hosted jobs are in wrapper-only mode. meta.shell_gate may allow only command monitors. "
                "Background-work enforcement is off. After a successful test job, set meta.job_hosting to true "
                "to opt in. See notes/team-json.md.")

    def save(self):
        with self.io.data() as db:
            value(db, PENDING, self.pending)

    def agent(self, agent):
        mine = [i for i, m in self.members.items() if assistant(m).name == agent]
        running = {i: self.records[i] for i in mine if i in self.owned}
        try:
            state, since = self.io.configure(agent, False, self.restore)
            affected = dict(running) if state == "change" else {}
            provider, unwrapped = self.provider(mine, running) if agent == "codex" else ([], {})
            affected.update(unwrapped)
            if self.apply:
                self.pending.update(affected)
                self.save()         # before the settings change: a crash must not lose a restart
                if state == "change":
                    state, since = self.io.configure(agent, True, self.restore)
        except FAILURES as e:
            self.refused.append(f"{agent}: refused, {e}")
            return self.refused[-1:]
        wanted = {**self.pending, **affected}
        lines = [f"{agent}: {STATES.get(state, state)}", *provider, f"  signals of this project: {self.signals(agent, since)}"]
        lines += [f"  {called(self.cfg, i)} ({i}): {self.member(i, i in wanted)}" for i in mine
                  if i in wanted or self.members[i].get("pane") and i not in self.owned]
        lines += [f"  {who}: a lead, not restarted. A change starts with its next launch"
                  for who, kind in self.leads().items() if kind == agent]
        if agent == "codex" and not self.restore:
            lines.append("  Codex may ask to trust the hooks. Decide that yourself in Codex, AEM never approves it")
        return lines

    def manual(self):
        lines = []
        for i in self.custom:
            lines.append(f"{called(self.cfg, i)} ({i}): manual, a custom assistant")
            if not self.restore and (key := _agy_sign(self.cfg["members"][i])):
                lines.append(f'  warning: its {key} command points to agy, but its "agent" is not agy. AEM does not set up, read or restart it as agy. '
                             f'If it runs agy, add "agent": "agy" to {i} in the output of aem config, apply that with aem config FILE --from LEAD, '
                             "and run aem team integrate again")
        return lines

    def footer(self, agent):
        """Say what to check, not that it fails: whether AEM can read a custom footer depends on its text."""
        try:
            path = None if self.restore else self.io.footer(agent)
        except FAILURES:
            return []                   # the setup of this assistant already names an unreadable file
        if not path:
            return []
        seats = [who for who, kind in self.leads().items() if kind == agent] + [
            i for i, m in self.members.items() if assistant(m).name == agent]
        return [f"  warning: statusLine in {path} replaces {agent}'s own footer. AEM hands over work only when it can tell that {agent} is idle, "
                f"and a custom footer can hide that. While they rest, check that aem status shows {', '.join(seats)} as idle, not unreadable. "
                'If not, set "stack_with_default": true in statusLine, which keeps both. AEM never sets this option on an existing status line']

    def provider(self, mine, running):
        """Both built-in and custom status providers need AEM's relay at launch."""
        from agents.codex_provider import BUILTIN_PROVIDER
        if self.restore:
            return [], {}
        seats = mine or [who for who, kind in self.leads().items() if kind == "codex"]
        wrapped = {i: args for i in seats
                   if (args := self.io.overrides(os.path.join(self.io.folder(), "status", i + ".json")))}
        if any(BUILTIN_PROVIDER in args for args in wrapped.values()):
            text = "AEM built-in provider selected"
        else:
            text = "custom provider selected, AEM relays it" if wrapped else "Codex's own setting is kept"
        return [f"  status line: {text}"], {i: r for i, r in running.items() if i in wrapped and self.io.relayed(r["pid"]) is False}

    def signals(self, agent, since):
        try:
            return self.io.summary(agent, self.io.folder(), since)
        except FAILURES as e:
            return f"unknown, {e}"

    def member(self, who, wanted):
        if who not in self.owned and who not in self.returned:
            return ("manual, AEM cannot verify that it started this session. Restart it yourself if it is older than the change"
                    if self.members[who].get("pane") else "deferred: it is not running. A change starts with its next launch")
        if not self.apply:
            return "would retry in its original shell" if who in self.returned else "would restart when it is idle"
        try:
            fresh = self.io.records().get("panes", {}).get(who) != self.pending[who]
            result = "restarted" if fresh else self.io.restart(who)
            if result != "restarted" and who in self.io.records().get("relaunch", {}):
                result += ". Leave the original shell at its empty prompt and retry aem team integrate --apply" + (
                    " --restore" if self.restore else "")
        except FAILURES as e:
            result = f"deferred: {e}"
        if result == "restarted":
            del self.pending[who]
            self.save()
        else:
            self.deferred.append(f"{called(self.cfg, who)} ({who}): {result}")
        completed()
        return result
