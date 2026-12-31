"""Identify the agy process that runs this status line command."""
import ctypes
import os
import sys

from agents.claude_probe import ProcessInfo, process_started

SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "busybox"}


def process(pid):
    """The kernel's name and parent for a process of this user."""
    if sys.platform == "darwin":
        info = ProcessInfo()
        proc = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
        size = proc(ctypes.c_int(pid), ctypes.c_int(3), ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
        if size != ctypes.sizeof(info) or info.pid != pid:
            raise OSError("process unavailable")
        name, parent, user = os.fsdecode(info.comm), info.ppid, info.uid
    elif sys.platform.startswith("linux"):
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            user = os.fstat(f.fileno()).st_uid
            head, _, tail = f.read().rpartition(")")
        name, parent = head.partition("(")[2], int(tail.split()[1])
    else:
        raise OSError("process ancestry unavailable on this platform")
    if user != os.geteuid():
        raise OSError("process of another user")
    return name, parent


def agy_parent():
    """The agy process that ran this command directly or through one shell."""
    pid = os.getppid()
    name, parent = process(pid)
    if name in SHELLS:
        pid = parent
        name, _ = process(pid)
    return pid if name == "agy" else None


def owner():
    """The agy process ID and its birth token, or None when it cannot be verified."""
    pid = agy_parent()
    birth = process_started(pid) if pid else None
    # The same live ancestry after reading the birth rules out a reused process ID.
    return (pid, birth) if birth and agy_parent() == pid else None
