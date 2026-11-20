"""Who sits where, and therefore who rests when.

The pipeline decides *that* an account moves between levels; this decides *which
seat* it takes when it gets there, and that choice sets its duty-cycle phase.

**All three levels work the same way.** P1, P2 and Funded each hold a fixed row
of seats and each runs its own duty cycle out of `config.rotation_for(phase)`.
Nothing here branches on which level it is looking at -- if funded behaves
differently from P1 it is because their numbers differ, not because the code
knows the difference.

Three rules, each of which was a bug before it was a rule:

  * **A seat is vacated only when the account actually leaves the level** -- not
    when it passes. An account that has cleared Phase 2 but is waiting for a
    funded seat keeps its P2 seat and shows as READY, which is the guide's
    "backup ready, activate immediately, zero downtime".
  * **Least-recently-used seat wins, not lowest index.** Lowest-index put every
    replacement back into seat 0.
  * **Duty phase comes from the seat, not the account.** A replacement inherits
    its row's rhythm instead of restarting the cycle.
  * **No two entrants to a level start on the same trade.** The ladder is a
    per-seat opening date, so once every seat has opened it stopped separating
    anything; accounts promoted together entered together. `start_step_for`
    pushes a colliding entrant one rung on.
"""

from __future__ import annotations

from tradesync.models.enums import Phase
from tradesync.models.slot import Occupancy, Slot


def first_activation(seat_index: int, rung: int) -> int:
    """The earliest trade at which a seat may be used at all. THE LADDER.

    Field guide p3, rule 01: "Accounts don't start simultaneously ... each offset
    by 1 week", and the core loop's "STAGGER ENTRY: activate weekly". Its
    rotation calendar draws exactly this -- Acc 1 activates in W1, Acc 2 in W2,
    ... Acc 5 in W5 -- so seat k opens at `k * rung`.

    **It is a per-seat opening date, not a queue.** An earlier version made every
    entrant wait one rung behind the previous one *forever*, which meant a
    replacement bought at trade 5 could not start until trade 125: four seats
    permanently idle and one account trading, the opposite of the fleet the
    guide draws. The guide's own calendar refutes it directly -- Acc 2 is binned
    in W6, sits out W7 and is ON again in W8. Once a seat has opened it refills
    immediately; the ladder is the ramp-up, and it happens once.
    """
    return max(0, int(seat_index)) * max(0, int(rung))


def rotation_offset(seat_index: int, on_steps: int, off_steps: int) -> int:
    """Duty-cycle phase for a seat, in trades.

    **Each seat rests after it has served a full ON run of its own**, which is
    what makes the ladder and the rotation one motion instead of two. Seat k
    opens `k` rungs late, so its rest has to be `k` rungs late too:

        offset(k) = (-k * off) % period

    At 5 seats, 4 ON / 1 OFF, rung 1 that is offsets 0, 4, 3, 2, 1, and the
    fleet reads exactly as the strategy describes it:

        trade 0   A0                 A0 opens
        trade 1   A0 A1              A1 opens
        trade 2   A0 A1 A2
        trade 3   A0 A1 A2 A3
        trade 4      A1 A2 A3 A4     A0 rests -- it has traded its 4
        trade 5   A0    A2 A3 A4     A1 rests -- it has traded its 4

    Four of five trading from the moment the fleet is up, forever.

    The sign is load-bearing and was wrong. `+k * off` rested seat k *earlier*
    the later it opened, so A1 (opening at trade 1) went off after two trades
    instead of four and the fleet never settled into the pattern above.
    """
    period = int(on_steps) + int(off_steps)
    if period <= 0 or off_steps <= 0:
        return 0
    return (-int(seat_index) * int(off_steps)) % period


def on_duty(step: int, offset: int, on_steps: int, off_steps: int) -> bool:
    """Is a seat with this offset trading at this step? The one duty rule."""
    if int(on_steps) <= 0 or int(off_steps) <= 0:
        return True
    return (int(step) + int(offset)) % (int(on_steps) + int(off_steps)) < int(on_steps)


class SeatingChart:
    """The three levels as fixed rows of seats."""

    def __init__(self, config):
        self.config = config
        self.levels: dict[str, list[Slot]] = {
            phase: [Slot(phase=phase, index=i) for i in range(config.seats_for(phase))]
            for phase in Phase.ORDER
        }

    # -- queries ---------------------------------------------------------
    def seats(self, phase: str) -> list[Slot]:
        return self.levels[phase]

    def free_seat(self, phase: str) -> Slot | None:
        """The free seat that has been empty longest; unused seats first.

        Deterministic, so a run stays reproducible. Least-recently-used rather
        than lowest-index because lowest-index put every replacement back into
        seat 0: one calendar row became a conveyor belt of nine short tenancies
        while the rows beside it stayed empty, and -- worse -- every funded
        replacement inherited seat 0's duty phase, undoing the interleave.
        """
        free = [slot for slot in self.levels[phase] if slot.free]
        if not free:
            return None

        def rank(slot: Slot) -> tuple[int, int, int]:
            if slot.never_used:
                return (0, 0, slot.index)
            return (1, slot.vacated_step if slot.vacated_step is not None else 0, slot.index)

        return min(free, key=rank)

    def seat_of(self, account_id: int) -> tuple[str, int] | None:
        for phase, slots in self.levels.items():
            for slot in slots:
                if slot.occupant == account_id:
                    return phase, slot.index
        return None

    def occupancies(self) -> list[Occupancy]:
        """Every tenancy ever, ordered by level then seat then time."""
        out: list[Occupancy] = []
        for phase in Phase.ORDER:
            for slot in self.levels[phase]:
                out.extend(slot.history)
        return out

    def restore(self, occupancies: list[Occupancy]) -> None:
        """Rebuild the seating from stored tenancies (see store/ledger.py).

        A run loaded back out of SQLite has to answer `get_calendar` exactly as
        the live run did, so occupancy is persisted rather than re-derived --
        an account's seat history across levels cannot be recovered from the
        trade log alone.
        """
        for slots in self.levels.values():
            for slot in slots:
                slot.history.clear()
                slot.occupant = None
                slot.vacated_step = None
        for item in occupancies:
            slots = self.levels.get(item.phase)
            if slots is None or item.seat >= len(slots):
                continue  # seat counts changed since the run was stored
            slot = slots[item.seat]
            slot.history.append(item)
            if item.open:
                slot.occupant = item.account_id
            else:
                slot.vacated_step = item.to_step

    # -- mutations -------------------------------------------------------
    def booked_starts(self, phase: str, step: int) -> set[int]:
        """Start trades already claimed by entrants to this level.

        Only claims that have not come up yet can be collided with, so this is
        a handful of entries however long the run is -- one per seat at most.
        A tenancy that began trading long ago is not an *entrant* and is not in
        the way.

        **ONLY AN OPEN TENANCY HOLDS A CLAIM.** A closed one cannot be routed to
        -- live, `evaluate` LEFT JOINs `occupancy ON to_seq IS NULL`, and here a
        vacated slot has no occupant -- so it will take no trade at any step at or
        beyond the present, and this set is already filtered to those. There is no
        second account for the next entrant to be decorrelated from, which is the
        one and only thing the collision rule exists for.

        Closed tenancies used to count, on the reasoning that a dead claim costs
        one rung while ignoring it risks two accounts on one start trade. That
        risk needs a LIVE account on the other side of it. Measured live, and it
        is not the "rare tenancy" the old note assumed: standing the whole fleet
        down left five tenancies claiming starts 0-4, and the demo terminal seated
        in their place was pushed to signal 5 and copied nothing, on a fleet table
        showing it seated, bound and online.

        The first fix here was `to_step >= start_step` -- keep the claim of a
        tenancy that lived to see its own rung -- and it did not work, because
        `to_step` is inclusive and clamped never to fall below `from_step`. An
        account stood down before the fleet had taken a single signal is recorded
        as having held the seat *through* signal 0, so its claim on 0 survived and
        pushed the replacement to 1. `to_step` cannot answer "did it trade": only
        `open` can answer "will it".
        """
        cutoff = int(step)
        return {int(o.start_step)
                for slot in self.levels[phase]
                for o in slot.history
                if int(o.start_step) >= cutoff
                and o.open}

    def start_step_for(self, phase: str, seat_index: int, step: int,
                       booked: set[int] | None = None) -> int:
        """When an account taking this seat now may take its first trade.

        Two rules, and the second one is why this is not just a `max`:

          * **the seat's opening date, or now, whichever is later.** Seat k opens
            at `k * rung`, which ladders the opening batch and then gets out of
            the way -- a seat that has already opened refills immediately.
          * **no two entrants to a level start on the same trade.** Field guide
            p3, rule 01: "Accounts don't start simultaneously." Two accounts
            promoted on the same trade used to enter on the same trade, because
            by then every seat's opening date was in the past, so the ladder was
            an opening ramp and nothing else. Measured over 25 seeds, 22% of P2
            entrants shared their start trade with another entrant.

        The push is one rung at a time against claims that have not come up yet,
        so it is not the queue this replaced: a colliding entrant waits behind
        the accounts arriving *with* it, never behind every account that ever
        arrived. With nothing else entering, it does not wait at all.
        """
        rung = self.config.stagger_for(phase)
        start = max(int(step), first_activation(seat_index, rung))
        if rung <= 0:
            return start
        claimed = self.booked_starts(phase, step) if booked is None else booked
        while start in claimed:      # terminates: `claimed` is finite
            start += rung
        return start

    def sit(self, account, phase: str, step: int) -> Slot | None:
        """Seat an account in the longest-empty seat of a level.

        Returns None when the level is full, which the pipeline treats as "no
        capacity" -- the account stays in its buffer. Two things come from the
        seat, and that is the whole point of seats existing: the duty-cycle
        phase, and the ladder's opening date.

        The schedule is recorded on the TENANCY because an account is re-dated
        every time it is promoted, so only the tenancy can say when *this* stint
        was due to begin.
        """
        slot = self.free_seat(phase)
        if slot is None:
            return None
        on, off = self.config.rotation_for(phase)
        start = self.start_step_for(phase, slot.index, step)
        slot.occupant = int(account.account_id)
        slot.history.append(Occupancy(
            account_id=int(account.account_id), phase=phase, seat=slot.index,
            from_step=int(step), start_step=int(start)))
        account.seat = slot.index
        account.rotation_offset = rotation_offset(slot.index, on, off)
        account.start_step = int(start)
        account.next_active_step = int(start)
        return slot

    def stand(self, account_id: int, step: int, reason: str | None = None) -> None:
        """Free the seat this account holds and close its tenancy."""
        found = self.seat_of(account_id)
        if found is None:
            return
        phase, index = found
        slot = self.levels[phase][index]
        slot.occupant = None
        slot.vacated_step = int(step)
        if slot.history and slot.history[-1].open:
            last = slot.history[-1]
            slot.history[-1] = Occupancy(
                account_id=last.account_id, phase=last.phase, seat=last.seat,
                from_step=last.from_step, start_step=last.start_step,
                to_step=int(step), exit_reason=reason)

    # -- duty ------------------------------------------------------------
    def on_duty_seats(self, step: int, phase: str = Phase.FUNDED) -> list[int]:
        """Seats of one level trading at this step. The revolving-door health check."""
        on, off = self.config.rotation_for(phase)
        return [slot.index for slot in self.levels[phase]
                if on_duty(step, rotation_offset(slot.index, on, off), on, off)]
