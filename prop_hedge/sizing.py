"""Hedge lot sizing. One formula, and it stays one formula.

    Hedge/Trade = K x risk%            dollars the hedge must return per full stop
    hedge_lots  = Hedge/Trade / (stop_points x point_value)

That is the whole of it. Everything that makes K what it is -- the sunk-cost
ledger, the frozen-per-stage rule, the friction estimator, the cost-aware
denominator -- lives server-side in `hedger.py` and arrives here as a number on
a mandate.

WHY THIS FILE IS DELIBERATELY DUMB
----------------------------------
There are three places the hedge math exists: the MQL5 simulator (the oracle),
the server's ledger, and this. Three is already one too many. The rule that keeps
it safe is that **the agent APPLIES K and never DERIVES K** -- the moment this
module starts computing sunk cost there are two brains and the parity check
against the simulator stops meaning anything.

SCALE INVARIANCE
----------------
`hedge_lots` depends on the stop DISTANCE, never on anyone's balance or on the
prop trade's lot size. Halve the prop account and its lots halve too, but the
distance is unchanged -- so the hedge is unchanged. That is what lets the
simulator's figures carry over to a live account of a different size, and it is
also why basis error (plan 6.3) can never produce a wrong-sized hedge: a worse
fill price shifts P&L, not the distance the stop sits at.

RATIO IS ALREADY IN K
---------------------
`Mandate.k_per_percent` arrives with `hedge_ratio` already applied, exactly as
`CFirmAccount::StartStage` bakes it in. Applying it again here would square it --
a 0.5 ratio silently becoming 0.25. `Mandate.hedge_ratio` is carried for display
only and this module must never multiply by it.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import floor


@dataclass(frozen=True, slots=True)
class LotSpec:
    """The broker's constraints on volume for one symbol."""

    min_lot: float
    max_lot: float
    lot_step: float
    point_value: float          # $ per point per lot (XAUUSD, point 0.01 -> 1.0)
    contract_size: float = 0.0  # units per lot; 100 oz for gold


@dataclass(frozen=True, slots=True)
class Sizing:
    """Either `lots` is set, or `refusal` explains why nothing should be placed.

    A refusal is a normal outcome, not an error. Plan 11 requires the hedge to
    refuse rather than guess whenever it cannot size honestly -- and to say so
    loudly, because an unhedged prop trade is a real exposure the operator needs
    to know about.
    """

    lots: float = 0.0
    refusal: str = ""
    raw_lots: float = 0.0        # before rounding and caps, for the dashboard
    hedge_per_trade: float = 0.0  # the dollar target this came from
    method: str = ""             # "lot_proportional" | "stop_distance"

    @property
    def ok(self) -> bool:
        return not self.refusal and self.lots > 0.0


def lots_from_prop_lots(prop_lots: float, lots_per_prop_lot: float,
                        prop_contract: float | None,
                        hedge_contract: float) -> float:
    """The mirror in LOTS, which needs no stop distance at all.

        prop loss   = prop_lots  x C_prop  x d
        hedge gain  = hedge_lots x C_hedge x d
        want          hedge gain = K x (prop loss / starting_balance x 100)

        => hedge_lots = prop_lots x (K x 100 / starting_balance) x C_prop/C_hedge

    **The price move `d` cancels.** So does the stop, the point size and the
    symbol's digits. `lots_per_prop_lot` is the bracketed term, computed once by
    the control host where K is frozen.

    This is not a workaround for a missing stop, it is the more correct formula.
    The stop-distance version multiplies K by the mandate's NOMINAL risk% and so
    assumes every prop trade is sized to exactly that: risk 1% instead of 3.33%
    and it over-hedges by 3.3x -- which would make a blow-up pay out MORE than
    the sunk cost and turn failure into profit, the invariant the model rests on.

    It is also path-independent: summed over any number of trades at any sizes,
    total hedge gain = K x (total prop loss %), so a full max-loss returns the
    sunk cost however the account got there.
    """
    scale = 1.0
    if prop_contract and hedge_contract and prop_contract > 0 and hedge_contract > 0:
        scale = prop_contract / hedge_contract
    return prop_lots * lots_per_prop_lot * scale


def size_hedge(
    *,
    k_per_percent: float,
    stop_distance_points: float,
    spec: LotSpec,
    max_hedge_lots: float,
    prop_lots: float = 0.0,
    lots_per_prop_lot: float = 0.0,
    prop_contract_size: float | None = None,
    already_open_lots: float = 0.0,
) -> Sizing:
    # K hits zero once payouts have retired everything sunk into the lineage.
    # That is the model working, not a fault: there is nothing left to recover,
    # so the hedge stops trading. Self-limiting by construction.
    if k_per_percent <= 0.0:
        return Sizing(refusal="K is zero - nothing left to recover, hedge is off")

    if spec.point_value <= 0.0:
        return Sizing(refusal=f"point_value is {spec.point_value} - symbol spec not loaded")

    # **THE ONLY WAY TO SIZE A HEDGE.** There used to be a fallback here for a
    # mandate issued before the control host shipped `lots_per_prop_lot`: take
    # the mandate's NOMINAL risk per trade, multiply by K for a dollar target,
    # and divide by the stop. It assumed every prop trade was sized to exactly
    # that nominal figure -- and the trader sizes each trade on its own merits,
    # anywhere from 1% to 4.5%. A 1% trade hedged against a 3.33% nominal
    # over-hedges by 3.3x, which makes a blow-up pay out MORE than the sunk
    # cost and turns failing the challenge into a profit: the one invariant
    # this model rests on, broken by a path that could not know it was wrong.
    #
    # There is no nominal risk any more -- see the control host's
    # `StageParams` -- so the assumption has nothing left to stand on and the
    # branch is gone. Lot-proportional needs no stop, no point size and no
    # risk: the price move cancels. Without the factor, REFUSE.
    if not (lots_per_prop_lot > 0.0 and prop_lots > 0.0):
        return Sizing(
            refusal=("no lots_per_prop_lot on this mandate (or no prop volume) "
                     "- a hedge cannot be sized from a nominal risk the trader "
                     "does not trade to"),
            method="lot_proportional")
    method = "lot_proportional"
    raw = lots_from_prop_lots(prop_lots, lots_per_prop_lot,
                              prop_contract_size, spec.contract_size)
    # For the dashboard only: what this returns if the prop trade runs to
    # its stop. Zero when there is no stop, which is honest -- without one
    # there is no single number the hedge "should" return.
    target = raw * stop_distance_points * spec.point_value

    # Round DOWN to the broker's step. Down rather than nearest: rounding up
    # over-hedges, and an over-hedged failure pays out more than the sunk cost,
    # which turns blowing up into a profit and breaks the invariant the whole
    # model rests on (see the -13.31% bug in the simulator's history).
    stepped = floor(raw / spec.lot_step) * spec.lot_step if spec.lot_step > 0 else raw
    stepped = round(stepped, 8)

    if stepped < spec.min_lot:
        # Too small to place. Refuse rather than round up to min_lot, which would
        # over-hedge by an unbounded factor on a wide stop.
        return Sizing(
            refusal=(f"sized {raw:.4f} lots, below broker minimum {spec.min_lot} "
                     f"- hedge too small to place"),
            raw_lots=raw,
            hedge_per_trade=target,
            method=method,
        )

    # **THE CEILING IS ON THE WHOLE BOOK, NOT ON ONE TRADE.**
    #
    # `max_hedge_lots` was applied per trade and nothing summed the hedges.
    # Three concurrent prop positions produced three independent hedges, each
    # measured against the same 6.00 ceiling, with no limit at all on the
    # total -- so the number the system treats as its safety limit permitted
    # 18 lots. At today's factor, a trader running three 5-lot positions is
    # 3 lots of gold: $300 of P&L per $1.00 of gold, against a float of about
    # $1,360. A $4.50 move liquidates it, and today's own prop entries span
    # $54.54 in a single session.
    #
    # `already_open_lots` is what the hedge broker is holding for this agent
    # right now, so the room left is the ceiling minus that. A refusal names
    # both figures, because "over ceiling 6.00" on a 0.35-lot hedge reads as
    # a bug until you know what else is open.
    ceiling = min(spec.max_lot, max_hedge_lots) if max_hedge_lots > 0 else spec.max_lot
    room = ceiling - max(0.0, float(already_open_lots))
    if stepped > room:
        # Hard refusal, not a clamp. A clamp would place a position that does NOT
        # cover the sunk cost while reporting success; the operator would believe
        # they were hedged. Measured peak in backtest was 5.00 lots, so hitting
        # this means something is wrong upstream, not that the market moved.
        held = (f" with {float(already_open_lots):.2f} already open"
                if already_open_lots else "")
        return Sizing(
            refusal=(f"sized {stepped:.2f} lots, over ceiling {ceiling:.2f}"
                     f"{held} - {room:.2f} lots of room left, refusing "
                     f"rather than under-hedging silently"),
            raw_lots=raw,
            hedge_per_trade=target,
            method=method,
        )

    return Sizing(lots=stepped, raw_lots=raw, hedge_per_trade=target,
                  method=method)


def basis_points(prop_entry: float, hedge_entry: float, point: float) -> float:
    """Entry basis in points. Unsigned -- direction is not the question.

    This is the number that says whether the hedge is working (plan 6.3). On a
    median $3.15 stop, 30 points (~$0.30) is already ~10% of the hedge's value.
    """
    if point <= 0.0:
        return 0.0
    return abs(prop_entry - hedge_entry) / point


def mirrored_order_type(order_type: "OrderType") -> "OrderType":
    """LIMIT <-> STOP. Inverting the side is NOT enough.

    A pending order's type and side together decide which DIRECTION price must
    move to reach it. Flip only the side and the mirror waits for the opposite
    move, so it fills at the wrong moment or never fills at all -- which destroys
    the zero-entry-basis property that mirroring pendings exists for:

        prop BUY  LIMIT @P  fills when price FALLS to P
        hedge SELL LIMIT @P  would fill when price RISES to P     <- wrong
        hedge SELL STOP  @P  fills when price FALLS to P           <- right

    The full table, every one preserving "same price, same direction, opposite
    side":

        BUY  LIMIT  -> SELL STOP
        SELL LIMIT  -> BUY  STOP
        BUY  STOP   -> SELL LIMIT
        SELL STOP   -> BUY  LIMIT

    Caught by the end-to-end rig: the mirrored pending rested and never
    triggered, which in production would have looked like an unhedged trade for
    no visible reason.
    """
    from .events import OrderType as _OT
    if order_type is _OT.LIMIT:
        return _OT.STOP
    if order_type is _OT.STOP:
        return _OT.LIMIT
    return order_type          # MARKET and STOP_LIMIT pass through unchanged


def mirrored_brackets(
    *, prop_sl: float | None, prop_tp: float | None
) -> tuple[float | None, float | None]:
    """The hedge's SL and TP: the prop trade's brackets, swapped.

        prop:   LONG  entry 2650.00   SL 2646.85   TP 2657.56
        hedge:  SHORT entry 2650.00   SL 2657.56   TP 2646.85

    Both close at the same price at the same moment, with no live link needed.
    This is plan 6.5, and it is what makes an external Python process and
    arbitrary hosting safe rather than merely possible: if the prop role dies
    mid-trade the hedge is not an orphan waiting on a dead-man timer, it
    self-terminates exactly where the prop trade would have.

    Returns `(hedge_sl, hedge_tp)`. A missing prop TP yields no hedge SL, which
    means the hedge has no cap on the losing side -- the caller must treat that
    as the risk it is.
    """
    return prop_tp, prop_sl
