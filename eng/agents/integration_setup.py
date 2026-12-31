"""Add or remove AEM's status line wrapper and hooks in one assistant's user settings."""
import json
import os
from pathlib import Path
import shlex

from agents import statusline_setup
from agents.statusline import invalid_constant, unique_object

LIFECYCLE = Path(__file__).resolve().with_name("lifecycle.py")
JOB_HOOK = LIFECYCLE.parents[1] / "engine/job_hook.py"
MARK = "/eng/agents/lifecycle.py"
JOB_MARK = "/eng/engine/job_hook.py"
EVENTS = {"claude": ("SessionStart", "UserPromptSubmit", "Stop"),
          "codex": ("SessionStart", "UserPromptSubmit", "Stop"),
          "agy": ("SessionStart", "PreInvocation", "Stop")}


def files(agent):
    """The assistant's own folder, its hooks file and its status line file or None."""
    home = Path.home()
    if agent == "codex":
        folder = Path(os.environ.get("CODEX_HOME") or home / ".codex")
        return folder, folder / "hooks.json", None
    line = home / statusline_setup.SETTINGS[agent]
    return line.parent, line if agent == "claude" else home / ".gemini/config/hooks.json", line


def entry(agent, command, event):
    hook = {"type": "command", "command": command}
    if agent != "agy":
        return {"hooks": [hook]}
    return {"matcher": "*", "hooks": [hook]} if event == "PreToolUse" else hook


def is_own(value, agent, event):
    mark = JOB_MARK if event == "PreToolUse" else MARK
    try:
        command = (value if agent == "agy" and event != "PreToolUse" else value["hooks"][0])["command"]
        words = shlex.split(command)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False
    return (len(words) == 3 and words[0] == "python3" and words[1].endswith(mark) and words[2] == agent
            and shlex.join(words) == command and value == entry(agent, command, event))


def set_hooks(data, agent, restore):
    name = "aem" if agent == "agy" else "hooks"
    groups = data.get(name, {})
    if not isinstance(groups, dict):
        raise ValueError(f"unsupported {name} setting")
    if not restore and (data.get("disableAllHooks") or groups.get("enabled", True) is not True):
        raise ValueError("the hooks are disabled")
    places, removed = {}, False
    for event in (*EVENTS[agent], "PreToolUse"):
        entries = groups.get(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"unsupported {event} hooks")
        others = [value for value in entries if not is_own(value, agent, event)]
        places[event] = next((i for i, value in enumerate(entries) if is_own(value, agent, event)), len(entries))
        if len(others) < len(entries):
            removed = True
            groups[event] = others
            if not others:
                del groups[event]
    remaining = json.dumps(groups if agent == "claude" else data)
    if MARK in remaining or JOB_MARK in remaining:
        raise ValueError("an installed hook was edited, change it by hand")
    if restore:
        if removed and not groups:
            del data[name]
        return
    for event, place in places.items():
        command = shlex.join(["python3", str(JOB_HOOK if event == "PreToolUse" else LIFECYCLE), agent])
        groups.setdefault(event, []).insert(place, entry(agent, command, event))
    data[name] = groups


def set_line(data, agent, restore):
    if not restore:
        statusline_setup.install(data, agent)
        return
    line = data.get("statusLine")
    command = line.get("command") if isinstance(line, dict) else None
    if isinstance(command, str) and statusline_setup.unwrap(command, agent)[0]:
        statusline_setup.restore(data, agent)


def read(path):
    return path.read_text(encoding="utf-8") if path.exists() else None


def parse(text):
    data = json.loads(text or "{}", object_pairs_hook=unique_object, parse_constant=invalid_constant)
    if not isinstance(data, dict):
        raise ValueError("settings are not a JSON object")
    return data


def configure(agent, apply=False, restore=False):
    """Return the state and the newest change time of the settings. Write only with apply."""
    if agent not in EVENTS:
        raise ValueError(f"unsupported assistant {agent}")
    folder, hooks, line = files(agent)
    if not restore:
        for needed in (folder, LIFECYCLE, JOB_HOOK):
            if not needed.exists():
                raise FileNotFoundError(f"cannot find {needed}")
    paths = list(dict.fromkeys(path.resolve() for path in (hooks, line) if path))  # A linked file stays linked.
    changes = []
    for path in paths:  # Check every file before the first write.
        text = read(path)
        data = parse(text)
        if path == hooks.resolve():
            set_hooks(data, agent, restore)
        if line and path == line.resolve():
            set_line(data, agent, restore)
        if data != parse(text):
            changes.append((path, text, data))
    if apply:
        for path, text, data in changes:
            if read(path) != text:
                raise ValueError(f"{path} changed meanwhile, try again")
            path.parent.mkdir(exist_ok=True)
            statusline_setup.save(path, data, 0o600 if text is None else path.stat().st_mode & 0o777)
    state = ("changed" if apply else "change") if changes else "absent" if restore else "ready"
    return state, max((path.stat().st_mtime for path in paths if path.exists()), default=0.0)


def replaced_footer(agent):
    """The settings file whose status line takes the place of the assistant's own footer, or None. Only agy can keep both."""
    if agent != "agy":
        return None
    path = files(agent)[2]
    line = parse(read(path)).get("statusLine")
    if isinstance(line, dict) and line.get("command") and line.get("enabled", True) and line.get("stack_with_default") is not True:
        return path
    return None
