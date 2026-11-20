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
    # For places where the name has to fit: chart bands, sidebar rows, flags.
    SHORT = {EVAL1: "P1", EVAL2: "P2", FUNDED: "Funded"}

    @classmethod
    def rank(cls, phase: str) -> int:
        return cls.ORDER.index(phase)

    @classmethod
    def short(cls, phase: str) -> str:
        return cls.SHORT.get(phase, phase)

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


class Marker:
    """A one-off event drawn on top of a calendar cell, never replacing it.

    A lock happens *on* a winning trade and a bin *on* a losing one, so
    recolouring the cell would destroy the win/loss reading. These overlay it.
    """

    LOCK = "lock"
    BIN = "bin"
    PROMOTE = "promote"

    GLYPH = {LOCK: "◆", BIN: "✕", PROMOTE: "▲"}
    LABEL = {LOCK: "Payout locked", BIN: "Binned (hit the loss limit)",
             PROMOTE: "Passed to the next level"}


class Reason:
    """Why a trade event was written. This is the event log's type tag."""

    TRADE = "trade"
    SKIPPED = "skipped"
    REST = "rotation_rest"
    P1_PASSED = "eval1_passed"
    P2_PASSED = "eval2_passed"
    BLOWN = "failed_drawdown"
    # A separate tag from BLOWN on purpose: a daily limit and a total drawdown
    # kill an account for different reasons and at different balances, and
    # telling them apart is most of what "why do my evaluations fail" means.
    DAILY_LOSS = "failed_daily_loss"
    LOCK_RESET = "payout_locked_reset"
    PAID = "payout_completed"
    # Not a trade-event tag: why an account vacated a seat (see models/slot.py).
    PROMOTED = "promoted"

    # Not trade-event tags either: why a seat-step has no trade event at all.
    # A cell with no record is drawn from the tenancy alone, and these are the
    # only two ways that happens.
    WAITING_RUNG = "waiting_for_rung"
    HOLDING_SEAT = "holding_seat"

    # Reasons that move an account between stages -- what the funnel counts.
    TRANSITIONS = (P1_PASSED, P2_PASSED, PAID, BLOWN, DAILY_LOSS)
    # Both ways an account dies. `get_funnel` counts them together -- an account
    # is blown either way -- while the trade log keeps them apart.
    DEATHS = (BLOWN, DAILY_LOSS)

    # Why a cell is what it is, in words a chart tooltip can show. Every skip
    # draws the same grey, so this is the only place the difference between
    # "resting by rotation", "not started yet" and "routed and nothing opened"
    # is visible. Live, the router's own vocabulary arrives here too and is
    # NOT enumerated: `viz.calendar` falls back to the raw word with its
    # underscores opened out, which is how a new router verdict shows up in the
    # tooltip without a second list to keep in step.
    WHY = {
        TRADE: "traded",
        SKIPPED: "setup skipped",
        REST: "resting (rotation)",
        WAITING_RUNG: "waiting for its rung",
        HOLDING_SEAT: "seat held, waiting for room above",
        P1_PASSED: "passed to Phase 2",
        P2_PASSED: "passed to Funded",
        BLOWN: "blown (drawdown)",
        DAILY_LOSS: "blown (daily loss limit)",
        LOCK_RESET: "payout locked",
        PAID: "paid out and closed",
        # Live only, and the one value here that is a FAULT: the router cleared
        # this account and no position opened. A terminal that is down, or an
        # order the broker rejected.
        "routed_not_executed": "routed, but nothing opened",
    }

    # How a stint ended, in words a chart tooltip can show.
    OUTCOME = {
        P1_PASSED: "passed to Phase 2",
        P2_PASSED: "passed to Funded",
        BLOWN: "blown",
        DAILY_LOSS: "blown (daily loss limit)",
        LOCK_RESET: "payout locked",
        PAID: "paid out and closed",
    }

    # Which calendar marker a logged reason raises. Reasons absent from this
    # map (a plain trade, a rest, a skip) draw no marker at all.
    MARKER = {
        P1_PASSED: Marker.PROMOTE,
        P2_PASSED: Marker.PROMOTE,
        BLOWN: Marker.BIN,
        DAILY_LOSS: Marker.BIN,
        LOCK_RESET: Marker.LOCK,
        PAID: Marker.LOCK,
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
    # Seated but not trading: passed its stage and holding the seat until the
    # level above has room. The guide's "backup ready, zero downtime".
    READY = "ready"

    CELL_KINDS = (WIN, LOSS, REST, SKIP, READY, PENDING)
    SLICE_KINDS = (TRADE, REST, SKIP, WAITING, PENDING)
    LABEL = {
        WIN: "Win", LOSS: "Loss", REST: "Off duty", SKIP: "Skipped",
        TRADE: "Traded", WAITING: "In a buffer", PENDING: "Waiting to start",
        READY: "Backup ready",
    }


class CashFlow:
    """Ledger entries on the fee bankroll."""

    EVAL_FEE = "eval_fee_paid"
    PAYOUT = "payout_locked"
    # A refund is not profit: it returns money already spent, so it reaches the
    # bankroll without touching `locked_payout_total`.
    FEE_REFUND = "eval_fee_refunded"


class Source:
    """Where a stored run came from. The whole reason the ledger has a schema."""

    SIM = "sim"
    LIVE = "live"
    ALL = (SIM, LIVE)
