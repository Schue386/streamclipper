"""Conservative local /tmp accounting for the low-memory cloud capture pilot.

Filesystem free space is not the provider's instance-local write allowance.
Only visible files are counted; this is a guardrail, not an exact quota meter.
"""
import os
import re
import stat
from pathlib import Path

# Decimal bytes, with headroom below the observed 2 GB ephemeral limit.
WARN_BYTES = 800_000_000
BLOCK_BYTES = 1_200_000_000
STOP_BYTES = 1_600_000_000
MAX_ENTRIES = 30_000
SPOOL_BLOCK = 6


def used_bytes(root="/tmp"):
    """Bounded, non-following walk; count hard links once, including sparse allocation.
    Missing files during normal pruning are fine; unreadable trees fail closed.
    """
    total = count = 0
    inodes = set()
    stack = [Path(root)]
    try:
        while stack:
            directory = stack.pop()
            try:
                listing = os.scandir(directory)
            except FileNotFoundError:
                if directory == Path(root):
                    return None
                continue  # An archive or ring prune removed this subtree.
            with listing as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES:
                        return None
                    try:
                        s = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(s.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(s.st_mode):
                        key = (s.st_dev, s.st_ino)
                        if key not in inodes:
                            inodes.add(key)
                            total += max(s.st_size, getattr(s, "st_blocks", 0) * 512)
        return total
    except OSError:
        return None


def state(root="/tmp", spool=None):
    used = used_bytes(root)
    pending = 0
    if spool is not None:
        try:
            with os.scandir(spool) as entries:
                for entry in entries:
                    if re.fullmatch(r"[0-9a-f]{64}", entry.name):
                        pending += 1
                    elif entry.name.startswith(".incoming-"):
                        pending += 1
        except FileNotFoundError:
            pass
        except OSError:
            pending = None
    if used is None or pending is None:
        level = "unknown"
    elif used >= STOP_BYTES:
        level = "critical"
    elif used >= BLOCK_BYTES or pending >= SPOOL_BLOCK:
        level = "blocked"
    elif used >= WARN_BYTES:
        level = "warning"
    else:
        level = "normal"
    return {"used_bytes": used, "local_pending": pending, "level": level,
            "block_bytes": BLOCK_BYTES, "stop_bytes": STOP_BYTES}


def may_start(snapshot, previously_blocked=False):
    if snapshot["level"] not in ("normal", "warning"):
        return False
    if previously_blocked:
        return snapshot["used_bytes"] < WARN_BYTES and snapshot["local_pending"] < SPOOL_BLOCK - 2
    return True


def cloud_capture():
    return bool(os.getenv("RENDER_EXTERNAL_HOSTNAME")
                and os.getenv("STREAMCLIPPER_PRODUCTION") == "1"
                and os.name == "posix")
