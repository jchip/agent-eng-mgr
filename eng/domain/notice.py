from .errors import ValidationError
from .values import ActionKind, NoticeMark


def notice(mark, key, member, task, text, helper, types=None):
    mark = NoticeMark(mark)
    if (mark == NoticeMark.ACT) != (types is not None):
        raise ValidationError("only an ACT notice carries an action")
    if types is not None:
        types = ActionKind(types).value
    return dict(mark=mark.value, key=key, member=member, task=task, text=text, helper=helper, types=types)
