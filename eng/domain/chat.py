"""Rules for chat text, references and people. A message carries no task or approval authority."""
import re
from unicodedata import category

from .errors import ValidationError

BODY, TITLE, TOPIC, REQUEST, PAGE = 4000, 60, 200, 100, 100
_LETTERS = {"dm": "d", "group": "g", "room": "r"}
_KINDS = {letter: kind for kind, letter in _LETTERS.items()}
_REF = re.compile(r"([dgr])([1-9][0-9]{0,17})")


def ref_of(kind, no):
    return f"{_LETTERS[kind]}{no}"


def parse_ref(ref):
    """(kind, number) of an ID like g2, or None for a name."""
    match = _REF.fullmatch(ref) if isinstance(ref, str) else None
    return (_KINDS[match[1]], int(match[2])) if match else None


def _text(what, text, most, lines=False):
    if not isinstance(text, str) or len(text) > most:
        raise ValidationError(f"{what}: expected a text of up to {most} characters")
    if any(category(c) in ("Cc", "Cs") and not (lines and c == "\n") for c in text):
        raise ValidationError(f"{what}: control characters are not allowed")
    return text


def body(text):
    if not _text("body", text, BODY, lines=True).strip():
        raise ValidationError("body: is empty")
    return text


def title(text):
    text = _text("name", text, TITLE).strip()
    if not text or parse_ref(text):
        raise ValidationError("name: is empty" if not text else f"name: {text} looks like a conversation ID")
    return text


def topic(text):
    return _text("topic", text, TOPIC).strip()


def request(text):
    if text is not None and not _text("request_id", text, REQUEST).strip():
        raise ValidationError("request_id: is empty")
    return text


def number(what, value, least=0, most=2 ** 63 - 1):
    if type(value) is not int or not least <= value <= most:
        raise ValidationError(f"{what}: expected a whole number from {least}" + (f" to {most}" if most < 2 ** 63 - 1 else ""))
    return value


def people(cfg):
    return {*cfg["members"], *cfg["meta"]["lead"]}


def person(cfg, name):
    """The team ID for an ID or a display name. An ID comes first."""
    ids = people(cfg)
    if isinstance(name, str) and name in ids:
        return name
    found = [who for who, m in cfg["members"].items() if isinstance(name, str) and m.get("name") == name]
    if len(found) != 1:
        raise ValidationError(f"{name} is the name of {', '.join(sorted(found))}: use an ID" if found else f"{name} is not on the team")
    return found[0]
