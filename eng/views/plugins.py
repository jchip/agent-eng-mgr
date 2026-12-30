"""Read-only rows for configured check plugins."""
import shlex
import time

from .cells import ago, clean
from .navigation import Row


def stamp(at):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


def plugins_part(s, now):
    rows = []
    entries = [(c, "check") for c in s.get("checks", [])] + [(p, "machine") for p in s.get("machine_plugins", [])]
    for check, kind in entries:
        name = check["name"]
        state = s.get("check_state" if kind == "check" else "machine_plugin_state", {}).get(name) or {}
        history = (state.get("history") or [])[-5:]
        enabled = check.get("enabled", kind == "check")
        last, every, timeout = state.get("last_run"), check.get("every", 60), check.get("timeout", 10)
        health = ("ok" if history[-1]["ok"] else "error") if history else (
            "error" if state.get("err_seq") is not None else "ok" if state.get("ok_at") is not None else "pending")
        result = clean(history[-1].get("summary", "")) if history else ""
        at = state.get("observed_at")
        if kind == "machine" and state and state.get("config") != check:
            health, result = "pending", "Configuration changed"
        elif kind == "machine" and enabled and health == "ok" and (at is None or now - at > 300):
            health, result = "error", "Snapshot expired"
        if not result:
            result = "No saved result" if health != "pending" else "Not run yet"
        last_text = f"{ago(now - last)} ago" if last is not None else "never"
        due = last + every if last is not None else None
        next_text = "disabled" if not enabled else "due" if due is None or due <= now else f"in {ago(due - now)}"
        command = "Command   " + clean(shlex.join(check.get("run", []))) if kind == "check" else "Data file   plugins/" + clean(name) + ".json"
        recent = [f"{stamp(item['at'])}  {'ok' if item['ok'] else 'error'}  {clean(item.get('summary', ''))}"
                  for item in reversed(history)]
        name_text = clean(name)
        rows.append(Row([(name_text + "  ", "bold"), ("enabled  " if enabled else "disabled  ", "cyan" if enabled else "dim"),
                         (health + "  ", {"ok": "green", "error": "red", "pending": "dim"}[health]),
                         (f"last {last_text}  next {next_text}  {result}", "")],
                        (kind, name), "Plugin · " + name_text,
                        "Status   " + ("enabled" if enabled else "disabled") + " · " + health,
                        command, f"Every   {every}s", f"Timeout   {timeout if kind == 'check' else check.get('timeout', 2)}s",
                        f"Last run   {stamp(last) if last is not None else 'never'}",
                        f"Next run   {stamp(due) if enabled and due is not None else 'due now' if enabled else 'disabled'}",
                        "Result   " + result, *(["Recent history", *recent] if recent else [])))
    return "🧩", "Plugins", "cyan", str(len(rows)) if rows else "no check plugins", rows
