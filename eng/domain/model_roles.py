"""Model family policy and stable display names for managed members."""
from copy import deepcopy
import re

from .errors import No

UNKNOWN = "unknown"
BLOCKED = "codex-auto-review"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}")
FAMILY_NAME = re.compile(r"[a-z]+")
_FAMILIES = {
    "claude": {"fable": "principal", "opus": "staff", "sonnet": "senior", "haiku": "junior"},
    "gemini": {"carbon": "principal", "neon": "staff", "helium": "senior", "hydrogen": "junior"},
    "gpt": {"astra": "principal", "sol": "staff", "terra": "senior", "luna": "junior", "reserve": "junior"},
}
VENDORS = tuple(_FAMILIES)
_VERSION = r"[0-9]+(?:[.-][0-9]+)*"
_EFFORT = r"(?:low|medium|high|xhigh)"                     # agy: gemini-4-neon-high, Gemini Neon (High)
_FAMILY = re.compile(rf"(?:({'|'.join(VENDORS)})-(?:{_VERSION}-)?)?({FAMILY_NAME.pattern})"
                     rf"(?:-{_VERSION})?(?:-(?:latest|preview|thinking))?"
                     rf"(?:-(?:{_EFFORT}|\({_EFFORT}\)))?")


def blocked(model):
    return model.strip().casefold() == BLOCKED


def model_rank(model, overrides=None):
    """Identify a family across versions, requiring a vendor for ambiguous names."""
    label = "-".join(model.casefold().split())
    match = _FAMILY.fullmatch(label)
    if not match:
        return UNKNOWN
    vendor, family = match.groups()
    if vendor is None and family == "reserve":
        return UNKNOWN
    overrides = overrides or {}
    ranks = [rank for v in ((vendor,) if vendor else VENDORS)
             if (rank := overrides.get(v, {}).get(family, _FAMILIES[v].get(family)))]
    return ranks[0] if len(ranks) == 1 else UNKNOWN


def configured_model(cfg, who):
    """Resolve a launch model, if set, using the assistant-specific default."""
    meta = cfg["meta"]
    if who in cfg["members"]:
        member = cfg["members"][who]
        agent, explicit = member.get("agent", "claude"), member.get("model")
    else:
        agent = meta.get("lead_agents", {}).get(who, "claude")
        explicit = meta.get("lead_models", {}).get(who)
    return explicit or meta.get("model_defaults", {}).get(agent)


def model_target(member):
    return [member.get("agent", "claude"), member.get("pane"), member.get("model")]


def effective_model(member):
    observed = member.get("model_observation", {})
    return observed.get("model", member["model"])


def assign_roles(cfg, *, previous=None):
    """Copy the team, reserve chosen and surviving names, and fill the lowest free numbers."""
    cfg = deepcopy(cfg)
    members = cfg["members"]
    previous = previous or {}
    used = set(members) | set(cfg.get("meta", {}).get("lead", []))
    used.update(m.get("group") for m in members.values())
    used.update(m.get("name_override" if "model" in m else "name") for m in members.values())
    pending = {}
    for who, m in members.items():
        if "model" not in m:
            if m.get("seniority") == m.get("model_seniority"):
                m.pop("seniority", None)
            m.pop("model_seniority", None)
            m.pop("model_observation", None)
            continue
        if blocked(m["model"]):
            raise No(f"members.{who}.model: {BLOCKED} is reserved for automatic reviews")
        if m.get("model_observation", {}).get("target") != model_target(m):
            m.pop("model_observation", None)
        rank = model_rank(effective_model(m), cfg.get("model_roles"))
        if not m.get("seniority") or m["seniority"] == m.get("model_seniority"):
            m["seniority"] = m["model_seniority"] = rank
        else:
            m.pop("model_seniority", None)
        if "name_override" in m:
            m["name"] = m["name_override"]
            continue
        rank = m["seniority"]
        name = m.get("name", previous.get(who, {}).get("name", ""))
        if re.fullmatch(rf"{rank}-[1-9][0-9]*", name) and (name not in used or name == who):
            m["name"] = name
            used.add(name)
        else:
            pending[who] = rank
    for who, rank in pending.items():
        n = 1
        while (name := f"{rank}-{n}") in used and name != who:
            n += 1
        used.add(name)
        members[who]["name"] = name
    return cfg
