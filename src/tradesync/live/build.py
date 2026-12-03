"""Which build this process is actually running.

**THREE PARTS OF THIS SYSTEM CAN BE STALE INDEPENDENTLY, AND ALL THREE
LOOK HEALTHY WHEN THEY ARE.** The API serves old handlers, the browser
holds an old `dashboard.js`, the agent runs an old wheel -- and the page
renders perfectly in every case, because nothing on it says what it is
made of.

That is not hypothetical. In one evening: a server that did not serve
`latest` and so could not heal a poisoned cursor; a browser painting a
fix that was already in the file the server was serving; and a lineage
card showing one account's equity under another account's id, which
reproduced from the running API and NOT from the same function called
in-process against the same database. Hours went into reading code that
was already correct on disk.

So each part states its build, and the page compares them. A stamp is
cheaper than the next evening.

The stamp is the git commit when there is one, because that is the thing
a person can actually look up. Outside a checkout -- a deployed tree has
no `.git` -- it falls back to the newest modification time in the
package, which is not a version but does change whenever the code does,
which is the only property needed to answer "are these two the same".
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent      # .../tradesync
_cached: str | None = None


def _newest() -> float:
    newest = 0.0
    for p in _PKG.rglob("*.py"):
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            continue
    return newest


#: What was on disk when this process loaded it.
_loaded = _newest()
_asked: tuple[float, bool] = (0.0, False)


def stale() -> bool:
    """**THE PAGE IS READ OFF DISK ON EVERY LOAD AND THE HANDLERS ARE NOT**,
    so after a pull a new page talks to old code and its newest buttons
    answer 404. Asked at most every 20 seconds."""
    global _asked
    if time.monotonic() - _asked[0] > 20 or not _asked[0]:
        _asked = (time.monotonic(), _newest() > _loaded)
    return _asked[1]


def _from_git() -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(_PKG), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    sha = (out.stdout or "").strip()
    if out.returncode != 0 or not sha:
        return None
    try:
        dirty = subprocess.run(
            ["git", "-C", str(_PKG), "status", "--porcelain", "-uno"],
            capture_output=True, text=True, timeout=3)
        if (dirty.stdout or "").strip():
            sha += "+"          # the tree has edits this sha does not carry
    except Exception:
        pass
    return sha


def _from_mtimes() -> str:
    """The newest .py in the package, to the second.

    Not a version. It changes whenever the code does, which is all that
    is needed to tell two processes apart.
    """
    newest = _newest()
    if not newest:
        return "unknown"
    return datetime.fromtimestamp(newest, timezone.utc).strftime("%m%d-%H%M")


def build_id() -> str:
    """A short, stable name for the code this process loaded.

    Computed once per process, deliberately: it must describe what is
    RUNNING, not what is on disk now. A value that followed the files
    would make a stale process claim to be fresh, which is the exact
    failure this module exists to expose.
    """
    global _cached
    if _cached is None:
        _cached = (os.environ.get("TRADESYNC_BUILD")
                   or _from_git() or _from_mtimes())
    return _cached
