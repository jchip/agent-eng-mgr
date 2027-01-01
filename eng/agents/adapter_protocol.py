"""The part of a driver exchange shared by the SSH and embedded transports."""
from domain import remote


def status(who, seen, session):
    fields = {k: seen[k] for k in ("state", "used", "quota", "model") if k in seen}
    return dict(type="status", who=who, session=session, **fields)


def perform(act, action, args):
    """Only explicit proof that nothing was sent permits another attempt."""
    try:
        result = act(action, args)
    except Exception as error:
        return remote.UNCERTAIN, type(error).__name__
    if result is True:
        return remote.DELIVERED, ""
    if isinstance(result, str):
        return remote.REFUSED, result
    return remote.UNCERTAIN, "not confirmed"


def outcome(id, who, result, reason):
    return dict(type="outcome", id=id, who=who, result=result, reason=reason)
