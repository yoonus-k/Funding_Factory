"""A seat in a tier, and who has sat in it.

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

Tier sizes come from `SimulationConfig.seats_for`, which reads the guide's
capital allocation: Tier 1 and Tier 2 are $500K each (5 x $100K), Tier 3 is
$200-300K of evaluations in flight.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Occupancy:
    """One account's tenancy of one seat.

    `to_step` is the LAST step the account actually held the seat (inclusive),
    or None while it is still sitting there. `exit_reason` is a `Reason` value:
    promoted onward, blown, or paid out and closed.
    """

    account_id: int
    tier: str
    seat: int
    from_step: int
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

    tier: str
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
