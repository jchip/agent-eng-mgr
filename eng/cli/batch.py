"""`aem add --batch FILE`: a JSON array of tasks. Its fields are the long options of `aem add`."""
import argparse
import json
import re
import sys

from domain.errors import No
from engine.task_batch import ONE, REFS
from .parser import whole, words

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


def asked(argv):
    before = argv[:argv.index("--")] if "--" in argv else argv
    return before[:1] == ["add"] and any(a == "--batch" or a.startswith("--batch=") for a in before)


def parse(argv):
    p = argparse.ArgumentParser(prog="aem add", allow_abbrev=False,
                                description="Add the tasks of a JSON file, all or none.")
    p.add_argument("--batch", required=True, metavar="FILE", help="a JSON array of tasks, - is stdin")
    p.add_argument("--from", dest="who")
    p.add_argument("--dir")
    found, extra = p.parse_known_args(argv)
    if extra:
        p.error(f"--batch takes only --from and --dir, not: {' '.join(extra)}. Put task fields into the file")
    return {"cmd": "add", **vars(found)}


def _unique(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise No(f"a field is there twice: {next(k for k in keys if keys.count(k) > 1)}")
    return dict(pairs)


def load(path):
    try:
        with open(0 if path == "-" else path, encoding="utf-8") as file:
            found = json.load(file, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as error:
        raise No(f"not JSON: {error}") from None
    if not isinstance(found, list) or not found or not all(isinstance(t, dict) for t in found):
        raise No("the batch is a JSON array of one or more task objects")
    return found


def _fields(command):
    """The options of `aem add` that describe a task."""
    return {a.option_strings[0][2:]: a for a in command._actions
            if a.option_strings and a.dest not in ("help", "who", "dir")}


def _refs(key, value):
    """Local names and numbers of tasks that exist."""
    found = [value] if key in ONE else value
    if not isinstance(found, list) or not all(type(r) is int and r > 0 or isinstance(r, str) and r for r in found):
        what = "a name or task number" if key in ONE else "an array of names and task numbers"
        raise No(f"{key} is {what}")
    return found


def _argument(key, action, value):
    """One field as a command line argument, so that `aem add` judges its value."""
    if len(action.option_strings) == 2 and action.option_strings[1] == f"--no-{key}":
        if type(value) is bool:
            return action.option_strings[0 if value else 1]
        raise No(f"{key} is true or false")
    if action.type is words:
        if isinstance(value, list) and all(isinstance(w, str) and w and "," not in w for w in value):
            return f"--{key}={','.join(value)}"
        raise No(f"{key} is an array of names")
    if action.type in (int, whole):
        if type(value) is int:
            return f"--{key}={value}"
        raise No(f"{key} is a whole number")
    if isinstance(value, str):
        return f"--{key}={value}"
    raise No(f"{key} is a string")


def spec(command, task):
    """{name, opts, refs} of one task object."""
    fields = _fields(command)
    name, title = task.get("name"), task.get("title")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise No("needs a name: a letter, then letters, digits, - or _")
    if not isinstance(title, str):
        raise No("needs a title")
    args, refs = [], {}
    for key, value in task.items():
        if key in ("name", "title"):
            continue
        if key not in fields:
            raise No(f"unknown field: {key}. Known: {', '.join(sorted(['name', 'title', *fields]))}")
        if fields[key].dest in REFS:
            refs[fields[key].dest] = _refs(key, value)
        else:
            args.append(_argument(key, fields[key], value))
    opts = vars(command.parse_args([*args, "--", title]))
    opts.pop("who"), opts.pop("dir")
    return {"name": name, "opts": opts, "refs": refs}


def _refuse(message):
    raise No(message)


def run(b, who, path):
    command = b.parser().subcommands["add"]
    command.error = _refuse         # one bad task refuses the batch, with its name
    specs = []
    for no, task in enumerate(load(path), 1):
        try:
            specs.append(spec(command, task))
        except No as error:
            label = task.get("name") if isinstance(task.get("name"), str) else f"task {no} of the file"
            raise No(f"{label}: {error}") from None
    if any(s["opts"].get("only") for s in specs):
        print("WARNING: --only can leave a task waiting. Consider --seniority instead.", file=sys.stderr)
    ids = b.add_batch(who, specs)
    return f"added {len(ids)} task{'s' if len(ids) > 1 else ''}\n" + "\n".join(f"{name} = task {no}" for name, no in ids.items())
