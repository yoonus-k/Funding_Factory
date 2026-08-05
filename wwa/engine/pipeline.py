"""The three-stage account factory.

Phase 1 → Phase 2 → Funded. Each stage fills to its own concurrency cap, fed by
a bounded buffer from the stage above; the first stage is fed by buying
evaluations, which is the only place money leaves the bankroll.

This used to be three near-identical `while` blocks inside the simulator, which
is why the buffer caps were hardcoded to 5 for two years -- there was no object
to hang them on. A `Stage` now names its own cap, its own inbox and the
downstream queue it must not overfill, and `Pipeline.manage` walks them in order.

Order matters and is fixed: funded first, then Phase 2, then Phase 1. Draining
downstream before filling upstream is what lets an account promoted this step
free a buffer slot for the account behind it in the same step.
"""

from __future__ import annotations

from dataclasses import dataclass

from wwa.models.account import AccountState
from wwa.models.enums import CashFlow, Phase, Reason, Status
from wwa.models.events import CashEvent


@dataclass(frozen=True)
class Stage:
    """One tier of the factory, described rather than coded.

    `inbox` is the simulator attribute holding the queue of accounts that have
    passed the previous stage and are waiting for a slot here. The first stage
    has none -- its inbox is the bankroll.
    """

    phase: str
    inbox: str | None = None
    downstream_queue: str | None = None
    downstream_cap_field: str | None = None
    # Trading days an account must sit out after being promoted into this stage.
    # A funded account gets one; an evaluation starts immediately.
    settle_days: int = 0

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
        Stage(phase=Phase.FUNDED, inbox="funded_waiting", settle_days=1),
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

        The seat, not a headcount, is the capacity check now. An account leaves
        its old seat only once a seat here is confirmed free -- vacating first
        and failing to sit would strand it with no row on the calendar.
        """
        sim = self.sim
        queue = getattr(sim, stage.inbox)
        settle = stage.settle_days * max(int(sim.config.trades_per_day), 1)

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
            sim.seating.sit(account, stage.phase, step)
            account.next_active_step = step + settle
            account.status = stage.phase
            if not self._holds(account):
                sim.accounts.append(account)

    def _purchase_budget(self, step: int) -> int:
        """How many evaluations may be bought on this step.

        The opening batch is the ladder: `initial_accounts` bought at step 0 and
        started one `stagger` apart, which is the guide's "each offset by 1
        week". After that the pipeline refills on demand -- rule 04, "maintain
        the Phase 1 pipeline, continuously pass evaluations", and rule 03,
        "never have downtime".

        Replacements used to be throttled to one per `stagger` steps, because
        deployment timing was then the *only* thing decorrelating the fleet.
        It is not any more: duty phase now comes from the seat an account takes
        (engine/seating.py), so a replacement inherits its row's rhythm rather
        than restarting the cycle, and throttling purchases only starved the
        tiers -- the funded fleet never reached more than two of its five seats.
        """
        sim = self.sim
        if step <= 0:
            return max(int(sim.config.initial_accounts), 1)
        return int(sim.config.max_concurrent_p1)

    def _purchase(self, stage: Stage, step: int) -> None:
        """Buy new evaluations, bankroll permitting.

        At a low bankroll the `bankroll >= eval_fee` guard, not the cap, is the
        real constraint: 2500 / 500 is exactly the 5 opening accounts.
        """
        sim = self.sim
        budget = self._purchase_budget(step)
        day = step // max(int(sim.config.trades_per_day), 1)
        deployed = 0

        while (budget > 0
               and sim.seating.free_seat(stage.phase) is not None
               and sim.bankroll >= sim.config.eval_fee
               and stage.downstream_has_room(sim)):
            budget -= 1
            # The opening batch is BOUGHT together but STARTED on a ladder.
            # Owning five evaluations does not mean trading all five on day one
            # -- and starting them together would make them one account wearing
            # five hats, since co-live accounts share every trade. The gap
            # between purchase and start is what the grid draws as a rail.
            first_step = step + deployed * sim.stagger if step <= 0 else step
            account = sim.make_account(sim.next_account_id, stage.phase,
                                       start_step=first_step, purchased_step=step)
            sim.next_account_id += 1
            sim.bankroll -= sim.config.eval_fee
            sim.cash_events.append(CashEvent(
                step=step, day=day, event=CashFlow.EVAL_FEE,
                amount=-sim.config.eval_fee, bankroll=sim.bankroll))
            # Seated from the moment it is paid for, not from its first trade:
            # the seat is occupied while the account sits on the shelf, which is
            # what stops a replacement being bought into the same row.
            sim.seating.sit(account, stage.phase, step)
            sim.accounts.append(account)
            sim.last_purchase_step = first_step
            deployed += 1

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
