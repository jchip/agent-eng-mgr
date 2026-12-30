"""Bounded subprocess execution for project checks and delivery."""
import os, signal, subprocess


def _run_cmd(cmd, stdin_text, timeout):
    """Runs cmd (list of args, never via a shell) with stdin_text on stdin, bounded by timeout.
    Kills the process group on timeout. Returns (returncode, stdout, stderr, error)."""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as e:
        return None, "", "", f"failed: {e}"
    try:
        out, err = p.communicate(stdin_text, timeout=timeout)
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
        return None, "", "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", "", f"failed: {e}"
    return p.returncode, out, err, None
