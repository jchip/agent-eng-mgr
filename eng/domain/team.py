from .errors import No


def names_in(cfg):
    return set(cfg["members"]) | {m["group"] for m in cfg["members"].values()}


def called(cfg, who):
    """The name of a member today. Leads and groups are their own names."""
    return cfg["members"].get(who, {}).get("name", who)


def lead_only(cfg, who, what):
    if who not in cfg["meta"]["lead"]:
        raise No(f"only {', '.join(cfg['meta']['lead'])} can {what}")


def lead_pane(cfg, who):
    """A pane pinned exclusively to this lead."""
    panes = cfg["meta"].get("lead_panes", {})
    pane = panes.get(who)
    if (who in cfg["meta"]["lead"] and pane and list(panes.values()).count(pane) == 1
            and all(member.get("pane") != pane for member in cfg["members"].values())):
        return pane


def union(parts, lo, hi):
    """The merged parts, cut to lo..hi."""
    merged = []
    for a, b in sorted((max(a, lo), min(b, hi)) for a, b in parts if min(b, hi) > max(a, lo)):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def cut(parts, others):
    """The parts without the others, both merged."""
    out = []
    for a, b in parts:
        for c, d in others:
            if c < b and d > a:
                if c > a:
                    out.append((a, c))
                a = max(a, d)
        if b > a:
            out.append((a, b))
    return out
