"""Select a terminal driver and identify panes without driver commands."""
import os
from typing import NamedTuple

from domain.terminal import selection
from domain.values import PANE


class Target(NamedTuple):
    """A delivery target and its verified settings, pane and process identities."""
    terminal: object
    settings: tuple
    pane: tuple
    processes: tuple

    @property
    def tmux(self):
        """Legacy command arguments for existing delivery callers."""
        return self.terminal.arguments


def backend(cfg):
    adapter, target = selection(cfg)
    if adapter == "tmux":
        from .tmux import Tmux        # late, because tmux needs shell, and shell loads this module
        return Tmux(target)
    from .zellij import Zellij
    return Zellij(target)


def current_pane(cfg):
    adapter, target = selection(cfg)
    if adapter == "tmux":
        if "TMUX" not in os.environ:  # a pane number alone names no server to check against
            pane = os.environ.get("TMUX_PANE", "")
            return pane if PANE.fullmatch(pane) else None
        return backend(cfg).current_pane()
    pane = "%" + os.environ.get("ZELLIJ_PANE_ID", "")
    if os.environ.get("ZELLIJ_SESSION_NAME") == target and PANE.fullmatch(pane):
        if any(row["pane_id"] == pane and row["pane_dead"] == "0" and row["session_name"] == target
               for row in backend(cfg).panes()):
            return pane
    return None


def location(cfg, pane):
    if not isinstance(pane, str) or not PANE.fullmatch(pane):
        return None
    for row in backend(cfg).panes():
        if row["pane_id"] == pane and row["pane_dead"] == "0":
            label = "{session_name}:{window_index} {window_name} {pane_id}".format_map(row)
            return "".join(ch if ch.isprintable() else " " for ch in label)
    return None
