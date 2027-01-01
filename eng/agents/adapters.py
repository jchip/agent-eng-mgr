"""Trusted observation and lead delivery adapters."""

from hashlib import sha256
import os
import re
import subprocess
from dataclasses import dataclass, field
from functools import partial
from typing import Callable, Mapping, Optional

from agents import agy_delivery, agy_lead, agy_snapshot, codex_snapshot, resume, terminal_read, tool_calls
from agents.agy import _agy_merge, _agy_nonempty, agy_state
from agents.codex import codex_empty, codex_state
from agents.codex_hook import observed as hook_observer
from agents.codex_layout import LAUNCH_OPTIONS, native_prompt, observed_frame
from agents.codex_snapshot import observed_metrics
from agents.codex_provider import provider_overrides
from domain.assistants import PROFILES, Profile, profile
from domain.errors import ValidationError
from domain.values import FixedLine


_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_LEADING_SGR = re.compile(r"(?:\x1b\[[0-9;]*m)*")
_STYLE_FIELD = re.compile(r"(?:38|48|58);(?:2;[0-9]+;[0-9]+;[0-9]+|5;[0-9]+)|[0-9]+")


def _has_style(row, required):
    flags = set()
    for change in _SGR.findall(_LEADING_SGR.match(row)[0]):
        for field in _STYLE_FIELD.findall(change or "0"):
            if field in ("0", "22"):
                flags.clear()
            elif field in ("1", "2"):
                flags.add(field)
    return required <= flags


def _pane_activity(tmux, cfg, pane, text, history, start, message, attributes, history_size=None):
    """Keep positive evidence from visible turns. Absence needs a visible start and a known layout."""
    prompts = {i: body for i in range(len(history)) if (body := message(history, i)) is not None}
    lead_checkpoint = {}
    if prompts:
        try:
            styled = terminal_read.capture(tmux, cfg, pane, styled=True)
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if styled is None or _SGR.sub("", terminal_read.without_links(styled)).rstrip() != text.rstrip():
            return {}  # The two captures must be the same frame.
        rows = styled.splitlines()
        i = max(prompts)
        following = history[i + 1] if i + 1 < len(history) else ""
        if pane in cfg["meta"].get("lead_panes", {}).values() and _has_style(rows[i], attributes):
            if not following.startswith("  ") and (prompt := FixedLine.lead_checkpoint_prompt(prompts[i])):
                lead_checkpoint["lead_checkpoint_prompt"] = prompt
            if history_size is not None:
                # The prompt's position in scrollback distinguishes repeated text. Keep only a digest.
                wrapped = [prompts[i]]
                for row in history[i + 1:]:
                    if not row.startswith("  ") or not row.strip():
                        break
                    wrapped.append(row)
                lead_checkpoint["reset_turn"] = [history_size + i, sha256("\n".join(wrapped).encode()).hexdigest()]
        for i, body in prompts.items():
            if not _has_style(rows[i], attributes):
                start = None
                continue
            following = history[i + 1] if i + 1 < len(history) else ""
            if following.startswith("  ") and body.startswith(("Run:", "/")):
                start = None  # A wrapped command cannot be classified as an exact fixed line.
            elif body not in ("", "/resume") and not FixedLine.is_fixed(body):
                return {"user_prompt": True, **lead_checkpoint}
    if start is not None and all(not row.strip() or i in prompts
                                 or (i + 1 in prompts and set(row) == {"─"})
                                 for i, row in enumerate(history) if i >= start):
        return {"user_prompt": False, **lead_checkpoint}
    return lead_checkpoint


@dataclass(frozen=True)
class ProbeIO:
    tmux: Callable
    session: Callable
    pane_probes: Mapping[str, Callable] = field(default_factory=dict)

    @classmethod
    def with_pane_probes(cls, tmux, session, agy, codex):
        """Keep callers that pass their own built-in pane probes working."""
        return cls(tmux, session, {"agy": agy, "codex": codex})


def _sender_args_valid(script, options):
    return (isinstance(script, str) and bool(script) and "\0" not in script
            and not os.path.isabs(script) and ".." not in script.split(os.sep)
            and isinstance(options, tuple) and all(isinstance(arg, str) and "\0" not in arg for arg in options))


@dataclass(frozen=True)
class LeadSender:
    script: str
    options: tuple
    failure: Callable

    def valid(self):
        return _sender_args_valid(self.script, self.options) and callable(self.failure)


@dataclass(frozen=True)
class Adapter:
    profile: Profile
    probe: Optional[Callable] = None
    screen_nonempty: Optional[Callable] = None
    merge_state: Optional[Callable] = None
    lead_sender: Optional[LeadSender] = None
    message: Optional[Callable] = None
    launch: Optional[Callable] = None
    member_sender: Optional[tuple] = None
    launch_overrides: Optional[Callable] = None
    reset_sender: Optional[Callable] = None
    reset_observer: Optional[Callable] = None
    pending_call: Optional[Callable] = None
    identity: Optional[Callable] = None     # (tmux, cfg, pane, folder) -> (pid, birth, session or None) of a prestarted one
    sender_pid: Optional[str] = None        # the option of member_sender that pins the process
    # (tmux, cfg, pane, folder, pin, session, since) -> proof of a submission. None: the exit of member_sender proves it
    submitted: Optional[Callable] = None
    resume: Optional[Callable] = None        # (launch args, session, folder) -> args that resume exactly it
    unsaved: Optional[Callable] = None       # (session, team folder, process) -> why it cannot be resumed
    deferral: str = ""                       # the reason of `unsaved` that is normal after a clear: a member's refresh waits
    absent: Optional[Callable] = None        # (session, the one before it, quick) -> proof that it was never saved
    begun: Optional[Callable] = None         # (observation) -> when its session began, if its screen proves that nobody used it yet

    def observe(self, io, cfg, pane, seat):
        if not self.profile.external:
            return io.session(pane, seat)
        if override := io.pane_probes.get(self.profile.name):
            return override(cfg, pane)
        return self.probe(io.tmux, cfg, pane)

    def member(self, io, team, asked, m, seat):
        pane = m.get("pane")
        if state := m.get("state"):
            seen = asked(state)
            if self.merge_state is None:
                return seen
        else:
            seen = None
        if not self.profile.external:
            return self.observe(io, None, pane, seat) if pane else None
        observed = self.observe(io, team(), pane, seat)
        if seen is not None:
            return self.merge_state(seen, observed)
        return {"since": None, "used": 0, **observed}

    def lead_context(self, io, cfg, pane, seat):
        seen = self.observe(io, cfg, pane, seat)
        if not self.profile.external and seen:
            members = set(cfg["members"]) | {m["name"] for m in cfg["members"].values()}
            if (not seen.get("session") or seen.get("name") in members
                    or any(step["name"] in members for step in seen.get("_continuation", []))):
                return None
        return seen

    def lead(self, io, cfg, pane, seat, command, width):
        if self.profile.foreground and os.path.basename(command) != self.profile.foreground:
            return None
        seen = self.lead_context(io, cfg, pane, seat)
        if not seen:
            return None
        if not self.profile.external:
            return seen, bool(seen.get("used") or seen.get("asked")), seen["session"]
        screen = terminal_read.capture(io.tmux, cfg, pane) or ""
        return seen, self.screen_nonempty(screen, width), command


def _codex_failure(code, kind, context_left):
    if kind == "alert" and context_left is None and code == 2:
        return "unavailable"
    return "uncertain" if code == 5 else "blocked"


def _agy_failure(code, kind, context_left):
    return "uncertain"


def _claude_message(session, line, before_send, project):
    from agents import claude_socket
    return claude_socket.send(session, line, before_send, project)


def _interactive(name, model, prompt, *, executable, named=False, options=(), initial=()):
    args = [executable, *options]
    if named:
        args.extend(["--name", name])
    if model is not None:
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,255}", model):
            raise ValidationError(f"invalid model for {name}")
        args.extend(["--model", model])
    if prompt is not None:
        if not isinstance(prompt, FixedLine) or " notices " not in prompt:
            raise ValidationError("expected a fixed notices command")
        args.extend([*initial, prompt])
    return args


ADAPTERS = {
    "claude": Adapter(PROFILES["claude"], message=_claude_message, pending_call=tool_calls.claude,
                      resume=resume.claude_args, unsaved=resume.claude_unsaved,
                      launch=partial(_interactive, executable="claude", named=True)),
    "codex": Adapter(PROFILES["codex"], partial(codex_state, observe_frame=observed_frame, native_prompt=native_prompt,
                                                  activity=_pane_activity, metrics=observed_metrics,
                                                  hook_observer=hook_observer),
                     lambda screen, width: not codex_empty(screen, width), pending_call=tool_calls.codex,
                     resume=resume.codex_args, unsaved=resume.codex_unsaved, deferral=resume.UNSAVED_THREAD,
                     absent=resume.codex_absent, begun=resume.codex_begun,
                     launch=partial(_interactive, executable="codex", options=LAUNCH_OPTIONS),
                     launch_overrides=provider_overrides, member_sender=("agents/codex_input.py",),
                     identity=codex_snapshot.identity, sender_pid="--pid",
                     lead_sender=LeadSender("agents/codex_input.py", (), _codex_failure)),
    "agy": Adapter(PROFILES["agy"], partial(agy_state, activity=_pane_activity), _agy_nonempty, merge_state=_agy_merge,
                   resume=resume.agy_args, unsaved=resume.agy_unsaved,
                   launch=partial(_interactive, executable="agy", initial=("-i",)), member_sender=("type_line.py", "--prompt", ">"),
                   identity=agy_snapshot.identity, submitted=agy_delivery.submitted,
                   lead_sender=LeadSender("type_line.py", ("--prompt", ">"), _agy_failure),
                   reset_sender=agy_lead.deliver, reset_observer=agy_lead.reset_observation),
}


def adapter(name=None):
    name = "claude" if name is None else name
    selected = profile(name)
    registered = ADAPTERS.get(name)
    if (not isinstance(selected, Profile) or selected.name != name
            or not isinstance(registered, Adapter) or registered.profile != selected):
        raise ValidationError(f"invalid adapter registration for assistant: {name}")
    if registered.message is not None and (selected.external or not callable(registered.message)):
        raise ValidationError(f"invalid session message sender for assistant: {name}")
    if selected.external:
        if not callable(registered.probe) or not callable(registered.screen_nonempty):
            raise ValidationError(f"external assistant needs pane probes: {name}")
    elif any(callback is not None for callback in (registered.probe, registered.screen_nonempty,
                                                    registered.merge_state, registered.lead_sender)):
        raise ValidationError(f"session assistant cannot register pane callbacks: {name}")
    if registered.merge_state is not None and not callable(registered.merge_state):
        raise ValidationError(f"invalid state merger for assistant: {name}")
    reset = registered.reset_sender, registered.reset_observer
    if any(fn is not None for fn in reset) and (not selected.external or not all(map(callable, reset))):
        raise ValidationError(f"invalid lead reset adapter for assistant: {name}")
    sender = registered.lead_sender
    if sender is not None and (not isinstance(sender, LeadSender) or not sender.valid()):
        raise ValidationError(f"invalid lead sender for assistant: {name}")
    member_sender = registered.member_sender
    if member_sender is not None:
        if not selected.external or not isinstance(member_sender, tuple) or not member_sender:
            raise ValidationError(f"invalid member sender for assistant: {name}")
        script, *options = member_sender
        if not _sender_args_valid(script, tuple(options)) or "--lead" in options:
            raise ValidationError(f"invalid member sender for assistant: {name}")
    if (registered.resume is None) != (registered.unsaved is None):
        raise ValidationError(f"invalid resume adapter for assistant: {name}")
    return registered
