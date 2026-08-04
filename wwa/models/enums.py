"""The vocabulary of the model.

Every string the engine, the store and the charts agree on lives here once.
These were scattered string literals -- `"eval1"` appeared in the simulator, the
grid builder, the palette, the dashboard and four check scripts, and nothing
stopped a typo from silently creating a fourth phase.

Deliberately plain constant classes rather than `enum.Enum`. The values travel
through pandas frames, JSON config blobs and SQLite columns; a bare `str` is the
one type all three handle without an adapter, and `Phase.EVAL1` reads the same
as `"eval1"` everywhere it lands.
"""

from __future__ import annotations


class Phase:
    """Where an account sits in the pipeline. Ordered: accounts only fall down."""

    EVAL1 = "eval1"
    EVAL2 = "eval2"
    FUNDED = "funded"

    ORDER = (EVAL1, EVAL2, FUNDED)
    EVALUATIONS = (EVAL1, EVAL2)
    LABEL = {EVAL1: "Phase 1", EVAL2: "Phase 2", FUNDED: "Funded"}

    @classmethod
    def rank(cls, phase: str) -> int:
        return cls.ORDER.index(phase)

    @classmethod
    def is_evaluation(cls, phase: str) -> bool:
        return phase in cls.EVALUATIONS

    @classmethod
    def label(cls, phase: str) -> str:
        return cls.LABEL.get(phase, phase)


class Status:
    """What an account is doing right now.

    ACTIVE statuses trade. PARKED ones passed a stage and are queued for a slot
    in the next. TERMINAL ones never trade again.
    """

    EVAL1 = "eval1"
    EVAL2 = "eval2"
    FUNDED = "funded"
    WAITING_P2 = "waiting_p2"
    WAITING_FUNDED = "waiting_funded"
    FAILED = "failed"
    COMPLETED = "completed"

    ACTIVE = (EVAL1, EVAL2, FUNDED)
    PARKED = (WAITING_P2, WAITING_FUNDED)
    TERMINAL = (FAILED, COMPLETED)
    # Statuses that must not have their next_active_step rolled forward.
    FROZEN = PARKED + TERMINAL


class Reason:
    """Why a trade event was written. This is the event log's type tag."""

    TRADE = "trade"
    SKIPPED = "skipped"
    REST = "rotation_rest"
    P1_PASSED = "eval1_passed"
    P2_PASSED = "eval2_passed"
    BLOWN = "failed_drawdown"
    LOCK_RESET = "payout_locked_reset"
    PAID = "payout_completed"

    # Reasons that move an account between stages -- what the funnel counts.
    TRANSITIONS = (P1_PASSED, P2_PASSED, PAID, BLOWN)

    # How a stint ended, in words a chart tooltip can show.
    OUTCOME = {
        P1_PASSED: "passed to Phase 2",
        P2_PASSED: "passed to Funded",
        BLOWN: "blown",
        LOCK_RESET: "payout locked",
        PAID: "paid out and closed",
    }


class Action:
    """What one account did at one step, as the grid and the step slice say it.

    `PENDING` is the odd one out: it describes an account that has been bought
    and is waiting for its scheduled start, so it is the only action that does
    not come from a logged trade event.
    """

    WIN = "win"
    LOSS = "loss"
    REST = "rest"
    SKIP = "skip"
    TRADE = "trade"
    WAITING = "waiting"
    PENDING = "pending"

    CELL_KINDS = (WIN, LOSS, REST, SKIP)
    SLICE_KINDS = (TRADE, REST, SKIP, WAITING, PENDING)
    LABEL = {
        WIN: "Win", LOSS: "Loss", REST: "Resting", SKIP: "Skipped",
        TRADE: "Traded", WAITING: "In a buffer", PENDING: "Waiting to start",
    }


class CashFlow:
    """Ledger entries on the fee bankroll."""

    EVAL_FEE = "eval_fee_paid"
    PAYOUT = "payout_locked"


class Source:
    """Where a stored run came from. The whole reason the ledger has a schema."""

    SIM = "sim"
    LIVE = "live"
    ALL = (SIM, LIVE)
