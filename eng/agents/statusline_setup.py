"""Add or remove AEM's shared status line script in one assistant's user settings. Runs only when you call it."""
import argparse
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile

# The nearest checkout, also for a copy of this file in examples.
ROOT = next((p for p in Path(__file__).resolve().parents if (p / "eng" / "agents").is_dir()), Path(__file__).resolve().parent)
SCRIPT = ROOT / "eng" / "agents" / "statusline.py"
SETTINGS = {"claude": ".claude/settings.json", "agy": ".gemini/antigravity-cli/settings.json"}


def unwrap(command, assistant):
    """Whether the shared script is installed, and the user's own command or None."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = []
    if (len(words) in (3, 4) and words[0] == "python3" and words[1].endswith("/eng/agents/statusline.py")
            and words[2] == assistant and shlex.join(words) == command):
        return True, words[3] if len(words) == 4 else None
    if "/eng/agents/statusline.py" in command:
        raise ValueError("the installed command was edited, change it by hand")
    return False, command


def install(data, assistant):
    if not SCRIPT.is_file():
        raise ValueError(f"cannot find {SCRIPT}")
    if "statusLine" not in data:
        line, own = {"type": "command"}, None
        if assistant == "agy":
            line["stack_with_default"] = True  # Keep the built-in line.
    else:
        line = data["statusLine"]
        if (not isinstance(line, dict) or line.get("type", "command") != "command"
                or not isinstance(line.get("command"), str) or not line["command"].strip()):
            raise ValueError("unsupported statusLine setting")
        if line.get("enabled", True) is not True:
            raise ValueError("the status line is disabled")
        own = unwrap(line["command"], assistant)[1]
    words = ["python3", str(SCRIPT), assistant] + ([] if own is None else [own])
    data["statusLine"] = {**line, "command": shlex.join(words)}


def restore(data, assistant):
    line = data.get("statusLine")
    command = line.get("command") if isinstance(line, dict) else None
    installed, own = unwrap(command, assistant) if isinstance(command, str) else (False, None)
    if not installed:
        raise ValueError("the shared script is not installed")
    if own is not None:
        line["command"] = own
        return
    for key in ("type", "command", "stack_with_default"):
        line.pop(key, None)
    if not line:
        del data["statusLine"]


def save(path, data, mode):
    content = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".settings-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except OSError:
        os.unlink(temp)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "restore"))
    parser.add_argument("assistant", choices=SETTINGS)
    args = parser.parse_args()
    path = (Path.home() / SETTINGS[args.assistant]).resolve()  # A linked settings file stays linked.
    try:
        exists = path.exists()
        text = path.read_text(encoding="utf-8") if exists else "{}"
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("settings are not a JSON object")
        (install if args.action == "install" else restore)(data, args.assistant)
        if data != json.loads(text):
            save(path, data, path.stat().st_mode & 0o777 if exists else 0o600)
    except (OSError, ValueError) as error:
        sys.exit(f"{path} is unchanged: {error}")
    print(f"{args.action} done in {path}")


if __name__ == "__main__":
    main()
