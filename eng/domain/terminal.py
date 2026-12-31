"""Terminal selection and endpoint identity from team settings."""
from .errors import ValidationError
from .values import PLAIN

ZELLIJ_ENDPOINT = "zellij:"


def selection(cfg):
    """Return the adapter and its socket or session, refusing ambiguous settings."""
    meta = cfg.get("meta", {})
    if not isinstance(meta, dict):
        raise ValidationError("meta: must be an object")
    if "terminal" not in meta:
        return "tmux", _socket(meta, "tmux", "meta.tmux")
    if "tmux" in meta:
        raise ValidationError("meta.terminal: cannot be combined with meta.tmux")
    terminal = meta["terminal"]
    if not isinstance(terminal, dict):
        raise ValidationError("meta.terminal: must be an object")
    adapter = terminal.get("adapter")
    if adapter == "tmux":
        if terminal.keys() - {"adapter", "socket"}:
            raise ValidationError("meta.terminal: tmux accepts only adapter and socket")
        return adapter, _socket(terminal, "socket", "meta.terminal.socket")
    if adapter == "zellij":
        session = terminal.get("session")
        if terminal.keys() - {"adapter", "session"}:
            raise ValidationError("meta.terminal: zellij accepts only adapter and session")
        if not isinstance(session, str) or not PLAIN.fullmatch(session):
            raise ValidationError("meta.terminal.session: expected a session name of up to 40 letters, digits or ._-")
        return adapter, session
    raise ValidationError("meta.terminal.adapter: expected tmux or zellij")


def _socket(settings, key, place):
    if key not in settings:
        return None
    socket = settings[key]
    if not isinstance(socket, str) or not socket.strip() or "\0" in socket:
        raise ValidationError(f"{place}: expected a socket name or path")
    if socket.startswith(ZELLIJ_ENDPOINT) and PLAIN.fullmatch(socket[len(ZELLIJ_ENDPOINT):]):
        raise ValidationError(f"{place}: uses the endpoint name of a zellij session")
    return socket


def endpoint(cfg):
    """Return the tmux socket, None for default tmux, or a tagged Zellij session."""
    adapter, target = selection(cfg)
    return ZELLIJ_ENDPOINT + target if adapter == "zellij" else target
