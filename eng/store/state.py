"""Relational runtime state. Identifiers come exclusively from this inventory."""
from dataclasses import dataclass
import json
from domain.errors import No


@dataclass(frozen=True)
class Records:
    table: str
    index: object  # A map's key column, list for ordered entries, None for a singleton.
    fields: dict
    shape: type = dict

    @property
    def columns(self):
        return ([self.index] if isinstance(self.index, str) else []) + list(self.fields) + ["extra"]


SCALARS = dict(folder=str, mode=str, awake=float, beat=float, shuffled=float, waiter=str,
               checkin_seq=int, checkin_skip=str, wait_sample_at=float, lead_woke=float)
HOLD = dict(by=str, since=float, until=float, why=str)
ADDED_RECORDS = {
    "hold_stops": Records("task_hold_stop", "task_id", dict(member=str, key=str)),
    "timed_wakes": Records("member_timed_wake", "member", dict(wake=str), str),
    "answer_receipts": Records("member_answer_receipt", "member", dict(task=int, start=int, report=int, read=bool)),
    "machine_plugins": Records("machine_plugin_runtime", "name", dict(
        last_run=float, ok=bool, ok_at=float, err_seq=int, history=list, machines=list, observed_at=float, config=dict)),
    "clear_contexts": Records("member_clear_context", "member", dict(typed=float, used=int, confirmed=float)),
    "claude_models": Records("member_claude_model", "member", dict(config=list, identity=list, model=str)),
    "claude_model_epochs": Records("member_claude_model_epoch", "member", dict(generation=int), int),
    "task_activity": Records("task_activity", "task_id", dict(start=int, member=str, focus=bool, since=float, warned=bool)),
    "ready_assignments": Records("member_ready_assignment", "member", dict(task=int, at=float, wait=int)),
}
REFRESH_CLAIM = "refresh_active"
SERVER_PIN = "tmux"         # the saved key of the terminal server, older than the other terminals
RECORDS = {
    SERVER_PIN: Records("server_pin", None, dict(pid=str, start=str), list),
    "waiter_live": Records("lead_waiter", None, dict(id=str, pid=int, at=float, every=float)),
    "lead_wake": Records("lead_wake", None, dict(tries=int, last_at=float, gone=bool, pane=str,
                                                blocked_since=float, blocked_why=str)),
    "lead_context": Records("lead_context", None, dict(server=list, panes=dict)),
    "warned_free_ok": Records("warned_free_ok", list, dict(member=str), str),
    "states": Records("member_runtime", "member", dict(
        state=str, since=float, used=int, quota=float, cache_ends=float, asked=float, wrote=float,
        session=str, last_session=str, session_changed_at=float, name=str, agent=str, model=str,
        model_source=str, effort=str, context_left=int, short_turns=int, all_short=bool, why=str,
        timer_end=float, timer_session=str, timer_duration=float, last_timer_end=float, context_unknown=bool)),
    "busy_after_idle": Records("member_busy_after_idle", "member", dict(at=float), float),
    "end_wait_busy": Records("member_end_wait_busy", "member", dict(at=float), float),
    "had_env": Records("member_env", list, dict(member=str), str),
    "pins": Records("member_pin", "member", dict(pid=int, proc_start=str), list),
    "heard": Records("member_heard", "member", dict(name=str, lead=str), list),
    "rest_from": Records("member_rest", "member", dict(at=float), float),
    "out_clear": Records("member_out_clear", "member", dict(at=float, done=bool)),
    "out_keep": Records("member_out_keep", list, dict(member=str), str),
    "wait_hist": Records("member_wait_history", "member", dict(samples=list), list),
    "free_told": Records("member_free_told", "member", dict(at=float), float),
    "idle_ok": Records("member_idle_ok", "member", dict(since=float, until=float, why=str)),
    "idle_ok_expired": Records("expired_idle", list, dict(member=str), str),
    "saved": Records("member_handoff", "member", dict(at=float, file=str, session=str, deferred_task=int)),
    "deferred": Records("task_deferral", "task_id", dict(file=str, prefer=str, at=float)),
    "task_quiet": Records("task_quiet", "task_id", dict(window=str), str),
    "escalate_tasks": Records("task_escalation", list, dict(task_id=int), int),
    "escalated_reports": Records("report_escalation", list, dict(report_id=int), int),
    "reservations": Records("task_reservation", "task_id", dict(member=str, not_before=float, at=float,
                                                               warned_late=bool)),
    "machine_holds": Records("machine_hold", "machine", HOLD),
    "machine_holds_expired": Records("expired_machine_hold", "machine", HOLD),
    "p1_busy_since": Records("p1_machine_wait", "task_machine", dict(first_seen=float), float),
    "bottle": Records("task_bottleneck", "task_id", dict(first_seen=float), float),
    "batch": Records("checkin_batch", list, dict(key=str, at=float, mark=str, member=str, task=int,
                                                text=str, helper=str)),
    "seen": Records("notice_seen", list, dict(key=str), str),
    "checkin_last": Records("checkin_state", None, dict(at=float, free=dict, ready=list, done=list)),
    "checkin_waited": Records("checkin_waited", "wait_key", dict(at=float), float),
    "jam_log_queue": Records("jam_queue", "target", dict(dedup_key=str), str),
    "jam_log_waits": Records("jam_wait", "member", dict(dedup_key=str), str),
    "checks": Records("project_check", "name", dict(seq=int, last_run=float, ok_at=float, err_seq=int,
                      busy=dict, busy_seen=dict, tell_lines=dict, tell_active=dict, history=list)),
    "untils": Records("log_wait", "task_key", dict(id=int, task=int, member=str, file=str, matches=list,
                      pos=int, anchor=dict, by=float, at=float, ended=str, ended_at=float, matched=str, line=str)),
    **ADDED_RECORDS,
}
SQL = {str: "TEXT", float: "REAL", bool: "INTEGER", int: "INTEGER", list: "TEXT", dict: "TEXT"}


def create_records(db, spec):
    fields = ["position INTEGER PRIMARY KEY"]
    if isinstance(spec.index, str):
        fields.append(f'"{spec.index}" TEXT NOT NULL UNIQUE')
    fields.extend(f'"{k}" {SQL[v]}' for k, v in spec.fields.items())
    db.execute(f"CREATE TABLE {spec.table} ({', '.join(fields)}, extra TEXT)")


def create(db):
    columns = [f'"{key}" {SQL[kind]}' for key, kind in SCALARS.items()]
    columns.extend(f'has_{key} INTEGER NOT NULL DEFAULT 0' for key in RECORDS)
    db.execute(f"CREATE TABLE engine_state (id INTEGER PRIMARY KEY CHECK(id=1), {', '.join(columns)})")
    db.execute("INSERT INTO engine_state(id) VALUES(1)")
    for spec in RECORDS.values():
        create_records(db, spec)
    db.execute("CREATE TABLE state_extension (name TEXT PRIMARY KEY, raw TEXT NOT NULL)")


def has_column(db, table, column):
    return db.execute("SELECT 1 FROM pragma_table_info(?, 'main') WHERE name = ?", (table, column)).fetchone() is not None


def has_collection(db, name):
    return name not in ADDED_RECORDS or has_column(db, "engine_state", f"has_{name}")


def ensure_collection(db, name):
    if not has_collection(db, name):
        create_records(db, RECORDS[name])
        db.execute(f"ALTER TABLE engine_state ADD COLUMN has_{name} INTEGER NOT NULL DEFAULT 0")


def missing_context_column(db, name):
    return name == "states" and "context_unknown" in RECORDS[name].fields and not has_column(db, "member_runtime", "context_unknown")


def fits(v, kind):
    if type(v) is int:
        return (kind is int and -2**63 <= v < 2**63) or (kind is float and abs(v) <= 2**53)
    return type(v) is kind and (kind is not float or v == v)


def pack(spec, key, item):
    """Keep nulls, missing fields, unexpected types and future fields distinct."""
    if spec.shape is dict:
        if not isinstance(item, dict):
            raise ValueError
        fields = item.copy()
    elif len(spec.fields) == 1:
        fields = {next(iter(spec.fields)): item}
    else:
        if not isinstance(item, list) or len(item) != len(spec.fields):
            raise ValueError
        fields = dict(zip(spec.fields, item))
    row = [key] if isinstance(spec.index, str) else []
    for field, kind in spec.fields.items():
        if fits(fields.get(field), kind):
            v = fields.pop(field)
            row.append(json.dumps(v) if kind in (list, dict) else v)
        else:
            row.append(None)
    return row + [json.dumps(fields) if fields else None]


def unpack(spec, row):
    fields = json.loads(row[-1]) if row[-1] else {}
    for (field, kind), v in zip(spec.fields.items(), row[-len(spec.fields)-1:-1]):
        if v is not None:
            fields[field] = json.loads(v) if kind in (list, dict) else kind(v)
    if spec.shape is dict:
        return fields
    values = [fields[k] for k in spec.fields]
    return values[0] if len(values) == 1 else values


def rows(spec, data):
    if spec.index is None:
        return [pack(spec, None, data)]
    if spec.index is list and isinstance(data, list):
        return [pack(spec, None, v) for v in data]
    if isinstance(spec.index, str) and isinstance(data, dict):
        return [pack(spec, k, v) for k, v in data.items()]
    raise ValueError


def discard(db, name):
    db.execute("DELETE FROM state_extension WHERE name=?", (name,))
    if name in SCALARS:
        db.execute(f'UPDATE engine_state SET "{name}"=NULL')
    elif name in RECORDS and has_collection(db, name):
        db.execute(f"DELETE FROM {RECORDS[name].table}")
        db.execute(f"UPDATE engine_state SET has_{name}=0")


def write_raw(db, name, raw):
    """Only unknown keys and unrecognized legacy shapes use the extension table."""
    discard(db, name)
    try:
        data = json.loads(raw)
        if name in SCALARS and fits(data, SCALARS[name]):
            db.execute(f'UPDATE engine_state SET "{name}"=?', (data,))
            return
        if name in RECORDS:
            spec = RECORDS[name]
            entries = rows(spec, data)
            ensure_collection(db, name)
            if missing_context_column(db, name):
                db.execute("ALTER TABLE member_runtime ADD COLUMN context_unknown INTEGER")
            columns = ",".join(f'"{col}"' for col in spec.columns)
            placeholders = ",".join("?" for _ in spec.columns)
            db.executemany(f"INSERT INTO {spec.table} ({columns}) VALUES ({placeholders})", entries)
            db.execute(f"UPDATE engine_state SET has_{name}=1")
            return
    except ValueError:
        # A value that cannot be encoded as SQLite text can fail partway through a map.
        discard(db, name)
    db.execute("INSERT INTO state_extension VALUES(?,?)", (name, raw))


def read(db, name, default=None):
    if name in SCALARS:
        result = db.execute(f'SELECT "{name}" FROM engine_state').fetchone()[0]
        if result is not None:
            return result
    if name in RECORDS and has_collection(db, name) and db.execute(f"SELECT has_{name} FROM engine_state").fetchone()[0]:
        spec = RECORDS[name]
        missing_context = missing_context_column(db, name)
        columns = ",".join("NULL" if col == "context_unknown" and missing_context else f'"{col}"' for col in spec.columns)
        records = db.execute(f"SELECT position,{columns} FROM {spec.table} ORDER BY position")
        if spec.index is None:
            return unpack(spec, records.fetchone())
        if spec.index is list:
            return [unpack(spec, row) for row in records]
        return {row[1]: unpack(spec, row) for row in records}
    row = db.execute("SELECT raw FROM state_extension WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def value(db, name, new=None):
    """Compatibility for callers that read or replace one logical collection."""
    if new is not None:
        write_raw(db, name, json.dumps(new))
    return read(db, name)


def export(db):
    """Reconstruct only present keys, retaining opaque legacy bytes verbatim."""
    # This runs in the upgrade transaction or an offline rollback copy. Rollback drops every collection table.
    for name in ADDED_RECORDS:
        ensure_collection(db, name)
    raw = dict(db.execute("SELECT name, raw FROM state_extension"))
    if len(raw) != db.execute("SELECT count(*) FROM state_extension").fetchone()[0]:
        raise No("duplicate extension keys")
    for name, spec in RECORDS.items():
        present = db.execute(f"SELECT has_{name} FROM engine_state").fetchone()[0]
        count = db.execute(f"SELECT count(*) FROM {spec.table}").fetchone()[0]
        if (not present and count) or (present and name in raw) or (spec.index is None and count != present):
            raise No(f"inconsistent state for {name}")
    missing = object()
    for name in (*SCALARS, *RECORDS):
        if name not in raw:
            result = read(db, name, missing)
            if result is not missing:
                raw[name] = json.dumps(result)
    return raw
