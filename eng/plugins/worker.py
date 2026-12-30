"""Fixed, data-only machine snapshot validator. No plugin code is executed."""
import json
import math
import sys


def unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate field")
        out[key] = value
    return out


def validate(request):
    if set(request) != {"doc", "machines", "now"} or not isinstance(request["doc"], str):
        raise ValueError("invalid request")
    known, now = request["machines"], request["now"]
    if not isinstance(known, list) or len(known) > 128 or not all(isinstance(x, str) for x in known):
        raise ValueError("invalid machines")
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError("invalid clock")
    doc = json.loads(request["doc"], object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid number")))
    if not isinstance(doc, dict) or set(doc) != {"version", "observed_at", "machines"} or type(doc["version"]) is not int or doc["version"] != 1:
        raise ValueError("invalid schema")
    at = doc["observed_at"]
    if type(at) not in (int, float) or not math.isfinite(at) or not now - 300 <= at <= now + 30:
        raise ValueError("observation is stale or in the future")
    entries, seen = doc["machines"], set()
    if not isinstance(entries, list) or len(entries) > 128:
        raise ValueError("invalid machine list")
    for item in entries:
        if not isinstance(item, dict) or not {"name", "reachability", "in_use"} <= set(item) <= {"name", "reachability", "in_use", "in_use_by"}:
            raise ValueError("invalid machine entry")
        name, status, used = item["name"], item["reachability"], item["in_use"]
        if not isinstance(name, str) or name not in known or name in seen:
            raise ValueError("unknown or duplicate machine")
        if status not in ("reachable", "asleep", "unreachable", "unknown") or type(used) is not bool:
            raise ValueError("invalid machine status")
        owner = item.get("in_use_by")
        if (used and (not isinstance(owner, str) or not owner.strip() or len(owner) > 80 or not owner.isprintable())) or (not used and owner is not None):
            raise ValueError("invalid machine owner")
        seen.add(name)
    return {"observed_at": at, "machines": entries}


def main():
    try:
        raw = sys.stdin.buffer.read(131073)
        if len(raw) > 131072:
            raise ValueError("input too large")
        result = validate(json.loads(raw, object_pairs_hook=unique))
        print(json.dumps({"ok": True, **result}, ensure_ascii=True))
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        print(json.dumps({"ok": False, "error": "invalid plugin data"}))


if __name__ == "__main__":
    main()
