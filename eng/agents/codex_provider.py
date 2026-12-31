"""Process-local overrides for the user's selected Codex stdio status provider."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


RELAY = Path(__file__).resolve().with_name("codex_relay.py")
_LIMIT = 1 << 20


def _reader():
    # Python 3.9 has no TOML reader. Never search the project or its PATH for a helper.
    if sys.version_info >= (3, 11):
        return sys.executable
    for directory in ("/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"):
        for path in sorted(Path(directory).glob("python3.1[1-9]"), reverse=True):
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)


def _config():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "config.toml"
    if not home.is_absolute() or not path.is_file() or path.stat().st_size > _LIMIT:
        return {}
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT or b"status_line_provider" not in data:
        return {}
    reader = _reader()
    if not reader:
        return {}
    parse = "import json,sys,tomllib; print(json.dumps(tomllib.load(sys.stdin.buffer), default=lambda _: None))"
    result = subprocess.run([reader, "-I", "-S", "-c", parse], input=data, capture_output=True, timeout=2, check=True)
    return json.loads(result.stdout)


def _enabled(spec, tool):
    if ("url" in spec or spec.get("enabled", True) is not True
            or any(spec.get(k, "stdio") != "stdio" for k in ("type", "transport"))):
        return False
    allow, deny = spec.get("enabled_tools", [tool]), spec.get("disabled_tools", [])
    return (all(isinstance(items, list) and all(isinstance(s, str) for s in items) for items in (allow, deny))
            and tool in allow and tool not in deny)


def provider_overrides(status_file):
    """Leave the rest of the server definition (including cwd and env) to Codex."""
    try:
        config = _config()
        if "profile" in config or "profiles" in config:
            return []
        provider = config["tui"]["status_line_provider"]
        server, tool = provider["server"], provider["tool"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", server) or not re.fullmatch(r"[A-Za-z0-9_.-]+", tool):
            return []
        spec = config["mcp_servers"][server]
        command, args = spec["command"], spec.get("args", [])
        if (not _enabled(spec, tool) or not isinstance(args, list)
                or not isinstance(command, str) or not command.strip() or "://" in command):
            return []
        if any(not isinstance(arg, str) or not arg.isprintable() or ";" in arg or "#" in arg
               or Path(arg).name == RELAY.name for arg in (command, *args)):
            return []
        wrapped = ["-u", str(RELAY), str(status_file), command, *args]
        key = "mcp_servers." + server
        return ["-c", key + ".command=" + json.dumps(sys.executable, ensure_ascii=False),
                "-c", key + ".args=" + json.dumps(wrapped, ensure_ascii=False)]
    except (KeyError, TypeError, OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return []
