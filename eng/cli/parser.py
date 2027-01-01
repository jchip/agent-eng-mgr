"""Command-line argument definitions and basic value parsing."""
import argparse

from domain.assistants import PROFILES
from domain.member import SENIORITY
from domain.values import LoopMode
from . import timed


def words(text):
    return [word for word in text.split(",") if word]


def numbers(text):
    return [int(word) for word in words(text)]


def whole(text):
    """A number that the database and a clock can hold."""
    if not 0 <= int(text) < 10**7:
        raise ValueError(text)
    return int(text)


def positive(text):
    if not whole(text):
        raise ValueError(text)
    return int(text)


def member_commands(add):
    timed.register(add)
    add("remote", "name", "settings")
    add("remote-serve", "name")
    add("remote-register", "settings")
    c = add("remote-connect", "settings")
    c.add_argument("--launch", action="store_true")
    c.add_argument("--headless", action="store_true")
    add("remote-gateway", "settings")
    add("remote-dash", "connector_folder")
    c = add("plugin")
    c.add_argument("operation", choices=("try",))
    c.add_argument("name")
    add("next").add_argument("--task", type=whole, default=None)
    add("stats").add_argument("--hours", type=float, default=24)
    add("show", "task")
    add("init")
    add("dash")
    add("take", "machine", "task", "until")
    c = add("until", "task")
    c.add_argument("--file", required=True)
    c.add_argument("--match", action="append", required=True)
    c.add_argument("--by", required=True)
    c.add_argument("--fail-marker", metavar="TAG")
    c.add_argument("--stall-after", type=whole, metavar="MINUTES")
    c.add_argument("--no-compact", action="store_true")
    c = add("report", "task", "state", "line")
    c.add_argument("--file", default="")
    c.add_argument("--keep", action="store_true")
    c.add_argument("--escalate", action="store_true")
    c.add_argument("--no-compact", action="store_true")
    c = add("answer", "task", "line")
    c.add_argument("--file", default="", help="attach a file with more detail")
    c.add_argument("--to", metavar="MEMBER", help="hand the task and its machines to a free fitting member")
    add("inbox").add_argument("--json", action="store_true")
    _chat_commands(add)


def _chat_commands(add):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--from", dest="who", default=argparse.SUPPRESS)
    common.add_argument("--dir", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    chat = add("chat")
    chat.add_argument("--json", action="store_true")
    sub = chat.add_subparsers(dest="chat_cmd", required=True)

    for name in ("inbox", "list", "people", "rooms"):
        sub.add_parser(name, parents=[common])

    for name in ("members", "accept", "decline", "join", "leave", "mute", "unmute"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("ref")

    inv = sub.add_parser("invite", parents=[common])
    inv.add_argument("ref")
    inv.add_argument("target")

    rd = sub.add_parser("read", parents=[common])
    rd.add_argument("ref")
    rd.add_argument("--after", type=whole, default=None)
    rd.add_argument("--before", type=whole, default=None)
    rd.add_argument("--limit", type=whole, default=None)

    ack = sub.add_parser("ack", parents=[common])
    ack.add_argument("ref")
    ack.add_argument("--through", type=whole, required=True)

    for name, target_arg in (("dm", "target"), ("send", "ref")):
        p = sub.add_parser(name, parents=[common])
        p.add_argument(target_arg)
        p.add_argument("text", nargs="?", default=None)
        p.add_argument("--stdin", action="store_true")
        p.add_argument("--task", type=whole, default=None)
        p.add_argument("--request-id", default=None)

    grp = sub.add_parser("group", parents=[common]).add_subparsers(dest="group_cmd", required=True)
    gc = grp.add_parser("create", parents=[common])
    gc.add_argument("name")
    gc.add_argument("--invite", action="append", default=[])

    rm = sub.add_parser("room", parents=[common]).add_subparsers(dest="room_cmd", required=True)
    rc = rm.add_parser("create", parents=[common])
    rc.add_argument("name")
    rc.add_argument("--topic", default="")


def lead_reset_commands(add):
    add("lead-save").add_argument("--file")
    add("lead-restore")
    clear = add("clear").add_mutually_exclusive_group(required=True)
    clear.add_argument("--file")
    clear.add_argument("--cancel", action="store_true")
    add("lead-guard").add_argument("operation", choices=("start", "end"))


def management_commands(add):
    c = add("out", "member")
    c.add_argument("why", nargs="?", default="")
    c.add_argument("--keep-context", action="store_true")
    c = add("idle-ok", "member")
    c.add_argument("--until", dest="until", default=None)
    c.add_argument("--off", action="store_true")
    c.add_argument("why", nargs="?", default="")
    c = add("hold-machine", "machine")
    c.add_argument("--until", dest="until", default=None)
    c.add_argument("--off", action="store_true")
    c.add_argument("why", nargs="?", default="")
    add("idle-confirm").add_argument("ident", metavar="ID", type=positive)
    add("compact")
    add("checkpoint", "member")
    add("save").add_argument("--file", default="")
    lead_reset_commands(add)
    c = add("later")
    c.add_argument("task", nargs="?", type=whole, default=None)
    c.add_argument("when", nargs="?", default=None)
    c.add_argument("--file", default="")
    add("stop")
    add("end-wait")
    c = add("free", "what")
    c.add_argument("why", nargs="?")
    c.add_argument("--force", action="store_true")
    add("open", "task")
    add("config").add_argument("file", nargs="?")
    add("start")
    run_mode = add("run").add_mutually_exclusive_group()
    run_mode.add_argument("--rounds", type=int)
    run_mode.add_argument("--stop", action="store_true")
    c = add("team")
    c.add_argument("what", choices=("plan", "apply", "back", "set", "reshuffle", "add", "integrate", "recover"))
    c.add_argument("file", nargs="?", metavar="FILE|MEMBER")
    c.add_argument("--count", type=whole)
    c.add_argument("--model")
    c.add_argument("--agent", choices=PROFILES)
    c.add_argument("--apply", action="store_true")
    c.add_argument("--restore", action="store_true")
    c.add_argument("--loop-pane")
    c.add_argument("--lead-pane", metavar="%N")
    add("mode").add_argument("mode", choices=[mode.value for mode in LoopMode])
    for name in ("status", "wait", "notices"):
        c = add(name)
        c.add_argument("--json", action="store_true")
        if name == "status":
            c.add_argument("--last", type=whole, default=None)


def task_commands(add):
    choice = add("resolve", "task").add_mutually_exclusive_group(required=True)
    choice.add_argument("--close", metavar="REASON", help="close a standalone NO GO with a reason")
    choice.add_argument("--repair", type=whole, metavar="TASK", help="close the NO GO when this repair is done")
    edit = add("edit", "task")
    for c, new in ((add("add", "title"), True), (edit, False)):
        def opt(name, **options):
            c.add_argument(name, default=argparse.SUPPRESS, **options)
        if new:
            opt("--with-look", nargs="?", const="", metavar="TEMPLATE")
            opt("--look-rounds", type=whole, metavar="N")
            opt("--branch")
            opt("--then", type=whole, metavar="N")
        opt("--kind", required=new)
        opt("--priority", type=int, choices=(1, 2, 3))
        opt("--before", type=whole, metavar="N")
        opt("--seniority", choices=SENIORITY if new else (*SENIORITY, ""))
        opt("--minutes", type=whole)
        opt("--continues", type=whole)
        for name in ("--level", "--look-level", "--job", "--done-when", "--hold", "--not-before", "--quiet"):
            opt(name)
        for name in ("--after", "--look-at"):
            opt(name, type=numbers)
        for name in ("--machines", "--only", "--never", "--look-by"):
            opt(name, type=words)
        for name in ("--needs-look", "--side", "--escalate"):
            opt(name, action=argparse.BooleanOptionalAction)
    edit.add_argument("--title", default=argparse.SUPPRESS)
    edit.add_argument("--state", choices=("READY", "WAITS", "DROPPED"), default=argparse.SUPPRESS)


def parser(description=None):
    p = argparse.ArgumentParser(prog="aem", description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, *places):
        c = sub.add_parser(name)
        for place in places:
            c.add_argument(place, **({"type": whole} if place == "task" else {}))
        c.add_argument("--from", dest="who")
        c.add_argument("--dir")
        return c

    member_commands(add)
    management_commands(add)
    task_commands(add)
    p.subcommands = sub.choices
    return p
