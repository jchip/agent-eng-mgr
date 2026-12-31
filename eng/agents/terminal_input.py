"""Pane readings and guarded keys for input delivery, through the team's terminal adapter."""
from functools import partial

from domain.terminal import selection
from . import terminal
from .tmux import Tmux


class TmuxInput(Tmux):
    def __init__(self, socket, run=None):
        super().__init__(socket)
        if run:
            self._run = run

    def snapshot(self, pane, fields, styled=False):
        """([value], screen) from one command, so that both show the same moment. None when unavailable."""
        form = " ".join(f"#{{{field}}}" for field in fields)
        got = self._run("display-message", "-p", "-t", pane, form, ";",
                        "capture-pane", "-p", *(["-e"] if styled else []), "-t", pane)
        header, sep, screen = (got or "").partition("\n")
        return (header.split(), screen) if sep else None

    def send(self, pane, key, fields):
        return super().send(pane, key, dict(fields))


class DriverInput:
    """A terminal without atomic reads or a copy mode to report."""
    def __init__(self, driver):
        self.server, self.capture, self._driver = driver.server, driver.capture, driver

    def _values(self, pane, fields):
        rows = [row for row in self._driver.panes() if row["pane_id"] == pane]
        if len(rows) != 1:
            return None
        return [rows[0].get(field) or ("0" if field == "pane_in_mode" else "") for field in fields]

    def snapshot(self, pane, fields, styled=False):
        """([value], screen) when the values are the same before and after the capture, else None."""
        for _ in range(3):
            before = self._values(pane, fields)
            screen = None if before is None else self.capture(pane, styled)
            if screen is None:
                return None
            if self._values(pane, fields) == before:
                return before, screen
        return None

    def send(self, pane, key, fields):
        return self._driver.send(pane, key, {name: value for name, value in dict(fields).items() if name != "pane_in_mode"})


def driver(cfg, run=None):
    """A tmux command runner counts only for the legacy meta.tmux setting. Explicit settings never reach it."""
    adapter, target = selection(cfg)
    if adapter != "tmux":
        return DriverInput(terminal.backend(cfg))
    legacy = "terminal" not in cfg.get("meta", {})
    return TmuxInput(target, partial(run, cfg) if run and legacy else None)
