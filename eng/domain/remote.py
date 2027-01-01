"""The messages between the central team and a connector on another machine. Plain data, no transport."""
import re

from .errors import ValidationError
from .values import FixedLine

VERSION = 2
LIMIT = 256 * 1024              # bytes of one message
DELIVERED, REFUSED, UNCERTAIN = "delivered", "refused", "uncertain"
UNKNOWN = "unknown"             # only the answer to a query: this journal never saw the action, and will not act on it any more
STATES = ("idle", "busy", "waiting", "shell", "unreadable", "gone")
ID = re.compile("[0-9a-f]{32}")
_OPTIONAL = "?"
MEMBER = {"session": str, "actions": list, "last": int, "agent?": str}        # of a hello

# Fields of each message. A trailing ? marks an optional one. Any other field is refused.
ACTIONS = {name: {} for name in ("save", "clear", "compact", "stop", "later", "end-wait", "inbox")}
ACTIONS["next"] = {"task?": int}
REQUESTS = {"next": {"task?": int}, "report": {"task": int, "state": str, "line": str, "text?": str,
                                  "keep?": bool, "escalate?": bool, "no_compact?": bool}, "inbox": {},
            "chat-read": {"chat": str, "after?": int}, "chat-send": {"chat": str, "body": str},
            "chat-ack": {"chat": str, "through": int}}
TO_CENTRAL = {"hello": {"version": int, "journal": str, "run": str, "boot": int, "dial": int, "members": dict, "to?": str},
              "status": {"who": str, "state": str, "session": str, "used?": int, "quota?": float, "model?": str},
              "outcome": {"id": str, "who": str, "result": str, "reason?": str},
              "request": {"id": str, "who": str, "n": int, "op": str, "args": dict}}
TO_CONNECTOR = {"welcome": {"members": list}, "refuse": {"reason": str}, "query": {"id": str, "who": str, "seq": int},
                "action": {"id": str, "who": str, "seq": int, "session": str, "action": str, "args": dict},
                "reply": {"id": str, "ok": bool, "text": str, "unknown?": bool}}


def fields(value, spec, what):
    """The value itself when it has exactly these fields and types."""
    if not isinstance(value, dict):
        raise ValidationError(f"{what}: expected an object")
    names = {name.rstrip(_OPTIONAL): kind for name, kind in spec.items()}
    missing = [n for n in spec if not n.endswith(_OPTIONAL) and n not in value]
    wrong = [n for n, v in value.items() if n not in names or type(v) is not names[n]]
    if missing or wrong:
        raise ValidationError(f"{what}: missing or wrong {', '.join(sorted(map(str, [*missing, *wrong])))}")
    return value


def message(value, known):
    """Check one message and return its kind and fields."""
    if not isinstance(value, dict) or not isinstance(value.get("type"), str) or value["type"] not in known:
        raise ValidationError("unknown message")
    kind = value["type"]
    body = fields({k: v for k, v in value.items() if k != "type"}, known[kind], kind)
    if "id" in body and not ID.fullmatch(body["id"]):
        raise ValidationError(f"{kind}: bad id")
    if kind == "status" and body["state"] not in STATES:
        raise ValidationError("status: unknown state")
    if kind == "outcome" and body["result"] not in (DELIVERED, REFUSED, UNCERTAIN, UNKNOWN):
        raise ValidationError("outcome: unknown result")
    if kind == "action":
        action(body["action"], body["args"])
    if kind == "request":
        if body["op"] not in REQUESTS:
            raise ValidationError("request: unknown operation")
        fields(body["args"], REQUESTS[body["op"]], body["op"])
    return kind, body


def action(name, args):
    if name not in ACTIONS:
        raise ValidationError(f"no remote action {name}")
    return name, fields(args, ACTIONS[name], name)


def action_of(line, who):
    """The action of a fixed line that the loop gives to a send command. The text itself never leaves."""
    text = FixedLine.unlabelled(line.strip())
    if not FixedLine.is_fixed(text):
        raise ValidationError("expected a fixed line")
    if text.startswith("/"):
        return action(text[1:].split()[0], {})
    words = text.split()
    if words[-1] != who:
        raise ValidationError("the line is for another member")
    return action(words[3], {})
