"""Only the commands defined here may be sent to a pane."""
import re
from enum import Enum

from .errors import ValidationError

PLAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PANE = re.compile(r"%[0-9]+")
PATH = re.compile(r"/[\w./-]+")
_LABEL = re.compile(rf"\({PLAIN.pattern}\) (?=Run: )")
_RUN = re.compile(r"Run: python3 (/\S+/eng\.py) ([a-z-]+) --dir (\S+) --from (\S+)")


class ActionKind(str, Enum):
    NEXT = "next"
    SAVE = "save"
    LEAD_SAVE = "lead-save"
    LEAD_RESTORE = "lead-restore"
    CLEAR = "clear"
    RENAME = "rename"
    COMPACT = "compact"
    STOP = "stop"
    LATER_CMD = "later"
    END_WAIT = "end-wait"
    RESTART = "restart"
    WAKE_LEAD = "notices"
    INBOX = "inbox"

    def is_typed_line(self):
        return self != ActionKind.RESTART


NO_ENTER = "AEM sender: no Enter was sent"      # the last line of a built-in sender that refused before Enter


class FixedLine(str):
    """An immutable string constructed from a closed list and checked operands."""

    def __new__(cls, action, who, *, program="", folder="", name=""):
        action = ActionKind(action)
        if not action.is_typed_line():
            raise ValidationError(f"AEM never types: {action.value}")
        if not PLAIN.fullmatch(who):
            raise ValidationError(f"bad member: {who}")
        if action in (ActionKind.CLEAR, ActionKind.COMPACT):
            text = "/" + action.value
        elif action == ActionKind.RENAME:
            if not PLAIN.fullmatch(name):
                raise ValidationError(f"bad name: {name}")
            text = "/rename " + name
        else:
            if not PATH.fullmatch(program) or not PATH.fullmatch(folder):
                raise ValidationError("path has unsupported characters")
            text = f"Run: python3 {program} {action.value} --dir {folder} --from {who}"
        return super().__new__(cls, text)

    @classmethod
    def is_fixed(cls, text):
        """True only for a complete line that AEM itself can type."""
        try:
            if match := _RUN.fullmatch(text):
                program, action, folder, who = match.groups()
                return cls(action, who, program=program, folder=folder) == text
            if text.startswith("/rename "):
                return cls(ActionKind.RENAME, "member", name=text[8:]) == text
        except ValueError:
            return False
        return text in ("/clear", "/compact")

    @classmethod
    def lead_checkpoint_prompt(cls, text):
        if not isinstance(text, str):
            return None
        text = cls.unlabelled(text)
        match = _RUN.fullmatch(text)
        actions = (ActionKind.LEAD_SAVE, ActionKind.LEAD_RESTORE, ActionKind.WAKE_LEAD)
        if match and match[2] in actions and cls.is_fixed(text):
            return text

    def labelled(self, project):
        """The Run: line behind its project, as in (example) Run: ... Unchanged for a slash command or an unsafe name."""
        if not self.startswith("Run: ") or not PLAIN.fullmatch(project):
            return self
        return super().__new__(type(self), f"({project}) {self}")

    @staticmethod
    def unlabelled(text):
        match = _LABEL.match(text)
        return text[match.end():] if match else text


class TaskState(str, Enum):
    READY = "READY"
    RUNNING = "RUNNING"
    WAITS = "WAITS"
    RED = "RED"
    NOGO = "NOGO"
    DONE = "DONE"
    DROPPED = "DROPPED"

    def is_open(self):
        return self not in (TaskState.DONE, TaskState.DROPPED)


class DeliveryStage(str, Enum):
    BEFORE_PASTE = "before-paste"
    BEFORE_ENTER = "before-enter"
    SUBMISSION = "submission"
    QUEUE = "queue"
    TIMEOUT = "timeout"


class ReportKind(str, Enum):
    GREEN = "GREEN"
    DONE = "DONE"
    RED = "RED"
    QUESTION = "QUESTION"
    GO = "GO"
    NOGO = "NOGO"
    RED_KEEP = "RED_KEEP"
    WAIT = "WAIT"
    ANSWER = "ANSWER"

    def target_state(self):
        return {"DONE": TaskState.DONE, "GO": TaskState.DONE, "RED": TaskState.RED,
                "NOGO": TaskState.RED, "QUESTION": TaskState.WAITS,
                "WAIT": TaskState.READY, "ANSWER": TaskState.READY}.get(self)


class NoticeMark(str, Enum):
    NOW = "NOW"
    ACT = "ACT"
    LATER = "LATER"

    def sort_rank(self):
        return list(NoticeMark).index(self)


class LoopMode(str, Enum):
    LIVE = "live"
    DRY = "dry"
    OFF = "off"
