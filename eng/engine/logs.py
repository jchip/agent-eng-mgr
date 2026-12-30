"""Read regular log files and track the byte boundary across scans."""
from contextlib import contextmanager
import hashlib
import os
import stat

LOG_CHUNK = 1 << 20             # 1 MiB per scan read
LOG_TAIL = 65536                # max partial-line carry across chunks or rounds


@contextmanager
def open_log(path):
    """Open without waiting on a FIFO, then validate the opened file."""
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("expected a regular file")
        yield stream, info


def log_anchor(path, pos=None):
    """Return the size and a bounded digest ending at pos, or None if inaccessible."""
    try:
        with open_log(path) as (f, info):
            at = info.st_size if pos is None else min(pos, info.st_size)
            f.seek(max(0, at - 256))
            digest = hashlib.sha256(f.read(min(at, 256))).hexdigest()
            return info.st_size, {"dev": info.st_dev, "ino": info.st_ino, "hash": digest}
    except OSError:
        return None


def scan_tracked(path, pos, matches, anchor, scan=None):
    """Check the saved boundary before scanning, without holding the database lock."""
    before = log_anchor(path, pos)
    if before is None:
        return pos, None, None, anchor
    size, current = before
    start = 0 if size < pos or (anchor is not None and anchor != current) else pos
    boundary = log_anchor(path, start)
    if (boundary is None or boundary[1]["dev"] != current["dev"] or boundary[1]["ino"] != current["ino"]
            or (start == pos and boundary[1] != current)):
        return pos, None, None, anchor
    end, matched, line = (scan or scan_log)(path, start, matches)
    after = log_anchor(path, start)
    saved = log_anchor(path, end)
    if (after is None or after[0] < start or after[1] != boundary[1] or saved is None or saved[0] < end
            or saved[1]["ino"] != boundary[1]["ino"] or saved[1]["dev"] != boundary[1]["dev"]):
        return pos, None, None, anchor
    return end, matched, line, saved[1]


def scan_log(path, pos, matches):
    """Reads only new bytes from path starting at pos. Handles missing, truncated, and huge files."""
    try:
        with open_log(path) as (f, info):
            size = info.st_size
            if size < pos:
                pos = 0
            if size == pos:
                return pos, None, None
            needles = [(m, m.encode("utf-8")) for m in matches]
            f.seek(pos)
            carry = b""
            while pos < size:
                chunk = f.read(min(LOG_CHUNK, size - pos))
                if not chunk:
                    break
                pos += len(chunk)
                buf = carry + chunk
                if any(nb in buf for _, nb in needles):
                    for raw in buf.splitlines():
                        for text, nb in needles:
                            if nb in raw:
                                matched = raw.decode("utf-8", errors="replace").strip()
                                if len(matched) > 300:
                                    idx = matched.find(text)
                                    lo = max(0, idx - 100) if idx >= 0 else 0
                                    matched = matched[lo:lo + 300]
                                # Consume every complete hit, but leave a split marker for the next scan.
                                tail = buf[max(buf.rfind(b"\n") + 1, len(buf) - LOG_TAIL):]
                                used = max((i + len(n) for _, n in needles if (i := tail.rfind(n)) >= 0), default=0)
                                keep = 0
                                for _, n in needles:
                                    for k in range(min(len(n) - 1, len(tail) - used), keep, -1):
                                        if tail.endswith(n[:k]):
                                            keep = k
                                            break
                                return pos - keep, text, matched
                nl = buf.rfind(b"\n")
                carry = buf[nl + 1:] if nl >= 0 else buf[-LOG_TAIL:]
                if len(carry) > LOG_TAIL:
                    carry = carry[-LOG_TAIL:]
            pos -= len(carry)
    except OSError:
        return pos, None, None
    return pos, None, None
