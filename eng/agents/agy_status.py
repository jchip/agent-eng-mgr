"""Read the model and effort from an agy footer or a custom status line."""

import re


_LEVELS = r"low|medium|high|xhigh|max"
_EFFORT = re.compile(_LEVELS, re.I)
_PAREN_EFFORT = re.compile(rf"(.+?)\s+\(({_LEVELS})\)", re.I)
_PERCENT = r"(?:100|[0-9]{1,2})%"
_DURATION = r"[0-9]+[dhms](?:\s*[0-9]+[dhms])*"
_USAGE = re.compile(rf"\s+(?:·\s+)?(?:[▀-▟]+\s+{_PERCENT}(?:\s*\({_DURATION}\)|\s+resets\s+{_DURATION})?"
                    rf"|resets\s+{_DURATION})$", re.I)
_USAGE_FRAGMENT = re.compile(r"[▀-▟]|\sresets\b", re.I)
_CUSTOM_LABEL = re.compile(r"(?:model|effort|ctx|context|quota|reset|status|state|workspace)\s*:\s*\S", re.I)
_FIELD = re.compile(r"(model|effort)\s*:\s*(.*)", re.I)
_AD = re.compile(r"(?:advertisement|promoted|sponsored)\s*:", re.I)
_AUTO_PREFIX = "auto · "


def _model_status(label):
    label = _USAGE.sub("", label)
    if not label or _USAGE_FRAGMENT.search(label) or _AD.match(label):
        return None
    if label.startswith(_AUTO_PREFIX):
        label = label[len(_AUTO_PREFIX):]
        if " · " not in label or _AD.match(label):
            return None
    model, sep, effort = label.rpartition(" · ")
    if not sep:
        return None if label.endswith(" ·") else {"model": label}
    if model.strip() and _EFFORT.fullmatch(effort.strip()):
        return {"model": model.rstrip(), "effort": effort.strip()}
    return None


def _custom_status(rows):
    fields = {}
    for row in rows:
        parts = [part.strip() for part in row.split("|")]
        if not any(_CUSTOM_LABEL.match(part) for part in parts) or any(_AD.match(part) for part in parts):
            return None
        for part in parts:
            if match := _FIELD.fullmatch(part):
                key, val = match[1].casefold(), match[2]
                if key in fields or not val:
                    return None
                fields[key] = val
    model, effort = fields.get("model"), fields.get("effort", "").casefold()
    if effort and (not model or not _EFFORT.fullmatch(effort)):
        return None
    if model and (match := _PAREN_EFFORT.fullmatch(model)):
        model, suffix = match[1], match[2].casefold()
        if effort and effort != suffix:
            return None
        effort = suffix
    return {**({"model": model} if model else {}), **({"effort": effort} if effort else {})}
