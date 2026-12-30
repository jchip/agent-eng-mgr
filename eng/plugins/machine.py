"""Run a bounded data-only machine snapshot through the fixed validator."""
import json
import os
import re
import stat
import subprocess
import sys

from .worker import unique, validate

MAX_BYTES = 65536
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


def read(folder, name, observation=False):
    if not isinstance(name, str) or not NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("invalid plugin name")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    root = os.open(folder, flags | os.O_DIRECTORY)
    try:
        directory = os.open("plugins", flags | os.O_DIRECTORY, dir_fd=root)
        try:
            if observation:
                child = os.open("observations", flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(name + ".json", flags, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("plugin is not a regular file")
                data = os.read(fd, MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("plugin file too large")
                return data.decode("utf-8")
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    finally:
        os.close(root)


def run(folder, name, machines, now, timeout=2):
    try:
        if type(timeout) is not int or not 1 <= timeout <= 5:
            raise ValueError("invalid timeout")
        doc = read(folder, name)
        definition = json.loads(doc, object_pairs_hook=unique)
        obs_name, observation = None, None
        request = {"doc": doc, "machines": machines, "now": now}
        if isinstance(definition, dict) and type(definition.get("version")) is int and definition["version"] == 2:
            obs_name = definition.get("observation")
            observation = read(folder, obs_name, True)
            request["observation"] = observation
        data = json.dumps(request, ensure_ascii=True)
        worker = os.path.join(os.path.dirname(__file__), "worker.py")
        result = subprocess.run([sys.executable, "-I", "-S", worker], input=data, text=True,
                                capture_output=True, timeout=timeout, cwd=os.path.dirname(worker), env={}, close_fds=True)
        if result.returncode or len(result.stdout) > MAX_BYTES:
            return {"ok": False, "error": "worker failed"}
        output = json.loads(result.stdout)
        if not isinstance(output, dict) or type(output.get("ok")) is not bool:
            return {"ok": False, "error": "invalid worker output"}
        if not output["ok"]:
            return {"ok": False, "error": "invalid plugin data"}
        if set(output) != {"ok", "observed_at", "machines"}:
            return {"ok": False, "error": "invalid worker output"}
        checked = validate({"doc": json.dumps({"version": 1, "observed_at": output["observed_at"],
                                               "machines": output["machines"]}), "machines": machines, "now": now})
        if read(folder, name) != doc or (obs_name is not None and read(folder, obs_name, True) != observation):
            return {"ok": False, "error": "plugin changed during validation"}
        return {"ok": True, **checked}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "worker timed out"}
    except (OSError, ValueError, UnicodeError, TypeError, RecursionError, OverflowError):
        return {"ok": False, "error": "plugin unavailable or invalid"}


def collect(folder, cfg, saved, now):
    results = []
    for plugin in cfg.get("machine_plugins", []):
        if not plugin.get("enabled", False):
            continue
        state = saved.get(plugin["name"], {})
        last = state.get("last_run")
        if state.get("config") != plugin or last is None or now < last or now - last >= plugin.get("every", 60):
            results.append((plugin["name"], run(folder, plugin["name"], list(cfg.get("machines", {})), now, plugin.get("timeout", 2))))
    return results


def visible(cfg, saved, now):
    """Only fresh successful observations from enabled plugins are shown."""
    result = {}
    for plugin in cfg.get("machine_plugins", []):
        state = saved.get(plugin["name"], {})
        at = state.get("observed_at")
        if not plugin.get("enabled", False) or state.get("config") != plugin or not state.get("ok") or at is None or not -30 <= now - at <= 300:
            continue
        for item in state.get("machines", []):
            name = item["name"]
            if name in cfg.get("machines", {}):
                result[name] = item if name not in result else {"name": name, "reachability": "unknown", "in_use": False, "conflict": True}
    return result
