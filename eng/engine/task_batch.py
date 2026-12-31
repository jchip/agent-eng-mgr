"""Create several tasks in one transaction, with references between them by local name."""
from contextlib import contextmanager

from domain.errors import No
from store.db import get
from .review_chain import follow

ONE = ("continues", "then")                 # fields that take one task
REFS = ("after", "look_at", *ONE)           # fields that may name another task of the batch


@contextmanager
def named(spec):
    """Say which task of the batch is refused."""
    try:
        yield
    except No as error:
        raise No(f"{spec['name']}: {error}") from None


def order(specs):
    """The specs with each one behind those that it waits for. Else they keep their order."""
    names = [s["name"] for s in specs]
    for name in names:
        if names.count(name) > 1:
            raise No(f"two tasks are called {name}")
    needs = {name: set() for name in names}
    for spec in specs:
        name = spec["name"]
        for key, ref in [(key, r) for key in REFS for r in spec["refs"].get(key, []) if isinstance(r, str)]:
            if ref == name:
                raise No(f"{name} refers to itself")
            if ref not in names:
                raise No(f"{name} refers to {ref}, which is not in the batch")
            first, second = (name, ref) if key == "then" else (ref, name)       # a follow-up waits for its work
            needs[second].add(first)
    done, waiting = [], list(specs)
    while waiting:
        ready = next((s for s in waiting if needs[s["name"]] <= {d["name"] for d in done}), None)
        if not ready:
            raise No("these tasks wait for each other in a circle: " + ", ".join(s["name"] for s in waiting))
        waiting.remove(ready)
        done.append(ready)
    return done


def create(editor, who, specs):
    """Each spec has a name, the options of `add` and its references. Returns {name: task number} in the given order."""
    ordered, ready = order(specs), []
    for spec in ordered:            # before the transaction: a member's name is looked up in one of its own
        with named(spec):           # a follow-up that is linked later still asks for the review
            opts = {**spec["opts"], **({"then": None} if "then" in spec["refs"] else {})}
            ready.append((spec, *editor.prepare(who, None, opts)))
    ids = {}
    with editor.data() as db:
        for spec, _, edit in ready:             # before the first task is made: a number is never a guess at a new one
            with named(spec):
                for no in [edit.before, *(r for refs in spec["refs"].values() for r in refs)]:
                    if type(no) is int:
                        get(db, no)
        for spec, cfg, edit in ready:
            refs = {key: [ids.get(r, r) for r in given] for key, given in spec["refs"].items() if key != "then"}
            if "continues" in refs:
                edit.opts["continues"] = refs.pop("continues")[0]
            edit.links.update(refs)
            with named(spec):
                ids[spec["name"]] = editor.write(db, cfg, who, None, edit)[0]
        for spec in ordered:
            for target in spec["refs"].get("then", []):
                with named(spec):
                    follow(db, ids[spec["name"]], ids.get(target, target))
    return {spec["name"]: ids[spec["name"]] for spec in specs}
