"""The simulator's seating rules, in the live system, unmodified.

**The single most important line in Phase 3 is that this file imports rather than
reimplements.** `docs/plans/copier/production_plan.md` §13 opens with it, and this repository
has already paid for the alternative once: the CLI carried a second copy of the
model, the copies drifted, and the divergent one manufactured exactly the
diversification the simulator exists to measure. A live router that reimplements
`on_duty` or `first_activation` is that same mistake with money attached.

So the ladder, the duty cycle and the collision push are `tradesync.engine.seating` --
the same bytes the simulator and `checks/grid.py` run, reached by an ordinary
import because the live system is now part of the same package.

> **This file used to load those rules by PATH, with `importlib`, out of a
> `a hand-picked source/` directory `deploy.sh` populated with three hand-picked files.** That
> bought one thing: a VPS with no numpy, pandas or altair on it. It cost a
> deployment step that could silently ship a stale rule, a fingerprint endpoint
> to detect that, and a second way for `tradesync.models.enums` to exist in
> `sys.modules`. The live dashboard now draws the real rotation calendar, which
> means the box needs the scientific stack anyway -- so the trick paid for
> nothing and is gone. `source_fingerprint()` survives, because "which seating
> code is this box running" is still a question that deserves an answer.
"""

from __future__ import annotations

from pathlib import Path

from tradesync.engine.seating import SeatingChart, first_activation, on_duty, rotation_offset
from tradesync.models.enums import Phase, Reason, Status
from tradesync.models.slot import Occupancy, Slot

__all__ = [
    "Phase", "Status", "Reason", "Occupancy", "Slot", "SeatingChart",
    "first_activation", "rotation_offset", "on_duty",
    "PolicyShim", "source_fingerprint",
]

_SEATING = Path(__import__("tradesync.engine.seating", fromlist=["__file__"]).__file__)


def source_fingerprint() -> dict:
    """Where the rules came from and how big they are.

    Surfaced by `/admin/status` so "which seating code is this box running" is a
    question with an answer, not an assumption. It is now a plain module path
    rather than a deployed copy, which is the point.
    """
    return {
        "source_dir": str(_SEATING.parent),
        "sizes": {_SEATING.name: _SEATING.stat().st_size},
    }


class PolicyShim:
    """The three per-phase settings `SeatingChart` asks its config for.

    `SeatingChart` only ever calls `seats_for`, `stagger_for` and
    `rotation_for`, so a live policy row satisfies it exactly as
    `SimulationConfig` does -- which is why the same class can drive both.
    """

    __slots__ = ("_seats", "_stagger", "_rotation")

    def __init__(self, policy_row):
        self._seats, self._stagger, self._rotation = {}, {}, {}
        for phase in Phase.ORDER:
            # **A BAND MAY HAVE NO SEATS.** The ladder is funded-only now: the
            # factory carries an account through eval1 and eval2 and hands it
            # over at the first payout, so those two bands are configured to
            # zero rather than left standing empty. `SeatingChart` builds
            # `range(seats_for(phase))` and copes with 0 already -- this floor
            # of 1 was the only thing insisting every level exist. It lives
            # here and not in `tradesync/engine/seating.py`, so the simulator and
            # `checks/grid.py` still run byte-identical seating rules.
            self._seats[phase] = max(int(policy_row[f"{phase}_seats"] or 0), 0)
            self._stagger[phase] = max(int(policy_row[f"{phase}_stagger_trades"] or 0), 0)
            on = max(int(policy_row[f"{phase}_rotation_on_trades"] or 0), 0)
            off = max(int(policy_row[f"{phase}_rotation_off_trades"] or 0), 0)
            self._rotation[phase] = (on, off) if on > 0 and off > 0 else (0, 0)

    def seats_for(self, phase: str) -> int:
        return self._seats[phase]

    def stagger_for(self, phase: str) -> int:
        return self._stagger[phase]

    def rotation_for(self, phase: str) -> tuple[int, int]:
        return self._rotation[phase]
