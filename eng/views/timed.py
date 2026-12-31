"""The same request details in the console and the dashboard."""
import re
import shlex

from .timers import stamp


def terminal_text(text):
    """Keep tabs and newlines but escape terminal controls in output and requests."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda m: f"\\x{ord(m[0]):02x}", text)


def details(item):
    spec, last = item["spec"], item["last"]
    trigger = spec["trigger"]
    rows = [f"Timing   {trigger['kind']} {trigger['value']}".rstrip(),
            f"Next run   {stamp(item['due']) if item['due'] else '-'}", f"Runs   {item['count']}"]
    if trigger["until"]:
        rows.append(f"Until   {stamp(trigger['until'])}")
    if trigger["max_runs"]:
        rows.append(f"Max runs   {trigger['max_runs']}")
    if "log" in spec:
        rows.extend(["Log   " + spec["log"], "Match   " + " or ".join(spec["matches"]),
                     f"Offset   {spec['pos']} bytes", "Runs count matching scans"])
    if spec.get("machine"):
        rows.append("Machine   " + spec["machine"])
    if spec.get("message"):
        rows.append("Message   " + spec["message"])
    if spec.get("argv") or spec.get("script"):
        rows.extend(f"{label}   {spec[key]}s" for key, label in (("eta", "ETA"), ("heartbeat", "Heartbeat")) if key in spec)
        rows.extend([f"Timeout   {spec['timeout']}s", "Directory   " + spec["cwd"]])
        if spec.get("script"):
            rows.extend(["Script   /bin/sh", spec["script"]])
        else:
            rows.append(("Script file   " if spec.get("sha256") else "Command   ") + shlex.join(spec["argv"]))
    rows.append("Wake   " + (f"match {spec['match']}" if spec.get("match") else spec["wake"]))
    if last:
        rows.append(f"Last run   {stamp(last['started'])}   {last['result']}")
        if last["late"]:
            rows.append("Started late")
        if last["changed"]:
            rows.append("Script file changed")
        if last["ended"]:
            rows.extend([f"Finished   {stamp(last['ended'])}", f"Exit   {last['rc']}"])
        if last["log"]:
            rows.append("Log   " + last["log"])
    return rows


def dashboard_item(item):
    spec, name = item["spec"], item["name"]
    if name == item["kind"]:
        name = spec.get("message") or spec.get("log") or shlex.join(spec.get("argv", ()))
        name = name or ("Inline script" if spec.get("script") else "Reminder")
    return dict(id=item["id"], kind=item["kind"].title(), owner=item["owner"], name=name,
                due=item["due"], status=item["status"], details=details(item))
