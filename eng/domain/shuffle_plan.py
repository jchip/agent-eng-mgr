import json


def member(i, was, new):
    """What changes for this member, in lines."""
    if not was:
        return [f"new: {new['name']} ({i})"]
    if not new:
        return [f"leaves: {was['name']} ({i}). Its session stays open"]
    out = [f"renamed: {was['name']} -> {new['name']} ({i})" + ("" if not new.get("state") else
           ". AEM can't type into its window: rename its session yourself")] if was["name"] != new["name"] else []
    rest = [k for k in {**was, **new} if k != "name" and was.get(k) != new.get(k)]
    return out + [f"{new['name']}: {k} {json.dumps(was.get(k))} -> {json.dumps(new.get(k))}" for k in rest]


def heard_of(cfg, i): return [cfg["members"][i]["name"], ", ".join(cfg["meta"]["lead"])]
