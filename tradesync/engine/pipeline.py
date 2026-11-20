"""The three-level account factory.

P1 → P2 → Funded. Each level fills its seats from a bounded buffer fed by the
level below; the first is fed by buying evaluations, which is the only place
money leaves the bankroll.

**The three levels are one machine.** A `Stage` names only what genuinely
differs -- where its entrants queue and which buffer it must not overfill. Seat
count, ladder rung and duty cycle all come from `config` keyed by phase, so
adding a level is a YAML edit and nothing here special-cases funded.

Order matters and is fixed: funded first, then P2, then P1. Draining downstream
before filling upstream is what lets an account promoted this step free a buffer
slot for the account behind it in the same step.
"""

from __future__ import annotations

from dataclasses import dataclass

from tradesync.models.account import AccountState
from tradesync.models.enums import CashFlow, Phase, Reason, Status
from tradesync.models.events import CashEvent


@dataclass(frozen=True)
class Stage:
    """One level of the factory, described rather than coded.

    `inbox` is the simulator attribute holding the queue of accounts that have
    passed the previous level and are waiting for a seat here. The first level
    has none -- its inbox is the bankroll.

    Note what is NOT here: seat count, ladder rung and duty cycle. Those are
    per-level config read by phase, so all three levels behave identically and
    only their numbers differ.
    """

    phase: str
    inbox: str | None = None
    downstream_queue: str | None = None
    downstream_cap_field: str | None = None

    def downstream_has_room(self, sim) -> bool:
        if self.downstream_queue is None:
            return True
        queue = getattr(sim, self.downstream_queue)
        return len(queue) < int(getattr(sim.config, self.downstream_cap_field))


class Pipeline:
    """Moves accounts between stages and buys the ones that start it all."""

    # Concurrency is not named here any more: a stage holds exactly as many
    # accounts as it has seats, and seat counts come from `config.seats_for`.
    STAGES = (
        Stage(phase=Phase.FUNDED, inbox="funded_waiting"),
        Stage(phase=Phase.EVAL2, inbox="p2_waiting",
              downstream_queue="funded_waiting", downstream_cap_field="funded_buffer_cap"),
        Stage(phase=Phase.EVAL1,
              downstream_queue="p2_waiting", downstream_cap_field="p2_buffer_cap"),
    )

    def __init__(self, sim):
        self.sim = sim

    # -- helpers ---------------------------------------------------------
    def _holds(self, account: AccountState) -> bool:
        """Identity membership. `in` uses the dataclass __eq__ and would compare
        every field of every account, which gets expensive once the pipeline is
        wide."""
        return any(item is account for item in self.sim.accounts)

    # -- the two things a stage can do -----------------------------------
    def _promote(self, stage: Stage, step: int) -> None:
        """Pull accounts out of this stage's inbox until every seat is taken.

        The seat, not a headcount, is the capacity check. An account leaves its
        old seat only once a seat here is confirmed free -- vacating first and
        failing to sit would strand it with no row on the calendar.

        A promoted account inherits the LADDER of the seat it lands in: it may
        not trade before that seat's opening date (`seat index x rung`). Once
        the level has ramped up, that date is in the past and promotion is
        immediate -- the guide's "activate immediately, zero downtime".
        """
        sim = self.sim
        queue = getattr(sim, stage.inbox)

        while queue and stage.downstream_has_room(sim):
            if sim.seating.free_seat(stage.phase) is None:
                break
            account = queue.pop(0)
            # `to_step` is the last step the account actually held the seat.
            # `manage` runs at the END of step-1, so an account promoted here
            # stopped occupying its old seat then -- not on `step`, which is
            # when its successor takes it. Getting this wrong overlaps two
            # tenancies on one seat and puts two accounts on one calendar row.
            sim.seating.stand(account.account_id, step - 1, Reason.PROMOTED)
            # `sit` sets seat, duty phase, start_step and next_active_step: the
            # seat decides all four, which is why seats exist.
            sim.seating.sit(account, stage.phase, step)
            account.status = stage.phase
            if not self._holds(account):
                sim.accounts.append(account)

    def _purchase_budget(self, stage: Stage, step: int) -> int:
        """How many evaluations may be bought on this step.

        `initial_accounts` at step 0, then as many as there are free P1 seats --
        the pipeline refills on demand (rule 04, "maintain the Phase 1 pipeline,
        continuously pass evaluations"; rule 03, "never have downtime").

        Purchases are not rate-limited, and neither is entry once a seat has
        opened. Both have been throttled at different times and both throttles
        did the same damage -- starving the levels so the fleet never filled.
        The ladder is a per-seat opening date, applied once during ramp-up.
        """
        sim = self.sim
        if step <= 0:
            return max(int(sim.config.initial_accounts), 1)
        return sim.config.seats_for(stage.phase)

    def _purchase(self, stage: Stage, step: int) -> None:
        """Buy new evaluations, bankroll permitting.

        At a low bankroll the `bankroll >= eval_fee` guard, not the seat count,
        is the real constraint: 2500 / 500 is exactly 5 opening accounts.
        """
        sim = self.sim
        budget = self._purchase_budget(stage, step)
        day = step // max(int(sim.config.trades_per_day), 1)

        while budget > 0 and sim.bankroll >= sim.config.eval_fee and stage.downstream_has_room(sim):
            seat = sim.seating.free_seat(stage.phase)
            if seat is None:
                break
            # The SAME schedule `sit` will record below -- `start_step_for` is a
            # pure function of the seat, the step and the starts already claimed,
            # none of which move between here and there. Asked twice so the fee
            # can be refused before it is paid, not two independent answers.
            first_step = sim.seating.start_step_for(stage.phase, seat.index, step)
            # Don't pay a fee for a seat that cannot trade before the run ends:
            # that burns bankroll on an account with no trades and inflates the
            # fee total the ROI is measured against.
            if first_step >= sim.steps:
                break
            budget -= 1
            # Evaluations are BOUGHT the moment there is a seat and the money,
            # but STARTED on the ladder -- seat k opens at `k x rung`. Owning
            # five evaluations does not mean trading all five today, and
            # starting them together would make them one account wearing five
            # hats, since co-live accounts share every trade.
            account = sim.make_account(sim.next_account_id, stage.phase,
                                       start_step=first_step, purchased_step=step)
            sim.next_account_id += 1
            sim.bankroll -= sim.config.eval_fee
            sim.cash_events.append(CashEvent(
                step=step, day=day, event=CashFlow.EVAL_FEE,
                amount=-sim.config.eval_fee, bankroll=sim.bankroll))
            # Seated from the moment it is paid for, not from its first trade:
            # the seat is occupied while the account waits for its rung, which
            # is what stops a replacement being bought into the same row and
            # what draws the ladder as a staircase from step 0.
            sim.seating.sit(account, stage.phase, step)
            sim.accounts.append(account)

    # -- entry point -----------------------------------------------------
    def manage(self, step: int) -> None:
        for stage in self.STAGES:
            if stage.inbox is None:
                self._purchase(stage, step)
            else:
                self._promote(stage, step)


# Where an account waits after passing a stage, and what status it wears there.
PROMOTION = {
    Phase.EVAL1: ("p2_waiting", Phase.EVAL2, Status.WAITING_P2),
    Phase.EVAL2: ("funded_waiting", Phase.FUNDED, Status.WAITING_FUNDED),
}
