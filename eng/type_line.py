"""Deliver one fixed member line or an explicit agy lead command from stdin.
Exit 2 means blocked, 3 no quota, 4 no target, 5 unconfirmed, 6 invalid line. After 2, 3 or 4 the last line states that
no Enter was sent, so AEM may repeat the line. A block after typing leaves a draft. After 5, Enter may have been pressed.
"""
import argparse
from functools import partial
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eng, loop, window
from agents.agy_delivery import Capture, cleared, dismiss_survey, settle
from agents.terminal_input import driver
from domain.errors import No
from domain.values import ActionKind, FixedLine, NO_ENTER
from store.db import DatabaseError
from store.state import SERVER_PIN


ENTER = "could not send Enter"      # the terminal did not confirm the key, so it may have arrived


def stop(code, why):
    print(why)
    if code in (2, 3, 4):
        print(NO_ENTER)
    sys.exit(code)


def fixed_line(args, member):
    raw = sys.stdin.read().removesuffix("\n")
    program, folder = os.path.abspath(eng.__file__), eng.folder()
    inbox = FixedLine(ActionKind.INBOX, args.who, program=program, folder=folder)
    if args.lead:
        allowed = (FixedLine(ActionKind.WAKE_LEAD, args.who, program=program, folder=folder),
                   FixedLine(ActionKind.COMPACT, args.who), inbox)
    else:
        kinds = (loop.NEXT, loop.SAVE, loop.CLEAR, loop.STOP, loop.LATER_CMD, loop.END_WAIT)
        if loop.is_agy(member):
            kinds = (loop.NEXT, loop.STOP)
            if member.get("manage_context") is True:
                kinds += (loop.SAVE, loop.CLEAR, loop.COMPACT)
        allowed = (*(loop.line(kind, args.who) for kind in kinds), inbox)
    return next((line for line in allowed if line == raw), None)


def check_state(cfg, member, pane, text, who):
    if not member.get("state"):
        return
    allow_shell = text in (loop.line(loop.LATER_CMD, who), loop.line(loop.END_WAIT, who))
    s = loop.asked(member["state"])
    if s["state"] != "idle" and not (allow_shell and s["state"] == "shell"):
        stop(2, f"busy: {s['state']}")
    if s.get("quota") is not None and s["quota"] < 1:
        stop(3, "no quota")
    if text == "/clear" and window.parse_timer_line(driver(cfg, window.run).capture(pane)) is not None:
        stop(2, "timer running")


def server_pin():
    with eng.data() as db:
        return loop.value(db, SERVER_PIN)


def check_lead(cfg, who, pane):
    current = eng.team()
    meta = current["meta"]
    if (cfg["meta"] != meta or who not in meta["lead"] or meta.get("lead_panes", {}).get(who) != pane
            or any(m.get("pane") == pane for m in current["members"].values())):
        raise ValueError("lead pane changed")
    seat = window.seats(current)
    if pane in window.carriers(seat) or pane in loop.tops(seat):
        raise ValueError("conflicting pane identity")


def confirm_custom(args, cfg, member, pane):
    """Whether agy is proven idle although its footer is unknown. Ask again before each use."""
    if args.lead:
        return False
    if member.get("state"):
        return True  # The immediately preceding verify checked the command and pane together.
    seen = loop.agy_state(cfg, pane)
    return seen["state"] == "idle" and seen.get("_empty_composer")  # Paired activity signal.


def press_enter(term, pane, original):
    try:
        entered = term.send(pane, None, original.gate(cursor=False))
    except (OSError, ValueError, subprocess.SubprocessError):
        entered = False
    if not entered:
        stop(5, ENTER)


def check_bound(cfg, pane, bound):
    if bound is None:
        return
    from agents import agy_snapshot
    try:
        if list(agy_snapshot.identity(window.run, cfg, pane, eng.folder())) == bound:
            return
    except agy_snapshot._BAD:
        pass
    raise ValueError("bound agy process or conversation changed")


def deliver_agy(args, cfg, member, pane, text, *, bound=None):
    if args.prompt != ">" or not (args.lead or member.get("send")):
        stop(6, "agy requires its configured send and prompt")
    pin, term = server_pin(), driver(cfg, window.run)
    # The legacy setting keeps the window module's own server check.
    if not pin or (term.server() if "terminal" in cfg.get("meta", {}) else window.server(cfg)) != pin:
        stop(2, "agy server is not pinned")

    def verify(idle=False):
        if args.lead:
            check_lead(cfg, args.who, pane)
        elif not loop.agy_ready(args.who, cfg, member, idle=idle):
            raise ValueError("agy member changed")
        if server_pin() != pin:
            raise ValueError("agy pin changed")
        check_bound(cfg, pane, bound)

    def read():
        return Capture.read(window.run, cfg, pane, pin)

    confirm = partial(confirm_custom, args, cfg, member, pane)
    verify(idle=True)
    original = dismiss_survey(read(), read, lambda: verify(idle=True),
                              lambda key, fields: term.send(pane, key, fields), confirm_custom=confirm)

    check_state(cfg, member, pane, text, args.who)
    verify(idle=True)
    current = read()
    current.check_target(original)
    current.idle(confirm_custom=confirm)
    if (current.y, current.x) != (original.y, original.x):
        raise ValueError("agy composer moved before typing")
    if not term.send(pane, text, original.gate()):
        stop(2, "could not type the line")
    settle(read)
    # The screen may draw the text and its menu in any way. Only the target and an approval count.
    check_state(cfg, member, pane, text, args.who)
    verify()
    current = read()
    current.check_target(original)
    if current.approval(original):
        stop(2, "an approval opened after typing")
    press_enter(term, pane, original)
    if text == "/clear":
        try:
            if cleared(read, original, verify):
                return
        except (IndexError, ValueError, OSError, No, DatabaseError, subprocess.SubprocessError):
            pass
        stop(5, "clear submitted but fresh chat unconfirmed")


def type_plain(cfg, pane, text, prompt):
    pressing = []
    try:
        why = window.type_line(cfg, pane, text, lambda: pressing.append(True), prompt)
    except (OSError, ValueError, subprocess.SubprocessError):
        if pressing:
            stop(5, ENTER)
        raise
    if why:
        stop(5 if why == ENTER else 2, why)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--dir", required=True)
    parser.add_argument("--from", dest="who", required=True)
    parser.add_argument("--prompt", help="input prompt (default: Claude Code's)")
    parser.add_argument("--lead", action="store_true", help="deliver notices or /compact to a pinned agy lead")
    parser.add_argument("--bound", type=json.loads, help="require the connector's process, birth token and conversation")
    args = parser.parse_args()
    os.environ["ENG_DIR"] = args.dir
    if args.lead:
        cfg, member = eng.team(), {}
        pane = cfg["meta"].get("lead_panes", {}).get(args.who)
        if not pane or args.who not in cfg["meta"]["lead"]:
            stop(4, "no pinned lead pane")
    else:
        cfg = loop.placed(eng.team())
        member = cfg["members"].get(args.who) or stop(4, f"{args.who} is not a member")
        pane = member.get("pane") or stop(4, cfg["lost"].get(args.who) or f"no pane has ENG_MEMBER={args.who}")
    text = fixed_line(args, member)
    if text is None:
        stop(6, "not the fixed next line")
    if args.bound is not None and (args.lead or not loop.is_agy(member)):
        stop(4, "expected a bound agy member")
    check_state(cfg, member, pane, text, args.who)
    if args.lead or loop.is_agy(member):
        deliver_agy(args, cfg, member, pane, text, bound=args.bound)
    else:
        type_plain(cfg, pane, text, args.prompt or window.PROMPT)
    print("typed")


if __name__ == "__main__":
    try:
        main()
    except (IndexError, ValueError, OSError, No, DatabaseError, subprocess.SubprocessError):
        stop(2, "could not verify the target and its input")
