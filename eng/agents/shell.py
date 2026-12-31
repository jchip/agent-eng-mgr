"""Build only known launch lines and verify the shell that will receive one."""
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import termios
import uuid

from domain.assistants import member as assistant
from domain.errors import No
from domain.team import called
from domain.values import ActionKind, FixedLine, PLAIN, SESSION_ID
from .codex_input import _executable
from .codex_layout import _invocation


PROGRAM = str(Path(__file__).resolve().parents[1] / "eng.py")
LOOP = ":loop"
SHELLS = ("/bin/zsh", "/bin/bash", "/usr/bin/zsh", "/usr/bin/bash")


def interpreter():
    """This Python as arguments of /usr/bin/env, without a launcher that execs another image while startup looks.
    A macOS framework Python does that. Its launcher sets this variable too, so a virtual environment stays in use."""
    try:
        image = _executable(os.getpid())
    except OSError:
        image = ""
    if sys.platform == "darwin" and image.endswith("/Python.app/Contents/MacOS/Python"):
        return ["__PYVENV_LAUNCHER__=" + sys.executable, image]
    return [sys.executable]


def command(cfg, who, folder, *, notice=True, resume=None):
    """With `resume`, the launch of that cleared session. It carries no prompt, so nothing is replayed."""
    from .adapters import adapter
    from domain.model_roles import MODEL_ID, blocked, configured_model

    meta, member = cfg["meta"], cfg["members"].get(who)
    if not PLAIN.fullmatch(who) or not PLAIN.fullmatch(called(cfg, who)):
        raise No("invalid assistant id")
    if member:
        if any(who in b["members"] for b in cfg.get("remotes", {}).values()):
            raise No(f"{who}: remote members must be prestarted")
        if not assistant(member).external and any(member.get(k) for k in ("state", "send", "restart")):
            raise No(f"{who}: custom assistants have no launch adapter")
        agent, prompt = member.get("agent"), None
    elif who in meta["lead"]:
        agent = meta.get("lead_agents", {}).get(who)
        prompt = FixedLine(ActionKind.WAKE_LEAD, who, program=PROGRAM, folder=folder) if notice and resume is None else None
    else:
        raise No(f"unknown assistant {who}")
    tool = adapter(agent)
    build = tool.launch
    if not callable(build):
        raise No(f"{who}: no launch adapter")
    model = configured_model(cfg, who)
    if member and "model" in member and not member["model"]:
        raise No(f"{who}: empty model")
    if model is not None and (not isinstance(model, str) or not MODEL_ID.fullmatch(model) or blocked(model)):
        raise No(f"{who}: invalid or reserved model")
    args = build(called(cfg, who), model, prompt)
    if resume is not None:
        if not SESSION_ID.fullmatch(resume) or not tool.resume:
            raise No(f"{who}: cannot resume that session")
        args = tool.resume(args, resume, cfg["meta"]["repo"])
    if tool.launch_overrides:
        args[1:1] = tool.launch_overrides(Path(folder, "status", who + ".json"))
    path = shutil.which(args[0])
    if not path:
        raise No(f"{who}: cannot find {args[0]} on PATH")
    return [os.path.abspath(path), *args[1:]]


def loop_command(folder, dashboard):
    return interpreter() + ([str(Path(PROGRAM).with_name("team_start.py"))] if dashboard else
                            [PROGRAM, "run", "--dir", folder])


class LaunchLine(str):
    """No caller-supplied shell source. Rebuild even a preflighted command before typing.
    A lead whose wakes are held starts without its notices line. Only an explicit notice=False allows that."""
    def __new__(cls, cfg, who, folder, args, token=None, *, notice=True, resume=None):
        if who == LOOP and resume is None:
            expected = loop_command(folder, args[-1:] == [str(Path(PROGRAM).with_name("team_start.py"))])
        else:
            expected = command(cfg, who, folder, notice=notice, resume=resume)
        if args != expected or (token is not None and not re.fullmatch("[0-9a-f]{32}", token)):
            raise No("expected a fixed launch command")
        marker = who if who in cfg["members"] else ""
        tag = "ENG_LAUNCH=" + (token or uuid.uuid4().hex)
        words = ["/usr/bin/env", "ENG_DIR=" + folder, "ENG_MEMBER=" + marker, tag, *expected]
        if any(not word.isprintable() or ";" in word for word in words):
            raise No("invalid launch arguments")
        return super().__new__(cls, shlex.join(words))


def launched(pid, line):
    """Only the job started by this submission, including a launcher that execs a new image."""
    argv, env = _invocation(pid)
    _, _, _, tag, *args = shlex.split(line)
    if os.fsencode(tag) in env:
        return True
    # Some system interpreters hide their environment. Match their complete script invocation.
    return not any(env) and [os.fsdecode(arg) for arg in argv[1:]] == args


def _processes():
    """{pid: (parent, group, foreground group, terminal)}"""
    device = "tdev" if sys.platform == "darwin" else "tty"
    rows = subprocess.run(["ps", "-axo", f"pid=,ppid=,pgid=,tpgid=,{device}="], capture_output=True,
                          text=True, timeout=3, check=True).stdout
    return {int(pid): (int(parent), int(group), int(fg), tty)
            for pid, parent, group, fg, tty in map(str.split, rows.splitlines())}


def left_behind(root, job):
    """Processes on this shell's terminal that do not belong to its job. They outlive the job, and then no line can be typed."""
    table = _processes()
    tty, mine = table.get(root, (0, 0, 0, None))[3], {root, job}
    while more := {pid for pid, row in table.items() if row[0] in mine - {root}} - mine:
        mine |= more
    return [pid for pid, row in table.items() if row[3] == tty and pid not in mine]


def foreground(root, *, alone=False):
    """The terminal's foreground group leader must be the shell or its own direct child."""
    table = _processes()
    if root not in table:
        return None
    _, group, job, tty = table[root]
    if alone and any(pid != root and (p == root or at == tty) for pid, (p, _, _, at) in table.items()):
        return None
    if group == root and (job == root or table.get(job) == (root, job, job, tty)):
        return job


FIELDS = ("pid", "start_time", "session_id", "window_id", "pane_id", "pane_pid", "pane_dead",
          "pane_current_command", "cursor_x", "cursor_y", "pane_width", "pane_tty", "pane_in_mode", "pane_input_off",
          "window_panes", "window_linked_sessions", "session_grouped")
FRAME = " ".join("#{" + key + "}" for key in FIELDS)


def editing(tty):
    """An interactive line editor has taken the terminal out of canonical echo mode."""
    if not re.fullmatch(r"/dev/(?:ttys[0-9]+|pts/[0-9]+)", tty):
        return False
    fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        return not termios.tcgetattr(fd)[3] & (termios.ECHO | termios.ICANON)
    finally:
        os.close(fd)


def prompt(send, row, shell, typed=""):
    pane = row[4]
    fields = (send("display-message", "-pt", pane, FRAME) or "").split()
    if (len(fields) != len(FIELDS) or fields[:7] != row[:7] or fields[-5:] != ["0", "0", "1", "1", "0"]
            or fields[7] not in ("zsh", "bash") or fields[7] != os.path.basename(shell["image"])
            or not editing(fields[11]) or foreground(shell["pid"], alone=True) != shell["pid"]):
        return None
    x, y, width = map(int, fields[8:11])
    # Select physical rows before -J joins wrapped lines. Its output has no cursor row index.
    start = y - len(typed) // width
    if start < 0:
        return None
    screen = send("capture-pane", "-pJ", "-t", pane, "-S", str(start))
    if not screen:
        return None
    # -J preserves spaces, including a draft to the right of a cursor moved home.
    text = "".join(screen.splitlines())
    if typed:
        if x != len(typed) % width or text != typed:
            return None
    else:
        text = text.removesuffix(" ")
        if x != len(text) + 1 or not re.fullmatch(r" *❯|[^❯%$#>]*[%$#>]", text):
            return None
    return text if typed else text + " ", list(zip(FIELDS, fields))
