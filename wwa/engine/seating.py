"""Who sits where, and therefore who rests when.

The pipeline decides *that* an account moves between tiers; this decides *which
seat* it takes when it gets there, and that choice sets its duty-cycle phase.

Two rules, both load-bearing:

  * **Lowest free seat wins.** Deterministic, so a run is reproducible and the
    calendar's rows do not shuffle between renders.
  * **A seat is vacated only when the account actually leaves the tier** -- not
    when it passes. An account that has cleared Phase 2 but is waiting for a
    funded seat keeps its Tier 2 seat and shows as READY, which is the guide's
    "Tier 2 backup ready, activate immediately, zero downtime".
"""

from __future__ import annotations

from wwa.models.enums import Phase
from wwa.models.slot import Occupancy, Slot


def rotation_offset(seat_index: int, on_steps: int, off_steps: int) -> int:
    """Duty-cycle phase for a seat, in steps.

    Seat k starts its rest one off-block later than seat k-1, so at the guide's
    settings (5 seats, 4 weeks ON / 1 week OFF) the offsets are 0, 25, 50, 75,
    100 over a 125-step period: **exactly one seat resting each week and four
    trading**, which is what "max 3-4 active simultaneously" means.

    When the seat count does not divide the period evenly the later seats share
    a rest week rather than spreading fractionally -- predictable, and week
    aligned, which matters more here than perfect balance.
    """
    period = int(on_steps) + int(off_steps)
    if period <= 0 or off_steps <= 0:
        return 0
    return (int(seat_index) * int(off_steps)) % period


class SeatingChart:
    """The three tiers as fixed rows of seats."""

    def __init__(self, config):
        self.config = config
        self.tiers: dict[str, list[Slot]] = {
            tier: [Slot(tier=tier, index=i) for i in range(config.seats_for(tier))]
            for tier in Phase.ORDER
        }

    # -- queries ---------------------------------------------------------
    def seats(self, tier: str) -> list[Slot]:
        return self.tiers[tier]

    def free_seat(self, tier: str) -> Slot | None:
        """The free seat that has been empty longest; unused seats first.

        Deterministic, so a run stays reproducible. Least-recently-used rather
        than lowest-index because lowest-index put every replacement back into
        seat 0: one calendar row became a conveyor belt of nine short tenancies
        while the rows beside it stayed empty, and -- worse -- every funded
        replacement inherited seat 0's duty phase, undoing the interleave.
        """
        free = [slot for slot in self.tiers[tier] if slot.free]
        if not free:
            return None
        def rank(slot: Slot) -> tuple[int, int, int]:
            if slot.never_used:
                return (0, 0, slot.index)
            return (1, slot.vacated_step if slot.vacated_step is not None else 0, slot.index)

        return min(free, key=rank)

    def seat_of(self, account_id: int) -> tuple[str, int] | None:
        for tier, slots in self.tiers.items():
            for slot in slots:
                if slot.occupant == account_id:
                    return tier, slot.index
        return None

    def occupancies(self) -> list[Occupancy]:
        """Every tenancy ever, ordered by tier then seat then time."""
        out: list[Occupancy] = []
        for tier in Phase.ORDER:
            for slot in self.tiers[tier]:
                out.extend(slot.history)
        return out

    def restore(self, occupancies: list[Occupancy]) -> None:
        """Rebuild the seating from stored tenancies (see store/ledger.py).

        A run loaded back out of SQLite has to answer `get_calendar` exactly as
        the live run did, so occupancy is persisted rather than re-derived --
        an account's seat history across tiers cannot be recovered from the
        trade log alone.
        """
        for slots in self.tiers.values():
            for slot in slots:
                slot.history.clear()
                slot.occupant = None
                slot.vacated_step = None
        for item in occupancies:
            slots = self.tiers.get(item.tier)
            if slots is None or item.seat >= len(slots):
                continue  # seat counts changed since the run was stored
            slot = slots[item.seat]
            slot.history.append(item)
            if item.open:
                slot.occupant = item.account_id
            else:
                slot.vacated_step = item.to_step

    # -- mutations -------------------------------------------------------
    def sit(self, account, tier: str, step: int) -> Slot | None:
        """Seat an account in the lowest free seat of a tier.

        Returns None when the tier is full, which the pipeline treats as "no
        capacity" -- the account stays in its buffer. Sets the account's
        rotation offset from the seat, which is the whole point.
        """
        slot = self.free_seat(tier)
        if slot is None:
            return None
        slot.occupant = int(account.account_id)
        slot.history.append(Occupancy(account_id=int(account.account_id), tier=tier,
                                      seat=slot.index, from_step=int(step)))
        account.seat = slot.index
        account.rotation_offset = rotation_offset(
            slot.index, self.config.rotation_on_trades, self.config.rotation_off_trades)
        return slot

    def stand(self, account_id: int, step: int, reason: str | None = None) -> None:
        """Free the seat this account holds and close its tenancy."""
        found = self.seat_of(account_id)
        if found is None:
            return
        tier, index = found
        slot = self.tiers[tier][index]
        slot.occupant = None
        slot.vacated_step = int(step)
        if slot.history and slot.history[-1].open:
            last = slot.history[-1]
            slot.history[-1] = Occupancy(
                account_id=last.account_id, tier=last.tier, seat=last.seat,
                from_step=last.from_step, to_step=int(step), exit_reason=reason)

    # -- duty ------------------------------------------------------------
    def on_duty_seats(self, step: int) -> list[int]:
        """Funded seats trading at this step. The revolving-door health check."""
        on = int(self.config.rotation_on_trades)
        off = int(self.config.rotation_off_trades)
        seats = self.tiers[Phase.FUNDED]
        if on <= 0 or off <= 0:
            return [slot.index for slot in seats]
        period = on + off
        return [slot.index for slot in seats
                if (step + rotation_offset(slot.index, on, off)) % period < on]
