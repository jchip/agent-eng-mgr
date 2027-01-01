"""Bounded subprocess execution for project checks and delivery."""
import os, signal, subprocess, time
from functools import partial

from agents import member_probe
from .progress import worker_cancel


def _communicate(child, text, timeout, cancel):
    if cancel is None:
        return child.communicate(text, timeout=timeout)
    deadline = time.monotonic() + timeout
    while not cancel.is_set():
        remaining = deadline - time.monotonic()
        try:
            return child.communicate(text, timeout=max(0, min(remaining, .2)))
        except subprocess.TimeoutExpired:
            if remaining <= .2:
                raise
            text = None     # communicate resumes with its buffered input
    raise subprocess.TimeoutExpired(child.args, timeout)


def _run_cmd(cmd, stdin_text, timeout):
    """Runs cmd (list of args, never via a shell) with stdin_text on stdin, bounded by timeout.
    Kills the process group on timeout. Returns (returncode, stdout, stderr, error)."""
    cancel = worker_cancel()
    if cancel is not None and cancel.is_set():
        return None, "", "", "cancelled"
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as e:
        return None, "", "", f"failed: {e}"
    try:
        out, err = _communicate(p, stdin_text, timeout, cancel)
    except subprocess.TimeoutExpired:
        for sig, wait in ((signal.SIGTERM, 0.2), (signal.SIGKILL, None)):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                p.wait()
                break
            try:
                p.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        return None, "", "", "cancelled" if cancel is not None and cancel.is_set() else f"timed out after {timeout}s"
    except OSError as e:
        return None, "", "", f"failed: {e}"
    return p.returncode, out, err, None


def cancellable_output(cmd, timeout):
    """What a member's state command prints. During an observation a stop of the engine ends it too."""
    if worker_cancel() is None:
        return member_probe.output(cmd, timeout)
    rc, out, _, failure = _run_cmd(cmd, None, timeout)
    if rc or failure:
        raise subprocess.SubprocessError(failure or f"exit {rc}")
    return out


asked = partial(member_probe.asked, run=cancellable_output)
