"""A seat at a level, and who has sat in it.

The field guide's rotation calendar has one row per *account slot*, not per
account: `Acc 2 · Alpha` is binned in week 6 and a replacement takes the same
row. The row is the seat; the account is whoever is sitting in it.

Modelling that explicitly does two jobs at once, which is why it exists:

  * **The calendar gets stable rows.** Lane packing assigned rows greedily, so
    a row meant nothing and an account could jump rows between renders. A seat
    is a fixed, bounded, nameable thing.
  * **The duty cycle gets a correct phase.** Rotation offset used to come from
    `account_id % period`, which bunched every account's rest into the same
    window -- the fleet went off duty together, which is the one thing the
    Revolving Door exists to prevent. Offset now comes from the seat index, so
    seats rest in turn and a replacement inherits its seat's rhythm rather than
    restarting the cycle.

Every level has seats -- P1, P2 and Funded are one structure with three sets of
numbers -- and the count comes from `SimulationConfig.seats_for`, which reads
the guide's capital allocation: funded and P2 are $500K each (5 x $100K), P1 is
$200-300K of evaluations in flight.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Occupancy:
    """One account's tenancy of one seat.

    `from_step` is when the seat was taken; `start_step` is when the occupant is
    scheduled to take its first trade there, which is later by its level's
    ladder rung. The gap between them is what the calendar draws as reserved
    (PENDING) cells, and it is the ladder.

    `to_step` is the LAST step the account actually held the seat (inclusive),
    or None while it is still sitting there. `exit_reason` is a `Reason` value:
    promoted onward, blown, or paid out and closed.

    The schedule lives here rather than on the account because an account has
    one `start_step` and several tenancies -- it is re-dated every time it is
    promoted, so asking the account when *this* tenancy was due to begin gives
    the wrong answer for every tenancy but the last.
    """

    account_id: int
    phase: str
    seat: int
    from_step: int
    start_step: int = 0
    to_step: int | None = None
    exit_reason: str | None = None

    @property
    def open(self) -> bool:
        return self.to_step is None

    def span(self, last_step: int) -> tuple[int, int]:
        """Inclusive step range, closing an open tenancy at `last_step`."""
        return int(self.from_step), int(last_step if self.to_step is None else self.to_step)


@dataclass
class Slot:
    """One seat: a row in the calendar, occupied by at most one account."""

    phase: str
    index: int
    occupant: int | None = None
    history: list[Occupancy] = field(default_factory=list)
    # When this seat last emptied. Drives least-recently-used selection, which
    # is what stops every replacement piling into seat 0 -- with lowest-index
    # selection one row became a conveyor belt while the rest sat empty, and
    # every funded replacement inherited the same duty phase.
    vacated_step: int | None = None

    @property
    def free(self) -> bool:
        return self.occupant is None

    @property
    def never_used(self) -> bool:
        return not self.history

    @property
    def label(self) -> str:
        """`S1` … matching the guide's `Acc 1`, one-based for human reading."""
        return f"S{self.index + 1}"
