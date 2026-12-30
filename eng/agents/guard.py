"""Keep literal input and Enter behind the same screen checks."""
import time

from domain.values import FixedLine, PANE


class InputLineGuard:
    @staticmethod
    def type_safely(pane, line, read, send, before_enter=None):
        if not isinstance(line, FixedLine):
            raise TypeError("expected a fixed line")
        if not PANE.fullmatch(pane):
            return "invalid pane"
        before = read()
        if before is None:
            return "no input line is to be seen"
        if before:
            return "a text stands in its input line"
        if send("send-keys", "-t", pane, "-l", "--", line) is None:
            return "could not type the line"
        for _ in range(30):
            time.sleep(0.1)
            if read() == "".join(line.split()):
                if before_enter:
                    before_enter()
                if send("send-keys", "-t", pane, "Enter") is None:
                    return "could not send Enter"
                return None
        return "the typed line doesn't stand there as it should"
