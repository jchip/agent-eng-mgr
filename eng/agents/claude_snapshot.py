"""Read verified Claude statusline snapshots saved in the team folder."""

import math
import re
import time

from agents import integration_check, statusline
from agents.claude_probe import process_started_at as _started_at
from agents.claude_transcript import _EFFORT_LEVELS


_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}")


def _percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def _nonneg_int(value):
    return type(value) is int and value >= 0


def _model_id(raw):
    value = raw.get("id") if isinstance(raw, dict) else raw
    if isinstance(value, str) and value != "<synthetic>" and _MODEL_RE.fullmatch(value):
        return value
    return None


def _effort_level(raw):
    value = raw.get("level") if isinstance(raw, dict) else raw
    return value if isinstance(value, str) and value in _EFFORT_LEVELS else None


def metrics(payload):
    """Normalize validated context, model and effort fields from a Claude statusline payload."""
    if not isinstance(payload, dict):
        return {}
    found = {}
    context = payload.get("context_window")
    if isinstance(context, dict):
        size = context.get("context_window_size")
        if type(size) is int and size > 0:
            found["context_window_size"] = size
        for src, dst in (("total_input_tokens", "context_input_tokens"),
                         ("total_output_tokens", "context_output_tokens")):
            if _nonneg_int(context.get(src)):
                found[dst] = context[src]
        left, used = context.get("remaining_percentage"), context.get("used_percentage")
        if not _percent(left):
            left = 100 - used if _percent(used) else None
        if left is not None:
            found["context_left"] = math.floor(left + 0.5)
    if (model := _model_id(payload.get("model"))) is not None:
        found["model"] = model
    if (effort := _effort_level(payload.get("effort"))) is not None:
        found["effort"] = effort
    return found


def read_statusline(s, folder, *, started=None, now=None):
    """Read a fresh, trusted, workspace-matching Claude statusline snapshot for session s."""
    team_dir = folder() if callable(folder) else folder
    session_id = s.get("sessionId") if isinstance(s, dict) else None
    pid = s.get("pid") if isinstance(s, dict) else None
    if (not team_dir or not isinstance(session_id, str) or not statusline.SAFE_ID.fullmatch(session_id)
            or not started or type(pid) is not int or pid <= 0):
        return {}, None
    now = time.time() if now is None else now
    try:
        birth = started(pid)
        if not birth:
            return {}, None
        starts = [v / 1000 for v in (s.get("sessionSince"), s.get("startedAt")) if type(v) in (int, float) and v > 0]
        min_at = max([*starts, _started_at(birth)])
        with integration_check.open_status(team_dir) as (team, status):
            payload, mtime = integration_check._read(status, f"claude-{session_id}.json", min_at, now)
            if (payload.get("session_id") != session_id
                    or not integration_check._matches_workspace(payload, integration_check._identity(team))):
                return {}, None
            return metrics(payload), mtime
    except integration_check._BAD:
        return {}, None


def apply(out, s, folder, *, started=None):
    """Merge verified statusline context fields and newer model/effort into out."""
    snapshot, snap_mtime = read_statusline(s, folder, started=started)
    for key in ("context_window_size", "context_input_tokens", "context_output_tokens", "context_left"):
        if key in snapshot:
            out[key] = snapshot[key]
    prefer_snapshot = snap_mtime is not None and snap_mtime >= out.get("wrote", 0)
    for key in ("model", "effort"):
        if key in snapshot and (prefer_snapshot or key not in out):
            out[key] = snapshot[key]
