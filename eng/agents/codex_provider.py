"""Process-local overrides for the user's selected Codex stdio status provider."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


RELAY = Path(__file__).resolve().with_name("codex_relay.py")
FOOTER = RELAY.with_name("codex_footer.py")
BUILTIN_PROVIDER = 'tui.status_line_provider={server="aem_status",tool="statusline"}'
_BUILTIN_SERVER = "aem_status"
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
    if not home.is_absolute():
        raise ValueError("relative CODEX_HOME")
    path = home / "config.toml"
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > _LIMIT:
        raise ValueError("unreadable config.toml")
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("oversized config.toml")
    reader = _reader()
    if not reader:
        raise ValueError("no trusted TOML reader")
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


def builtin_overrides(status_file):
    """Process-scoped overrides enabling AEM's built-in Codex statusline footer via the relay."""
    wrapped = ["-u", str(RELAY), str(status_file), sys.executable, "-u", str(FOOTER)]
    key = "mcp_servers." + _BUILTIN_SERVER
    return ["-c", key + ".command=" + json.dumps(sys.executable, ensure_ascii=False),
            "-c", key + ".args=" + json.dumps(wrapped, ensure_ascii=False),
            "-c", BUILTIN_PROVIDER]


def provider_overrides(status_file):
    """Leave the rest of the server definition (including cwd and env) to Codex."""
    try:
        config = _config()
        if not isinstance(config, dict) or "profile" in config or "profiles" in config:
            return []
        tui = config.get("tui")
        if tui is not None and not isinstance(tui, dict):
            return []
        servers = config.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            return []
        if not tui or "status_line_provider" not in tui:
            return [] if servers and _BUILTIN_SERVER in servers else builtin_overrides(status_file)
        provider = tui["status_line_provider"]
        server, tool = provider["server"], provider["tool"]
        if (server == _BUILTIN_SERVER or not re.fullmatch(r"[A-Za-z0-9_-]+", server)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", tool)):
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
