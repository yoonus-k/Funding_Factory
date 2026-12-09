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
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # the annotation below names it; nothing imports it at runtime
    from prop_hedge.core.events import OrderType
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
    #: The fraction of a lot this trade could not place, to be carried to the
    #: next one. See `size_hedge`. The CALLER owns this between trades; it is
    #: returned rather than stored so sizing stays a pure function.
    carry_out: float = 0.0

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
    carry: float = 0.0,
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

    # **THE INVARIANT IS THE STAGE TOTAL, NOT THE INDIVIDUAL PAIR, and reading
    # it as the pair cost 74% of a blown lineage.**
    #
    # This used to `floor` to the broker's step, on the argument that rounding
    # up over-hedges and an over-hedged failure pays out more than the sunk
    # cost -- which would make failing the challenge profitable. The argument
    # is right. Flooring is not the way to honour it, because flooring is not a
    # safety margin, it is a SYSTEMATIC LOSS taken on every single trade.
    #
    # Measured, account 1, 17 Nov 2026. `lots_per_prop_lot` was 0.0622 and the
    # step is 0.01, so one step is 16% of a typical hedge and flooring gives up
    # half of that on average:
    #
    #     prop 1.24 -> wanted 0.077162 -> placed 0.07   ( -9.3% )
    #     prop 1.51 -> wanted 0.093964 -> placed 0.09   ( -4.2% )
    #     prop 1.00 -> wanted 0.062228 -> placed 0.06   ( -3.6% )
    #     prop 1.96 -> wanted 0.121966 -> placed 0.12   ( -1.6% )
    #     prop 0.78 -> wanted 0.048538 -> placed 0.04   (-17.6% )
    #
    # The stage promised 617.79 and returned 562.18. Of that 55.61 shortfall,
    # 41.27 was this rounding -- against 9.17 of basis and spread and 2.66 of
    # commission. The lineage settled at -37.82 where the model promises ~0.
    #
    # So carry the remainder. `carry` is what the last trade could not place;
    # it is added here and what this trade cannot place is returned in
    # `carry_out`. Rounding to NEAREST then keeps the running total within half
    # a step of exact at every moment, instead of drifting a full step further
    # under on every trade. Same five trades, same prices: 564.84 -> 619.13,
    # and the lineage settles at +16.47 instead of -37.82.
    #
    # The over-hedge invariant survives, bounded rather than assumed: `carry`
    # is the signed gap between what the stage should have placed and what it
    # did, so round-to-nearest holds it in [-step/2, +step/2] FOR THE WHOLE
    # STAGE. The most the hedge can ever be over is half a step -- 0.005 lots,
    # about $12 on a full max-loss move, inside the friction allowance that
    # grosses K up anyway -- against a guaranteed 8% under-hedge before. It is
    # strictly safer in the worst case too: flooring is under by up to a full
    # step PER TRADE, with nothing bounding the sum.
    step = spec.lot_step if spec.lot_step > 0 else 0.0
    want = raw + float(carry)
    if step > 0:
        # floor(x + 0.5) rather than round(): Python rounds halves to EVEN, so
        # 0.025 -> 0.02 and 0.035 -> 0.04 off the same step. A bias that
        # depends on which step you land on is not one anybody can reason about.
        stepped = floor(want / step + 0.5) * step
    else:
        stepped = want
    stepped = round(stepped, 8)
    carry_out = round(want - stepped, 8)

    if stepped < spec.min_lot:
        # Too small to place. Refuse rather than round up to min_lot, which
        # would over-hedge by an unbounded factor on a wide stop.
        #
        # **THE WHOLE INTENDED SIZE IS CARRIED, not the residual**, because
        # nothing was placed: the next trade in this stage inherits it and the
        # stage total still lands where K promised. Clamped to one step so this
        # can only ever hold rounding dust -- a trade refused for being too
        # small is still a naked prop trade and is still reported as one, and
        # the carry must not become a quiet IOU for real exposure.
        return Sizing(
            refusal=(f"sized {want:.4f} lots, below broker minimum "
                     f"{spec.min_lot} - hedge too small to place"),
            raw_lots=raw,
            hedge_per_trade=target,
            method=method,
            carry_out=_clamp(want, step),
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
            # **THE CARRY IS LEFT EXACTLY AS IT CAME IN.** A ceiling refusal is
            # a whole trade going unhedged, not a rounding remainder, and
            # feeding it forward would hand the next trade a lot or more of
            # extra size -- which would very likely hit the same ceiling, and
            # compound. This carry exists for sub-step dust and nothing else.
            carry_out=float(carry),
        )

    return Sizing(lots=stepped, raw_lots=raw, hedge_per_trade=target,
                  method=method, carry_out=carry_out)


def _clamp(value: float, step: float) -> float:
    """Hold the carry to one lot step, whatever happened upstream.

    The belt to the braces above: every path that writes a carry reasons about
    why it is small, and this makes a mistake in that reasoning cost at most
    one step instead of growing without limit across a stage.
    """
    if step <= 0:
        return 0.0
    return round(max(-step, min(step, value)), 8)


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
    from prop_hedge.core.events import OrderType as _OT
    if order_type is _OT.LIMIT:
        return _OT.STOP
    if order_type is _OT.STOP:
        return _OT.LIMIT
    return order_type          # MARKET and STOP_LIMIT pass through unchanged


def mirrored_brackets(
    *, prop_sl: float | None, prop_tp: float | None,
    prop_is_long: bool = True, buffer_pct: float = 0.0,
    push: float = 0.0,
) -> tuple[float | None, float | None]:
    r"""The hedge's SL and TP: the prop trade's brackets, swapped and widened.

        prop:   LONG  entry 2650.00   SL 2646.85   TP 2657.56
        hedge:  SHORT entry 2650.00   SL 2657.56+b TP 2646.85+b

    Both of the mirror's brackets move the SAME way -- see the note on the
    arithmetic below. First to take profit, last to take a loss.

    **THEY DO NOT CLOSE AT THE SAME MOMENT, AND THIS DOCSTRING USED TO SAY
    THEY DID.** The two brackets sit at the same number but they trigger on
    OPPOSITE SIDES OF THE SPREAD:

        prop TP   closes a LONG  -> sells at the BID -> fires when bid >= T
        hedge SL  closes a SHORT -> buys  at the ASK -> fires when ask >= T

    and `ask = bid + spread`, so the hedge's stop is reached a whole spread
    earlier. Every time. Add the gap between two brokers' quotes and it is
    worse: on 18 Nov 2026 pair 294839030/396893456 had both brackets at
    3789.41, the hedge stopped out first, and the prop reached its target two
    minutes later. The hedge paid 313.87 for a win the prop had not booked yet.

    The version of that race which had not happened yet is the one that
    matters: the hedge stops out, the prop never quite reaches its target,
    price reverses and the prop stops out too. **Both legs lose.** On that
    same pair it would have been -313.87 on the hedge and -3,393 on the prop,
    with the cover already spent.

    So the mirror's brackets are pushed `buffer_pct` percent of price BEYOND
    the prop's, in the direction that makes each one fire LATER. The hedge can
    then no longer be closed by the broker before the agent has seen the prop
    leg close.

    **This does not weaken the dead-man argument, it re-states it.** The
    brackets were never meant to be the exit -- `_on_prop_closed` is -- they
    are what unwinds the position if this process dies mid-trade. They still
    do, `buffer_pct` of price further out: on 0.13 lots of gold at 0.02% that
    is about $10, against the $3,700 the race above costs.

    Returns `(hedge_sl, hedge_tp)`. A missing prop TP yields no hedge SL, which
    means the hedge has no cap on the losing side -- the caller must treat that
    as the risk it is.
    """
    # **BOTH BRACKETS SHIFT THE SAME WAY, and the first version of this moved
    # them in opposite directions.**
    #
    # The intuition "push each bracket further out" is wrong on the
    # take-profit side, and dangerously so. Pushing the hedge's TP further
    # from its entry keeps the mirror OPEN LONGER after the prop leg has
    # stopped out -- and with `hedge_closes_with_prop` off, a mirror still
    # open is a mirror that can give its whole gain back:
    #
    #     prop LONG, price falls           prop SL   3749.48   fires FIRST
    #                                      hedge TP  3748.73   below it
    #
    #     -> prop stops out, the hedge is left open and deep in profit with
    #        its stop 40 points away. Price reverses, the hedge runs all the
    #        way up to it, and BOTH LEGS LOSE -- which is the exact race this
    #        buffer was added to prevent, re-created on the other side.
    #
    # What the hedge actually needs is to be FIRST TO TAKE PROFIT and LAST TO
    # TAKE A LOSS. Both of those are the same direction of travel, so both
    # brackets move together: up when the prop is long, down when it is short.
    #
    #     prop LONG                        hedge SHORT
    #       TP 3789.41                       SL 3790.17   (+b) fires LATER
    #       SL 3749.48                       TP 3750.23   (+b) fires SOONER
    #
    # Now a falling market hits the hedge's target before the prop's stop, so
    # the gain is banked by the BROKER -- no agent required, which is the
    # whole point of a bracket -- and a rising one hits the prop's target
    # before the hedge's stop, so the mirror survives to reverse if it can.
    # There is no sequence of prices that stops out both legs.
    #
    # It is not free: the hedge gives up `b` of its gain on a prop loss and
    # takes `b` more on a prop win, every trade, rather than only in the race.
    # That is the premium for never meeting the race at all, and the friction
    # model measures it like any other cost.
    #
    # `push` is the same thing in PRICE, measured from the hedge symbol's own
    # spread (`HedgeRole.bracket_push`). The percent is its floor: each
    # bracket moves by whichever is larger at that bracket's price.
    out = max(0.0, float(buffer_pct)) / 100.0
    push = max(0.0, float(push or 0.0))
    way = 1.0 if prop_is_long else -1.0

    def moved(px):
        if px is None:
            return None
        return px + way * max(px * out, push)

    return moved(prop_tp), moved(prop_sl)
