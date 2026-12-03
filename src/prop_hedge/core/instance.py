"""One process per agent name, and a way to find the one that is running.

**CLOSING THE WINDOW LEFT AN AGENT BEHIND, AND NOTHING COULD SEE IT.** The
window stopped the account on screen; the others went on reporting, with no
window to stop them from, and the next Start ran a second copy beside the
first -- two processes under one name, both publishing the same account.

A lock the OS drops when the process dies, so a crash cannot leave a stale
one. The pid beside it is only believed while the lock is held.
"""

from __future__ import annotations

import os
from pathlib import Path

_held: list = []            # keep the handle alive for the process's life


def _path(db: str | Path) -> Path:
    return Path(db).with_suffix(".lock")


def _try_lock(fh) -> bool:
    """True = ours now. False = somebody else's. Raises = cannot tell."""
    if os.name == "nt":
        import msvcrt
        # A byte far past the pid, so the pid can be read while it is held --
        # unbuffered, or reading the pid reads ahead into the locked byte.
        fh.seek(1024)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except (PermissionError, OSError) as exc:
            if getattr(exc, "errno", None) in (13, 11, 36):
                return False
            raise
    import fcntl
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def claim(db: str | Path) -> int | None:
    """Take this name. Returns the pid already holding it, or None.

    Anything that cannot be determined is None: a lock that will not work on
    some filesystem must not be what stops a hedge agent from starting.
    """
    p = _path(db)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = open(p, "r+b" if p.exists() else "w+b", buffering=0)
        if not _try_lock(fh):
            fh.seek(0)
            raw = fh.read(32).split(b"\n")[0].strip()
            fh.close()
            return int(raw) if raw.isdigit() else -1
        fh.seek(0)
        fh.write(f"{os.getpid()}\n".encode().ljust(32))
        fh.flush()
        _held.append(fh)
    except Exception:
        return None
    return None


def running(db: str | Path) -> int | None:
    """The pid of the agent holding this name, or None."""
    p = _path(db)
    if not p.exists():
        return None
    try:
        with open(p, "r+b", buffering=0) as fh:
            if _try_lock(fh):
                return None             # nobody had it; closing releases it
            fh.seek(0)
            raw = fh.read(32).split(b"\n")[0].strip()
            return int(raw) if raw.isdigit() else None
    except Exception:
        return None
