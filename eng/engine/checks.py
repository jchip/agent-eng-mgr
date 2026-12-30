"""Run project checks outside the writer lock and apply their results under it."""
import json, threading, time

from domain.notice import notice
from domain.team import called
from store.db import get
from store.loop_tasks import running_tasks
from store.machines import MachineRepo
from store.queue import running, side_running
from store.state import value
from views.timed import terminal_text


def due_checks(checks, saved, now, default_every):
    """Checks in team.json that are due to run at now."""
    due = []
    for c in checks:
        if not c.get("enabled", True):
            continue
        last = (saved.get(c["name"]) or {}).get("last_run")
        every = c.get("every", default_every)
        if last is None or now - last >= every or now < last:
            due.append(c)
    return due


def check_input(db, cfg, states, now, machine_holds_state):
    """JSON payload sent on stdin to each project check."""
    use = MachineRepo(db).holders()
    held_m, _ = machine_holds_state(db, cfg, now)
    members = []
    for who, m in cfg["members"].items():
        mine = running(db, who) or side_running(db, who)
        members.append(dict(id=who, name=m["name"],
                            state=states[who]["state"] if who in states else None,
                            task=mine["id"] if mine else None))
    resources = []
    for rname in cfg.get("machines", {}):
        held_by = use.get(rname)
        if held_by is not None:
            holder = get(db, held_by)["member"] if isinstance(held_by, int) else None
        elif rname in held_m:
            held_by = "lead"
            holder = held_m[rname].get("by")
        else:
            holder = None
        resources.append(dict(name=rname, held_by_task=held_by, member=holder))
    return dict(project=cfg["meta"]["project"], now=now, members=members, resources=resources)


def run_one_check(check, stdin_text, run_cmd, default_timeout):
    """Runs one project check command with list args (never a shell) and timeout."""
    timeout = check.get("timeout", default_timeout)
    rc, out, err, fail = run_cmd(list(check["run"]), stdin_text, timeout)
    if fail:
        return dict(name=check["name"], ok=False, error=fail)
    if rc != 0:
        detail = next((ln.strip() for ln in err.splitlines() if ln.strip()), "")
        return dict(name=check["name"], ok=False, error=f"exited {rc}" + (f": {detail}" if detail else ""))
    return dict(name=check["name"], ok=True, stdout=out)


def run_checks(due, payload, run_one_check):
    """Runs all due checks outside the DB lock, preserving config order."""
    stdin_text = json.dumps(payload, ensure_ascii=False)
    if len(due) == 1:
        return [run_one_check(due[0], stdin_text)]
    results = [None] * len(due)

    def worker(i, check):
        results[i] = run_one_check(check, stdin_text)

    threads = [threading.Thread(target=worker, args=(i, c)) for i, c in enumerate(due)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def parse_check_output(raw, known_resources):
    """Parses and validates a check's stdout JSON. Returns (busy_dict, tell_list, error_or_None)."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, None, f"broken JSON: {e}"
    if not isinstance(data, dict):
        return None, None, "broken JSON: top level must be an object"
    busy = {}
    if "busy" in data:
        if not isinstance(data["busy"], dict):
            return None, None, "broken JSON: busy must be an object"
        for res, why in data["busy"].items():
            if not isinstance(res, str) or res not in known_resources:
                return None, None, f"unknown resource: {res}"
            if not isinstance(why, str) or not why.strip():
                return None, None, f"broken JSON: busy.{res} must be non-empty text"
            busy[res] = " ".join(why.split())
    tell = []
    if "tell" in data:
        if not isinstance(data["tell"], list):
            return None, None, "broken JSON: tell must be a list"
        for i, item in enumerate(data["tell"]):
            if not isinstance(item, dict):
                return None, None, f"broken JSON: tell[{i}] must be an object"
            key, text, is_now = item.get("key"), item.get("text"), item.get("now", False)
            if not isinstance(key, str) or not key.strip():
                return None, None, f"broken JSON: tell[{i}].key must be non-empty text"
            if not isinstance(text, str) or not text.strip():
                return None, None, f"broken JSON: tell[{i}].text must be non-empty text"
            if not isinstance(is_now, bool):
                return None, None, f"broken JSON: tell[{i}].now must be true or false"
            tell.append(dict(key=key.strip(), text=" ".join(text.split()), now=is_now))
    return busy, tell, None


def busy_resources(db, cfg, now, ttl):
    """{resource: {"why": text, "checks": [names]}} from fresh (<= ttl) check answers."""
    checks = cfg.get("checks", [])
    if not checks:
        return {}
    now = time.time() if now is None else now
    known = set(cfg.get("machines", {}))
    saved = value(db, "checks") or {}
    out = {}
    for c in checks:
        if not c.get("enabled", True):
            continue
        name = c["name"]
        st = saved.get(name)
        if not st or st.get("ok_at") is None or now - st["ok_at"] > ttl:
            continue
        for res, why in (st.get("busy") or {}).items():
            if res not in known:
                continue
            entry = out.setdefault(res, dict(reasons=[], checks=[]))
            if why not in entry["reasons"]:
                entry["reasons"].append(why)
            entry["checks"].append(name)
    return {res: dict(why="; ".join(e["reasons"]), checks=e["checks"]) for res, e in out.items()}


def _tell(db, name, st, tell, held_m, notices, now, repeat):
    tell_lines = st.setdefault("tell_lines", {})
    pending_texts = {b["text"] for b in (value(db, "batch") or [])}
    cur_keys, cur_texts = set(), set()
    for item in tell:
        k, text = item["key"], item["text"]
        if k in cur_keys or k in held_m:
            continue
        cur_keys.add(k)
        cur_texts.add(text)
        full_text = f"check {name}: {text}"
        prev = tell_lines.get(text)
        if (prev is None or now - prev >= repeat) and full_text not in pending_texts:
            st["seq"] = st.get("seq", 0) + 1
            ep = st["seq"]
            mark = "NOW" if item["now"] else "LATER"
            notices.append(notice(mark, f"check-tell {name} {ep} {k}", None, None,
                                  full_text, "lead"))
            tell_lines[text] = now
            pending_texts.add(full_text)
    st["tell_lines"] = {t: at for t, at in tell_lines.items() if t in cur_texts or now - at < repeat}
    st["tell_active"] = {k: v for k, v in st.get("tell_active", {}).items() if k in cur_keys}


def _result(db, res, st, known, held_m, notices, now, repeat, parse):
    name = res["name"]
    st["last_run"] = now
    if not res["ok"]:
        busy, tell, err = None, None, res["error"]
    else:
        busy, tell, err = parse(res["stdout"], known)
    if err:
        # Validation errors can quote stdout. Keep only their category.
        summary = err.partition(":")[0] if res["ok"] else " ".join(terminal_text(err).split())[:120]
    else:
        summary = f"{len(busy)} busy, {len(tell)} notice{'s' if len(tell) != 1 else ''}"
    st["history"] = st.get("history", [])[-4:] + [dict(at=now, ok=not err, summary=summary)]
    if err:
        if st.get("err_seq") is None:
            st["seq"] = st.get("seq", 0) + 1
            st["err_seq"] = st["seq"]
        notices.append(notice("NOW", f"check-err {name} {st['err_seq']}", None, None,
                              f"check {name}: {err}", "lead"))
    else:
        st["ok_at"] = now
        st["busy"] = busy
        st["err_seq"] = None
        _tell(db, name, st, tell, held_m, notices, now, repeat)


def _unheld(db, cfg, machines):
    unheld_tasks = [t for t in running_tasks(db)
                    if not machines.held(t["id"])]
    who_s = ", ".join(f"task {t['id']} ({called(cfg, t['member'])})" for t in unheld_tasks[:3])
    if len(unheld_tasks) > 3:
        who_s += f" and {len(unheld_tasks) - 3} more"
    return who_s if unheld_tasks else None


def _busy(name, st, known, held_m, use, who_s, notices, drop_busy_batch, now, ttl, busy_free):
    if st.get("ok_at") is None or now - st["ok_at"] > ttl:
        st["busy"] = {}
    busy_seen = st.setdefault("busy_seen", {})
    cur_busy = {rname: why for rname, why in (st.get("busy") or {}).items()
                if rname in known and rname not in use and rname not in held_m}
    for rname in list(busy_seen):
        if rname not in cur_busy:
            if rname in held_m:
                busy_seen.pop(rname)
                drop_busy_batch.add((name, rname))
                continue
            if rname in use:
                drop_busy_batch.add((name, rname))
            entry = busy_seen[rname]
            if entry.get("free_since") is None:
                entry["free_since"] = now
            elif now - entry["free_since"] >= busy_free:
                busy_seen.pop(rname)
                drop_busy_batch.add((name, rname))
    for rname, why in cur_busy.items():
        entry = busy_seen.get(rname)
        if entry and entry.get("free_since") is not None:
            if now - entry["free_since"] >= busy_free:
                busy_seen.pop(rname)
                entry = None
            else:
                entry["free_since"] = None
        if who_s is None:
            continue
        full_text = f"check {name}: {rname} is busy ({why}), not held; running without resources: {who_s}"
        if entry is None:
            st["seq"] = st.get("seq", 0) + 1
            ep = st["seq"]
            notices.append(notice("LATER", f"check-busy {name} {ep} {rname}", None, None,
                                  full_text, "lead"))
            busy_seen[rname] = {"told_at": now, "free_since": None}
            drop_busy_batch.add((name, rname))
    st.pop("busy_lines", None)
    st.pop("busy_active", None)


def apply_checks(db, cfg, results, now, machine_holds_state, drop_batch, parse, ttl, repeat, busy_free):
    """Stores check results, drops expired busy answers, and returns lead notices only (never ACT)."""
    checks = cfg.get("checks", [])
    orig = value(db, "checks") or {}
    configured = {c["name"] for c in checks}
    active_names = [c["name"] for c in checks if c.get("enabled", True)]
    saved = {k: json.loads(json.dumps(v)) for k, v in orig.items() if k in configured}
    if not active_names:
        if saved != orig:
            value(db, "checks", saved)
        return []
    known = set(cfg.get("machines", {}))
    held_m, _ = machine_holds_state(db, cfg, now)
    notices = []
    for res in results:
        name = res["name"]
        if name not in active_names:
            continue
        st = saved.setdefault(name, dict(seq=0, ok_at=None, busy={}, tell_active={}, busy_seen={}, err_seq=None))
        _result(db, res, st, known, held_m, notices, now, repeat, parse)
    machines = MachineRepo(db)
    use = machines.holders()
    who_s = _unheld(db, cfg, machines)
    drop_busy_batch = set()
    for name in active_names:
        st = saved.get(name)
        if st:
            _busy(name, st, known, held_m, use, who_s, notices, drop_busy_batch, now, ttl, busy_free)
    drop_batch(db, drop_busy_batch)
    if saved != orig:
        value(db, "checks", saved)
    return notices
