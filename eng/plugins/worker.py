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


def parse(text):
    return json.loads(text, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid number")))


def identifier(value):
    return (isinstance(value, str) and 1 <= len(value) <= 40 and value[0].isascii() and value[0].isalnum()
            and all(c.isascii() and (c.isalnum() or c in "._-") for c in value))


def map_entries(mapping, entries):
    if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 64:
        raise ValueError("invalid mapping")
    for label, rule in mapping.items():
        if (not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable()
                or not isinstance(rule, dict) or set(rule) != {"reachability", "in_use"}
                or rule["reachability"] not in ("reachable", "asleep", "unreachable", "unknown")
                or type(rule["in_use"]) is not bool):
            raise ValueError("invalid rule")
    if not isinstance(entries, list) or len(entries) > 128:
        raise ValueError("invalid observations")
    mapped = []
    for item in entries:
        if not isinstance(item, dict) or not {"name", "status"} <= set(item) <= {"name", "status", "in_use_by"}:
            raise ValueError("invalid observation")
        status = item["status"]
        if not isinstance(status, str) or not status.strip() or len(status) > 80 or not status.isprintable():
            raise ValueError("invalid status")
        rule = mapping.get(status, {"reachability": "unknown", "in_use": False})
        owner = item.get("in_use_by")
        if owner is not None and (not isinstance(owner, str) or not owner.strip() or len(owner) > 80 or not owner.isprintable()):
            raise ValueError("invalid owner")
        if status in mapping and not rule["in_use"] and owner is not None:
            raise ValueError("unexpected owner")
        mapped.append({"name": item["name"], **rule, **({"in_use_by": owner} if rule["in_use"] else {})})
    return mapped


def snapshot(doc, known, now):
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


def validate(request):
    if not isinstance(request, dict) or not isinstance(request.get("doc"), str):
        raise ValueError("invalid request")
    known, now = request.get("machines"), request.get("now")
    if not isinstance(known, list) or len(known) > 128 or not all(isinstance(x, str) for x in known):
        raise ValueError("invalid machines")
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError("invalid clock")
    doc = parse(request["doc"])
    if isinstance(doc, dict) and type(doc.get("version")) is int and doc["version"] == 2:
        if set(request) != {"doc", "machines", "now", "observation"} or not isinstance(request["observation"], str):
            raise ValueError("invalid request")
        if set(doc) != {"version", "observation", "mapping"} or not identifier(doc["observation"]):
            raise ValueError("invalid definition")
        data = parse(request["observation"])
        if not isinstance(data, dict) or set(data) != {"observed_at", "machines"}:
            raise ValueError("invalid observation file")
        doc = {"version": 1, "observed_at": data["observed_at"], "machines": map_entries(doc["mapping"], data["machines"])}
    elif set(request) != {"doc", "machines", "now"}:
        raise ValueError("invalid request")
    return snapshot(doc, known, now)


def main():
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("input too large")
        result = validate(json.loads(raw, object_pairs_hook=unique))
        print(json.dumps({"ok": True, **result}, ensure_ascii=True))
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        print(json.dumps({"ok": False, "error": "invalid plugin data"}))


if __name__ == "__main__":
    main()
