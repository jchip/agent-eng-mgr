"""Keep literal input and Enter behind the same screen checks."""
import re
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


    @staticmethod
    def send_if(pane, line, fields, send):
        """Send fixed input or Enter if tmux still sees the expected pane state."""
        if line is not None and not isinstance(line, FixedLine):
            raise TypeError("expected a fixed line")
        # FixedLine operands exclude quotes and tmux command separators.
        keys = f"-l -- '{line}'" if line is not None else "Enter"
        return InputLineGuard._send_if(pane, keys, fields, send)

    @staticmethod
    def skip_agy_survey(pane, fields, send):
        """Send the one survey skip key on the verified agy pane."""
        return InputLineGuard._send_if(pane, "0", fields, send)

    @staticmethod
    def restore_claude_composer(pane, fields, send):
        """Toggle the verified detailed transcript with the fixed key."""
        return InputLineGuard._send_if(pane, "C-o", fields, send)

    @staticmethod
    def _send_if(pane, keys, fields, send, *, remove=False):
        if not PANE.fullmatch(pane):
            return False
        gate = "1"
        for key, value in fields:
            if not re.fullmatch(r"[a-z_]+", key) or not re.fullmatch(r"[\w%./-]+|[$@][0-9]+", value):
                return False
            gate = f"#{{&&:{gate},#{{==:#{{{key}}},{value}}}}}"
        command = "kill-pane" if remove else "send-keys"
        result = send("if-shell", "-F", "-t", pane, gate,
                      f"{command} -t {pane} {keys}; display-message -p sent",
                      "display-message -p refused")
        return result is not None and result.strip() == "sent"

    @staticmethod
    def _shell_fields(pane, fields):
        from .shell import FIELDS
        if fields and fields[-1] == ("bracket_paste_flag", "1"):
            fields = fields[:-1]
        keys = tuple(k for k, _ in fields)
        return keys in (FIELDS, (*FIELDS, "window_name")) and dict(fields).get("pane_id") == pane

    @staticmethod
    def launch(pane, line, fields, send, *, enter=False):
        """Hex keeps shell quoting and separators out of tmux's command parser."""
        from .shell import LaunchLine
        if type(line) is not LaunchLine:
            raise TypeError("expected a fixed launch command")
        if not InputLineGuard._shell_fields(pane, fields):
            return False
        data = line.encode()
        if not enter and fields[-1] == ("bracket_paste_flag", "1"):
            # One ZLE redraw avoids overwriting the first wrap at the wrong column.
            data = b"\x1b[200~" + data + b"\x1b[201~"
        keys = "Enter" if enter else "-H " + data.hex(" ")
        return InputLineGuard._send_if(pane, keys, fields, send)

    @staticmethod
    def remove_shell(pane, fields, send):
        if not InputLineGuard._shell_fields(pane, fields):
            return False
        return InputLineGuard._send_if(pane, "", fields, send, remove=True)
