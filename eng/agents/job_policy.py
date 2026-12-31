"""Recognize explicit background requests. Never execute or expand shell input."""
import os
import re
import shlex


# Retain quotes until after separating control operators. shlex alone gives
# the same token for a literal '&' and a background operator.
_TOKEN = re.compile(
    r"""(?P<comment>\#[^\n]*)|(?P<math>\$?\(\(.*?\)\))"""
    r"""|(?P<sep>&&|\|\||\|&|[;\n|()]|&(?!>))|(?P<redirect>&>>?|[<>]&|<<<|<<-?|[<>]+)"""
    r"""|(?P<word>(?:[^\s;&|()<>'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)""", re.S)
_PREFIX = {"!", "if", "then", "elif", "else", "do", "while", "until", "{", "time", "command", "exec", "builtin", "env"}
_TMUX = {"new-window": "ceFnt", "neww": "ceFnt", "new-session": "ceFfnstxy", "new": "ceFfnstxy",
         "split-window": "ceFlpt", "splitw": "ceFlpt"}


def _args(words, values):
    """Skip flags including clusters and attached option values."""
    args = iter(words)
    for word in args:
        if word == "--":
            break
        if not word.startswith("-") or word == "-":
            return [word, *args]
        if word.startswith("--"):
            if word in ("--session", "--config", "--config-dir"):
                next(args, None)
            continue
        for i, flag in enumerate(word[1:], 2):
            if flag in values:
                if i == len(word):
                    next(args, None)
                break
    return list(args)


def _launch(words, depth=0):
    while words:
        name = os.path.basename(words[0])
        args = words[1:]
        if re.match(r"[A-Za-z_]\w*=", words[0]):
            words = args
        elif name in _PREFIX:
            words = _args(args, "uC" if name == "env" else "")
        else:
            break
    else:
        return False
    if name in ("nohup", "setsid", "disown"):
        return True
    if name == "tmux":
        cmd = _args(args, "cfLST")
        return bool(cmd and cmd[0] in _TMUX and _args(cmd[1:], _TMUX[cmd[0]]))
    if name == "zellij":
        cmd = _args(args, "sc")
        if "--" not in cmd or cmd[-1] == "--":
            return False
        return cmd[0] in ("run", "r") or (cmd[0] == "action" and cmd[1] in ("new-pane", "new-tab"))
    if name in ("sh", "bash", "zsh", "dash", "ksh") and depth < 5:
        for index, flag in enumerate(args[:-1]):
            if not flag.startswith("-") or flag == "--":
                break
            if not flag.startswith("--") and "c" in flag:
                return detached(args[index + 1], depth + 1)
    return False


def detached(command, depth=0):
    words, documents = [], []
    redirect, skip = "", 0
    for match in _TOKEN.finditer(command.replace("\\\n", "")):
        if match.start() < skip:
            continue
        kind, token = match.lastgroup, match[0]
        if kind == "sep":
            if token == "&" or _launch(words, depth):
                return True
            words, redirect = [], ""
            if token == "\n" and documents:
                skip = match.end()
                for delimiter in documents:
                    end = re.compile(r"^\t*" + re.escape(delimiter) + "$", re.M).search(match.string, skip)
                    if not end:
                        return False
                    skip = end.end() + 1
                documents.clear()
        elif kind == "redirect":
            redirect = token
        elif kind == "word":
            word = shlex.split(token)[0] if any(ch in token for ch in "'\"\\") else token
            if redirect in ("<<", "<<-"):
                documents.append(word)
            elif not redirect:
                words.append(word)
            redirect = ""
    return _launch(words, depth)


def background(name, args):
    tool = name.lower().replace("_", "").replace("-", "")
    if tool in ("monitor", "cron", "croncreate", "schedule", "scheduletask", "schedulewakeup",
                "wakeup", "loop", "timer", "backgroundshell", "backgroundtask"):
        return True
    if tool == "skill":
        return args.get("skill", "").lstrip("/") in ("loop", "monitor", "schedule")
    if tool not in ("bash", "powershell", "shell", "shellcommand", "execcommand", "runcommand", "agent", "task"):
        return False
    if any(args.get(k) is True for k in ("run_in_background", "background", "RunInBackground", "runInBackground")):
        return True
    # Normal wait windows can also expire. Only the explicit background
    # settings are knowable here. Process observation covers later overruns.
    if tool == "runcommand" and (args.get("Blocking") is False or
                                "Blocking" not in args and args.get("WaitMsBeforeAsync") in (0, 500)):
        return True
    if tool in ("execcommand", "bash", "shell", "shellcommand") and args.get("yield_time_ms") == 0:
        return True
    if tool in ("agent", "task"):
        return False
    command = args.get("command", args.get("cmd", args.get("CommandLine")))
    if isinstance(command, list):
        return _launch(command)
    return isinstance(command, str) and detached(command)
