"""Where this system keeps files that are not code.

**THE DATABASES USED TO LIVE WHEREVER THE MODULE THAT OPENED THEM HAPPENED TO
SIT**, and the worst of them was a 50 MB copy of the live fleet inside the
Python package. `push.ps1` carries an explicit exclusion for exactly that file
-- "the DEVELOPER's fleet. Landing next to the real one is at best confusing
and at worst the file the service opens" -- which is a guard that only exists
because the file was in the wrong place. They are under `storage/` now:

    storage/simulator.db          the simulator's run ledger
    storage/live/tradesync.db     a local copy of the copier's database
    storage/snapshots/            VACUUM INTO pulls from the control host

**IT FINDS THE CHECKOUT RATHER THAN COUNTING PARENTS**, because this package
lives at two different depths: `src/tradesync/` in the repository, and a flat
`/opt/tradesync/tradesync/` on the control host. A literal `parents[n]` is
wrong in one of them whichever n is chosen, which is a mistake this repository
has now made three times.

**AND OFF A CHECKOUT EVERY CALLER KEEPS THE BEHAVIOUR IT ALREADY HAD.** That
is deliberate and it is the whole reason `fallback` is a required argument.
On the control host `TRADESYNC_DB` is set by systemd and none of this runs --
but if it ever is not, `db.py` must go on creating its database exactly where
it always did. CLAUDE.md already warns that a bare `python -m tradesync.live.…`
there "silently creates a second database"; moving where that lands would make
a known footgun unfamiliar as well as sharp.
"""

from __future__ import annotations

import os
from pathlib import Path

#: What marks a checkout. Present in the repository, absent from the tree
#: `install_vps.sh` and `deploy.sh` lay down, which is what makes it a test
#: for "am I running from source" rather than for a directory name.
MARKER = "pyproject.toml"


def checkout(start: Path | None = None) -> Path | None:
    """The repository root, or None when this is not running from source."""
    here = (start or Path(__file__)).resolve()
    for candidate in (here, *here.parents):
        if (candidate / MARKER).is_file():
            return candidate
    return None


def storage(*parts: str, fallback: Path) -> Path:
    """`<checkout>/storage/<parts>` from source, else `fallback`.

    `fallback` has no default on purpose: every caller has to state what it
    did before `storage/` existed, so that moving this never silently changes
    where a deployed process writes.
    """
    root = checkout()
    if root is None:
        return Path(fallback)
    return root.joinpath("storage", *parts)


def env_or_storage(var: str, *parts: str, fallback: Path) -> Path:
    """An environment override first, then `storage()`.

    The override is how every deployed process is pointed at its real file,
    and it wins over both branches below it.
    """
    value = os.environ.get(var)
    return Path(value) if value else storage(*parts, fallback=fallback)
