"""Serve AEM's Codex statusline over newline-delimited MCP stdio."""

import json
import re
import sys


URI = "ui://aem/statusline"
STATE_KEY = "com.openai/codex-statusline-state"
RESOURCE = {"name": "statusline", "uri": URI, "mimeType": "application/json"}
TOOL = {
    "name": "statusline",
    "title": "AEM statusline",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}},
}
# Match the model and UUID forms understood by the Codex screen adapter.
_MODEL = re.compile(r"gpt-(?:[0-9]+(?:\.[0-9]+)?(?:-[a-z0-9]+)*(?: [a-z][a-z0-9-]*)?|reserve)|codex-auto-review",
                    re.ASCII | re.IGNORECASE)
_THREAD = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_EFFORT = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
_STATES = {"starting": "Starting", "ready": "Ready", "working": "Working",
           "waiting": "Waiting", "thinking": "Thinking"}


def _object(value):
    return value if isinstance(value, dict) else {}


def render(snapshot):
    thread = _object(_object(snapshot).get("thread"))
    model = _object(thread.get("model"))
    parts = []
    for name in (model.get("display_name"), model.get("id")):
        if isinstance(name, str) and len(name) <= 48 and _MODEL.fullmatch(name):
            effort = model.get("reasoning_level")
            parts.append(f"{name} {effort}" if isinstance(effort, str) and effort in _EFFORT else name)
            break
    context = _object(_object(thread.get("usage")).get("context"))
    used = context.get("used_percentage")
    if type(used) in (float, int) and 0 <= used <= 100:
        parts.append(f"Context {round(100 - used)}% left")
    thread_id = thread.get("id")
    if isinstance(thread_id, str) and _THREAD.fullmatch(thread_id):
        parts.append(thread_id)
    state = _object(thread.get("agent")).get("state")
    parts.append(_STATES.get(state, "Starting") if isinstance(state, str) else "Starting")
    return " · ".join(parts)


def respond(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "aem-statusline", "version": "1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == TOOL["name"]:
        return {"content": [{"type": "text", "text": f"The statusline resource is {URI}."}]}
    if method == "resources/list":
        return {"resources": [RESOURCE]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read" and params.get("uri") == URI:
        snapshot = _object(params.get("_meta")).get(STATE_KEY)
        return {"contents": [{"uri": URI, "mimeType": RESOURCE["mimeType"], "text": json.dumps(render(snapshot))}]}
    if method in ("tools/call", "resources/read"):
        raise ValueError
    raise KeyError(method)


def _error(reply, code, message):
    return {**reply, "error": {"code": code, "message": message}}


def handle(line):
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        request = json.loads(line)
    except (ValueError, RecursionError):
        return _error(reply, -32700, "Parse error")
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or "id" in request and type(request["id"]) not in (str, int)):
        return _error(reply, -32600, "Invalid request")
    if "id" not in request:
        return None
    reply["id"] = request["id"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _error(reply, -32602, "Invalid parameters")
    try:
        return {**reply, "result": respond(request["method"], params)}
    except KeyError:
        return _error(reply, -32601, "Method not found")
    except ValueError:
        return _error(reply, -32602, "Invalid parameters")


if __name__ == "__main__":
    for line in sys.stdin.buffer:
        if (reply := handle(line)) is not None:
            print(json.dumps(reply), flush=True)
