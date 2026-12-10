"""THE HEDGE LEDGER: what the sunk cost is, what K is, and what the agent may do.

The brain of the Funding Factory. The agent applies K; this module decides it.
That split is the one rule that keeps three implementations of the same arithmetic
honest -- the MQL5 simulator is the oracle, this is the live ledger, and
`prop_hedge/sizing.py` on the agent is one formula with no opinions.
`checks/hedgeparity.py` asserts the first two agree step for step.

THE MODEL, in four lines (Desktop\\Prop_hedge.xlsx rows 9-12)
------------------------------------------------------------
    Hedge/%     K = cumulative sunk cost / MLL%
    Hedge/Trade = K x risk%
    PASS cost   = K x Target%        premium paid when a stage is WON
    FAIL gain   = K x MLL%      ==   the sunk cost, exactly

That last identity is the whole point: size the hedge so losing the account's full
max-loss returns precisely what has been sunk into it, and a blow-up costs $0 net.

K IS FROZEN PER STAGE
---------------------
It is computed once, on a genuine stage change, from the deterministic ledger
(fee + previous stages' realised hedge cost - payouts). It must NEVER be
re-derived from the hedge's own realised P&L mid-stage: doing that makes the hedge
re-size upward to chase losses it just took, which compounded ~1.31x per cycle in
the first build and produced a -$76,717 "insurance cost". The frozen rule is also
what lets the agent cache a mandate and keep the control host off the critical
path -- there is nothing to recompute between trades.

COST-AWARE DENOMINATOR
----------------------
The hedge must cover the sunk cost AND pay its own spread/slippage/commission, so
the distance it earns over is the max-loss distance LESS the friction taken out of
it:

    K x MLL% - Lambda x K = sunk    =>    K = sunk / (MLL% - Lambda)

`Lambda = T_fail x lambda x risk%`, both terms measured live. Lambda is clamped to
half of MLL% so K can at most double -- the numeric fence around the runaway above.
With zero execution costs Lambda is 0 and K collapses to the workbook's own
sunk/MLL% exactly.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from tradesync.live import schema

# Agent-side settings travel on the mandate so there is ONE place to change them.
POLICY_DEFAULTS: dict[str, float | bool | str] = {
    # FULL COVER: a blow-up returns what was sunk. The operator's decision,
    # 3 Dec 2026. It was 0.50, the measured balance point between cost and
    # ruin risk at a 30.4% pass rate; see the plan, section 9, before
    # arguing with either number.
    "hedge_ratio": 1.0,
    "cost_aware_sizing": True,
    "include_basis_in_lambda": True,
    "friction_alpha": 0.20,
    # Do NOT raise. This is the fence around the runaway-K failure mode.
    "max_friction_share": 0.50,
    "mandate_ttl_seconds": 900.0,
    "mandate_refresh_seconds": 60.0,
    # **THE ALARM, SET OFF THE BODY OF THE MEASURED DISTRIBUTION.**
    # 88 pairs: median 160, p75 160, p90 325, max 693. 15% are over 300 and
    # 3.4% over 500. An alarm at 300 fires on one fill in seven, on an account
    # whose hedge is demonstrably earning its keep -- that is background
    # noise, and noise is how the one alert that matters gets muted.
    #
    # 500 points is $0.50, about a sixth of a median stop. See schema V34.
    "basis_alert_points": 500.0,
    # **WHAT THE FLOAT IS KEPT AT.** Fourteen of the fifteen withdrawals in
    # the live ledger take the book to exactly 3,000.00 -- a real house rule,
    # visible in the data and written down nowhere, so every dialog about
    # moving money had to be read without it. It is not a limit and nothing
    # refuses on it: it is the sentence that makes a wrong direction obvious
    # before the button is pressed, and the figure `transfer_offer` checks a
    # suggested transfer against.
    "hedge_float_target": 3000.0,
    # **HOW CLOSE TO THE FAIL LINE COUNTS AS DEAD**, in points of the
    # starting balance. The Factory card turns red and the BLOWN button
    # lights up at `max_loss% - this`: on a 100,000 account failing at 9%,
    # 0.25 means the line is 91,000 and anything at or below 91,250 is
    # called. A lineage does not recover the last quarter point in practice
    # and waiting for the exact figure means the card never fires -- but it
    # is a POINTER, not an action: nothing closes, and the operator still
    # presses the button. Raise it to be told earlier, lower it to be told
    # only at the line.
    "lineage_dead_margin_pct": 0.25,
    "max_hedge_lots": 100.0,
    "deadman_seconds": 1800.0,
    "mirror_brackets": True,
    # **HOW FAR BEYOND THE PROP'S BRACKETS THE MIRROR'S SIT**, in percent of
    # price. Mirrored at the SAME prices they fire on opposite sides of the
    # spread -- a prop long takes profit at the bid, its mirror short stops out
    # at the ask -- so the hedge's stop is always reached first. See the v42
    # migration for the pair that demonstrated it.
    "mirror_bracket_buffer_pct": 0.01,
    # **THE PUSH, IN THE HEDGE SYMBOL'S OWN SPREADS.** The race is one spread
    # wide (the legs fire on opposite sides of it) plus the brokers' quote
    # gap, so 2.0 is one spread for the race and one for the gap -- on any
    # symbol, with nothing to tune per instrument. The percent above is the
    # floor. 0 turns this off and the percent alone applies.
    "mirror_bracket_spreads": 2.0,
    # Whether the mirror is unwound with the prop leg or left on its own
    # brackets. Off: a mirror that is not unwound can still reach its
    # take-profit if price turns back, and the loss if it does not is already
    # bounded by the stop. The operator's decision.
    "hedge_closes_with_prop": False,
    # At or below this many PROP lots a trade is a DAY-COUNT trade: placed to
    # satisfy a minimum-trading-days rule, too small to hedge and too small to
    # matter. Tagged and recorded, never hedged, never alerted.
    "token_trade_max_lots": 0.02,
    # How far above BREAK-EVEN to aim a funded payout, in points of the
    # starting balance. The number it buys is the lineage's own edge per
    # point -- see `payout_plan` -- so the same buffer is worth less on a
    # lineage that cost more to get here, which is the honest behaviour.
    "payout_buffer_pct": 1.0,
    # Which calendar rows the HEDGE news window treats as a leverage risk.
    # JSON lists, so the dashboard can offer them as checkboxes.
    "hedge_news_impacts": '["high"]',
    "hedge_news_instruments": '["USD + US Indices + XAUUSD + DXY"]',
    "require_confirm": False,
    "execute": True,
    "on_basis_blowout": "alert",      # alert | close_both
    "symbol_map": "",                 # "XAUUSD:XAUUSDm"
    # THERE IS NO N. It used to live here -- a trades-to-fail divisor per
    # stage, from which risk% = MLL%/N and RR = Target%/risk% were derived --
    # and it was a fiction. The trader sizes each trade as the setup deserves,
    # anywhere from 1% to 4.5%, so "how many trades will this stage take" has
    # no answer that can be typed into a form. The three numbers were set to
    # 3/3/5 and the live ladder was 4% then 5%: the Factory card advertised
    # "risk 3.00% per trade, hedge 215.10 per trade" on an account whose next
    # trade was worth 286.80 of cover.
    #
    # Nothing is lost, because K never depended on it:
    #
    #     K = sunk / (MLL% - friction allowance)
    #
    # The MLL is the firm's, the sunk cost is the ledger's, and the hedge is
    # sized per PERCENTAGE POINT of prop drawdown -- so a 1% trade is covered
    # by 1 x K and a 4.5% one by 4.5 x K, automatically, with nothing to
    # configure. N only ever entered the friction allowance, which is now
    # measured per point as well: see `Friction`.
    # WHERE THE DAILY CARD TURNS AMBER AND RED, as shares of the firm's OWN
    # daily allowance rather than as percentages of the balance. 0.50 and 0.70
    # of a 5% rule are the 2.5% and 3.5% asked for -- and a firm with a 4% rule
    # warns at 2.0 and 2.8 without anyone editing anything. A hardcoded 3.5%
    # is only ever right for one firm, and the firm is the one that sets the
    # line: see `firm.daily_loss_pct`.
    "daily_warn_share": 0.50,
    "daily_danger_share": 0.70,
    # **WHAT THE FLOAT CAN CARRY.** See `capacity_lots` and schema V32:
    # `max_hedge_lots` above is a number somebody typed and nothing compared
    # it with the hedge account's equity. `hedge_capacity_excursion` is the
    # adverse move in dollars of the instrument the whole book must survive,
    # `hedge_capacity_equity_share` is how much of equity it may consume, and
    # the action is `warn` rather than `refuse` because refusing turns a thin
    # float into no insurance at all.
    "hedge_capacity_excursion": 15.0,
    # **THE SAME QUESTION IN A UNIT EVERY INSTRUMENT SHARES.** The dollar
    # excursion above is gold's ($15 of a ~3,800 price, about 0.4%) and a lot
    # is not a unit across instruments: 25 USTEC lots read as 13x over a
    # 1.9-lot gold ceiling. The ceiling is now notional in the hedge account's
    # money against a percent move, which means the same on every symbol.
    "hedge_capacity_excursion_pct": 0.4,
    "hedge_capacity_equity_share": 0.80,
    "hedge_capacity_action": "warn",
    # **THE PHASE 0 GATE: THE PLAN'S ECONOMIC BOUND, IN THE RIGHT UNIT.**
    #
    # `basis_alert_points` above asks "was THIS FILL unusual" of each fill;
    # this asks "is the MEDIAN tight enough for the model's returns to be
    # achievable". Two statistics, two questions -- the readiness block read
    # the alarm's column for both until V33, so the gate was satisfied by
    # anything at all.
    #
    # The plan states the requirement economically and the dashboard spelled
    # it out: "10% of a median $3.15 stop". That is $0.315, which on a
    # 3-decimal symbol is 315 points -- not the literal "30 pts", which is
    # $0.03 and is the same unit error as the hardcoded x100. Measured median:
    # 160 points = $0.16 = 5.1% of the stop, half the requirement.
    #
    # 300 rather than 315: round, and slightly stricter. See schema V34.
    "basis_ready_points": 300.0,

    # **MULTI-HEDGE.** How many lineages may be open at once -- 1 is the
    # rule `open_lineage` used to enforce in an `if`, made a setting.
    #
    # 30 is a ceiling, not a plan: with the allocator enforcing, what
    # actually limits the count is the float.
    "max_lineages": 30,
    # **RETIRED 9 Dec 2026 -- read by nothing that acts.** The allocator
    # monitors and never refuses a purchase or holds an account; the
    # per-trade gate in `fleetroute` decides. Still accepted so a saved
    # policy and an older caller do not fail; `allocation()` reports it.
    "allocator_enforce": True,
    # I10's excursion half, and it ships at 1.0 -- **the span already IS
    # the excursion**.
    #
    # It was 1.5, from the measured 1.45% mean daily adverse move, and
    # that was double-counting. `span` is the whole distance LEFT TO
    # CLIMB and the hedge bleeds as the prop account climbs, so
    # `K x span` is already the most this lineage can cost the float --
    # reached exactly at the target, where the payout is taken and the
    # climb stops. Multiplying the full climb by another 1.5 reserves a
    # journey the account cannot make.
    #
    # And it did it for EVERY lineage at once, which is the
    # all-climb-together case -- while decorrelation is the entire reason
    # a shared float is smaller than the sum of separate ones. Measured
    # against the operator's own simulator: three accounts on a $4,000
    # shared float is $1,333 each, and `K x span` here is $1,200. At 1.5
    # the allocator demanded $5,400 and refused the third lineage,
    # contradicting the thesis the design rests on.
    #
    # Overshoot PAST the target is real and is not this knob's job --
    # `target_buffer_pct` already trims a winner that would cross the
    # line. Raise this only if a measured climb is seen to cost the float
    # more than `K x span`.
    "reservation_excursion": 1.0,

    # **WHO GETS A SIGNAL, AND MAY IT GO** (v54). See `fleetrules` and
    # `docs/plans/multi-hedge/allocator_contract.md` 4.3-4.5.1.
    #
    # `on`: each signal goes to exactly ONE factory account, chosen by
    # `routing` among the flat ones whose next trade fits the free float.
    # `shadow` records that choice and still copies to all; `off` is the old
    # copy-all. ON by default because the operator decided it on 7 Dec --
    # "each signal is copied exactly to one account" -- and copy-all on two
    # lineages is the simulator's worst case.
    "factory_route_mode": "on",
    # One of `fleetrules.ORDERS`. adaptive, decided 7 Dec; every other rule
    # is here too so they can be compared live. tight_at 1 (10 Dec, was 3):
    # at 3 a float has to cover every account's next trade three times over
    # before it counts as comfortable, so on a real float adaptive never left
    # "closest" -- 1 is "cannot cover one round of everyone's next trade".
    "routing": "adaptive",
    "tight_at": 1.0,
    "route_streak": 3,
    # Accounts per signal. 1, decided 7 Dec.
    "route_fanout": 1,
    "float_floor": 0.0,
    # Spread, slippage and commission per trade, % of the stop. The
    # simulator's default until the box measures its own.
    "gate_cost_pct": 2.3,
    "gate_stale_seconds": 120.0,
    # The leverage the gate prices a new hedge's margin at. The broker's
    # ordinary 1:2000; around news it caps gold at 1:200, which the hedge
    # news guard already handles, and free margin carries what is open.
    "gate_leverage": 2000.0,
    # Open trades on one symbol across the factory. Trades of one session go
    # to different accounts on DIFFERENT instruments; two on the same symbol
    # are one correlated bet.
    "max_open_per_symbol": 1,
    "plan_default_rr": 2.0,
    # Dynamic K on a trailing line, decided 7 Dec: trailing products are
    # accepted and K follows the line. **auto** re-strikes only where the
    # firm's line trails -- a static account is never touched, whatever this
    # says -- `shadow` logs what it would do, `off` never re-strikes. `on`
    # is the old spelling of auto and is read as it.
    "restrike_mode": "auto",
    # Buy a challenge only when the float carries its first trade on top of
    # every open one (contract 4.6). Off by default: the simulator measured
    # it changes nothing under adaptive routing.
    "admit_next_trade": False,
    "symbol_contracts": "",
}

# Stage ordering, and the firm columns each stage reads its numbers from.
#: The ladder, from `schema` -- see the note there on why adding a
#: word is not the same as supporting a different phase COUNT.
STAGES = schema.PHASES


#  `db.now()` is naive UTC and byte-compatible with every timestamp already on
#  disk -- see its docstring. An offset-aware stamp here made `fleet.node_status`
#  raise on the subtraction, so the Factory tab could not render at all.
from tradesync.live.copier import fleet
from tradesync.live.db import now


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Stage parameters
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class StageParams:
    """What the FIRM says about one stage. Two numbers, both of them its own.

    Everything is in PERCENTAGE POINTS (8.0 means 8%), matching how `firm` stores
    them and how the workbook and the agent talk. `*_pct` properties give the
    fraction where one is genuinely wanted.

    THERE IS NO RISK PER TRADE HERE, and there used to be: `risk = MLL / N`,
    with `rr = target / risk` beside it, from a trades-to-fail count typed into
    the policy form. The trader sizes each trade on its own merits -- 1% to
    4.5%, whatever the setup is worth -- so the divisor described a plan nobody
    was following, and everything derived from it was decoration at best and
    misleading at worst.

    K is per PERCENTAGE POINT of prop drawdown, so the cover for a trade
    follows that trade's own size with nothing to configure. See
    `DEFAULT_POLICY`.
    """

    stage: str
    target_points: float       # 8.0 for 8%
    mll_points: float          # 10.0 -- this stage's own fail line
    split_pct: float           # 0.80, a fraction
    payout_eligible: bool

    @property
    def target_pct(self) -> float:
        return self.target_points / 100.0

    @property
    def max_loss_pct(self) -> float:
        return self.mll_points / 100.0


def firm_phase_next(firm, stage: str) -> str | None:
    """What a pass moves an account on to, FOR THIS FIRM.

    **The phase count is a property of the firm, not of the system.**
    `schema.PHASE_NEXT` is the vocabulary's default chain -- eval1 ->
    eval2 -> funded -- and it is right for every two-step firm. A ONE-step
    firm has no second evaluation, which it says by leaving
    `eval_p2_target_pct` empty, and its chain is eval1 -> funded.

    Read here rather than branched on at each call site, because the
    audit that named this gap also named the cost of the shortcut: a
    phantom eval2 with a zero target passes instantly, `start_stage`
    re-strikes K at every stage boundary (I5), and the lineage therefore
    re-strikes K twice on a sunk cost that includes a stage which never
    traded. The journey draws an empty panel for it and `effectiveness`
    books a free pass into the rate the whole economic argument rests on.

    `None` means the stage has no successor -- a funded account takes a
    payout, which is a different act.
    """
    nxt = schema.PHASE_NEXT.get(stage)
    if nxt != "eval2":
        return nxt
    try:
        p2 = firm["eval_p2_target_pct"]
    except (IndexError, KeyError, TypeError):
        p2 = None
    # 0 counts as absent as well as NULL: a second evaluation you can
    # clear without making a dollar is not a second evaluation.
    return "eval2" if p2 not in (None, "", 0, 0.0) else "funded"


def firm_phases(firm) -> tuple[str, ...]:
    """The ladder this firm actually runs, in order."""
    out, stage = [], schema.PHASES[0]
    while stage:
        out.append(stage)
        stage = firm_phase_next(firm, stage)
    return tuple(out)


def stage_params(conn, firm, stage: str) -> StageParams:
    """Read a stage's numbers off the firm row.

    `firm` stores percentages as WHOLE NUMBERS (`eval_fail_pct = 10.0` is 10%),
    and under names that describe an evaluation ladder rather than a workbook:

        eval1  target eval_p1_target_pct   max loss eval_fail_pct
        eval2  target eval_p2_target_pct   max loss eval2_fail_pct
        funded target funded_lock_pct      max loss funded_fail_pct

    **EACH PHASE HAS ITS OWN FAIL LINE.** Phase 2 used to read phase 1's
    column, which is right for a firm that publishes one drawdown for the whole
    evaluation and wrong the moment it does not -- and there was no way to say
    so. `fleet.fail_pct` is the one definition, and it falls back to the phase 1
    column when phase 2 has none on file, so a firm row written before this
    behaves exactly as it did.

    `funded_lock_pct` is how much profit is accumulated before a payout is taken,
    which is exactly what the simulator calls the funded target.
    """
    if stage == "eval1":
        target = "eval_p1_target_pct"
    elif stage == "eval2":
        target = "eval_p2_target_pct"
    elif stage == "funded":
        target = "funded_lock_pct"
    else:
        raise ValueError(f"unknown stage {stage!r}")

    mll = fleet.fail_pct(firm, stage)
    return StageParams(
        stage=stage,
        target_points=float(_col(firm, target, 8.0)),
        mll_points=float(10.0 if mll is None else mll),
        split_pct=float(_col(firm, "funded_profit_split_pct", 80.0)) / 100.0,
        payout_eligible=(stage == "funded"),
    )


def _col(row, name: str, default):
    try:
        v = row[name]
    except (IndexError, KeyError, TypeError):
        return default
    return default if v is None else v


# ---------------------------------------------------------------------------
# Friction estimator
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class Friction:
    """What the hedge's own costs take out of a stage, as a FRACTION OF THE MOVE.

    Every term here is now in one unit: **cost per percentage point of prop
    drawdown covered**. That is the unit the allowance has to be in, because
    the allowance is subtracted from the MLL:

        K = sunk / (MLL% - allowance)      allowance = phi x MLL%

    so `phi` is a pure fraction and the three estimators below are three ways
    of measuring the same fraction.

      lam        := stage exec cost / (K x MLL%)   -- commission and swap
      lam_basis  := entry basis / stop distance    -- the gap between the fills
      shortfall  := (promised - delivered) / |promised|  -- everything

    **NONE OF THEM COUNTS TRADES ANY MORE.** `lam` used to be measured per
    trade, against `K x risk%` where risk% came from the trades-to-fail
    divisor, and the stage total was rebuilt as `trades x lam x risk%`. Two
    things were wrong with that. The divisor was a configured fiction -- the
    trader risks what the setup is worth -- so the denominator of every sample
    was off by whatever the real trade size was. And `trades x risk%` is, by
    the very definition of the divisor, the MLL: the whole detour computed a
    number it already had. Measuring the stage directly is the same quantity
    with the fiction removed, and it does not care whether the stage took two
    trades or nine.
    """

    lam: float = 0.0
    lam_samples: int = 0
    lam_sum: float = 0.0
    lam_basis: float = 0.0
    basis_samples: int = 0
    # WHAT A SETTLED STAGE ACTUALLY PAID, as a fraction of what K promised it
    # would return. The two lambdas above are a parts list and a parts list is
    # never the whole bill -- see `observe_stage_result`.
    shortfall: float = 0.0
    shortfall_samples: int = 0
    alpha: float = 0.20

    #  Stored fleet-wide in `factory_friction`, NOT on the ledger, because lambda is a property of the
    #  BROKER AND THE STRATEGY -- cost per lot over the stop distance -- and not
    #  of any one account. Keyed per account it reset on every new lineage, so
    #  `lam_samples` was always 0 when `start_stage` asked for an allowance and
    #  cost-aware sizing never engaged at all. The ledger keeps a copy of the two
    #  lambdas for the dashboard; this is the authoritative state.

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "Friction":
        f = cls()
        row = conn.execute(
            "SELECT state FROM factory_friction WHERE id=1").fetchone()
        if row is None or not row["state"]:
            return f
        st = json.loads(row["state"])
        f.lam = float(st.get("lam", 0.0))
        f.lam_basis = float(st.get("lam_basis", 0.0))
        f.lam_samples = int(st.get("lam_samples", 0))
        f.lam_sum = float(st.get("lam_sum", 0.0))
        f.basis_samples = int(st.get("basis_samples", 0))
        f.shortfall = float(st.get("shortfall", 0.0))
        f.shortfall_samples = int(st.get("shortfall_samples", 0))
        # `trades_per_stage` and `stage_samples` may still be in a state
        # written before the trade count left the model. Read and dropped: a
        # key nothing uses is not an error, and refusing to load because of
        # one would stop the factory sizing anything.
        return f

    def save(self, conn: sqlite3.Connection) -> None:
        conn.execute("INSERT INTO factory_friction (id, state, updated_at) "
                     "VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET "
                     "state=excluded.state, updated_at=excluded.updated_at",
                     (self.state_json(), now()))

    def state_json(self) -> str:
        return json.dumps({"lam": self.lam, "lam_basis": self.lam_basis,
                           "lam_samples": self.lam_samples,
                           "lam_sum": self.lam_sum,
                           "basis_samples": self.basis_samples,
                           "shortfall": self.shortfall,
                           "shortfall_samples": self.shortfall_samples})

    # -- observation --------------------------------------------------------
    def observe_stage_cost(self, *, exec_cost: float, k: float,
                           mll_points: float) -> None:
        """What a whole settled stage paid in commission and swap, per point.

        ONE SAMPLE PER STAGE, NOT PER TRADE. A stage is the unit the allowance
        is spent over, and it is the only unit that can be measured without
        asking how many trades it took or how big each was -- both of which
        the old per-trade form had to assume. `K x MLL%` is what the cover
        promises to return if the stage fails, so this is the itemised bill as
        a fraction of that promise, directly comparable with `shortfall`.

        Measured on the live factory, 12-22 Oct 2026: 0.015 to 0.019.
        """
        denom = k * mll_points           # what a failed stage returns, in dollars
        if denom <= 0 or exec_cost <= 0:
            return
        obs = exec_cost / denom
        if not 0.0 < obs < 1.0:
            return                                 # nonsense sample
        self.lam_samples += 1
        self.lam_sum += obs
        self.lam = obs if self.lam_samples == 1 else (
            (1 - self.alpha) * self.lam + self.alpha * obs)

    def observe_basis(self, *, basis_points: float,
                      stop_distance_points: float) -> None:
        """Entry basis is friction too, and the sizing model already absorbs
        friction -- so a market-mode hedge is automatically sized larger to cover
        its own slippage. No new mechanism, just a second term in lambda.

        ALREADY A PURE FRACTION: how much of a trade's stop was given away at
        the entry. Over a stage the stops taken sum to the MLL, whatever the
        individual sizes were, so this scales to the stage by multiplying by
        the MLL and never needed a trade count either.
        """
        if stop_distance_points <= 0 or basis_points < 0:
            return
        obs = basis_points / stop_distance_points
        if obs >= 1.0:
            return
        self.basis_samples += 1
        self.lam_basis = obs if self.basis_samples == 1 else (
            (1 - self.alpha) * self.lam_basis + self.alpha * obs)

    def observe_stage_result(self, *, k: float, mll_points: float,
                             moved_points: float, hedge_pnl: float,
                             exec_cost: float, refusals: int) -> None:
        """What a settled stage actually returned, against what K promised.

        **A PARTS LIST IS NOT THE BILL.** `lam` is commission and swap, read
        off `exec_cost`. `lam_basis` is the gap between the two ENTRY fills,
        read off `basis_points`. Neither knows about the exit, which crosses
        the spread a second time, and neither knows about either leg filling
        away from the quote it was sized against.

        Measured over the first six settled stages of the live factory, 12-16
        Oct 2026: the model allowed 0.23 points of the 9 and the hedge in fact
        paid 0.53. K was therefore ~3% too small on every stage, and it showed
        up as real money -- 3,600.00 of fees against 3,121.12 returned, a 94%
        recovery of an arithmetic that promises exactly 100%.

        So ask the OUTCOME instead. `promised = -moved% x K` is the model's one
        claim, in dollars; `hedge_pnl - exec_cost` is what came back. The gap
        between them is every cost there is, measured whether or not anybody
        could itemise it, as a fraction of what the stage was for.

        Both outcomes count. Friction per point of prop movement does not
        depend on how many trades the movement took -- a trade's friction
        scales with its own size -- so a short winning stage and a long losing
        one measure the same quantity. On a PASS the promise is negative and
        friction makes the hedge lose more than promised, which is why the
        divisor is `abs`.

        A stage with a REFUSAL is not admissible. A prop trade that was never
        hedged moved the balance in the denominator with nothing in the
        numerator, so the ratio is about the refusal and not about friction.
        Live stage 5 is the proof: 1.003 where every neighbour measured 0.95.
        """
        if refusals or k <= 0 or mll_points <= 0:
            return
        promised = -moved_points * k
        # A stage that barely moved is a denominator too small to divide by:
        # a few dollars of spread against a twenty dollar promise reads as 30%
        # friction. A quarter of a full recovery is enough to be a measurement.
        if abs(promised) < max(25.0, k * mll_points * 0.25):
            return
        obs = (promised - (hedge_pnl - exec_cost)) / abs(promised)
        # Favourable slippage is real and must be allowed to pull the estimate
        # DOWN -- clamping it at zero would bias every reading upward -- but a
        # stage that came back 10% better or 50% worse than promised is not
        # telling us about friction, it is telling us something is wrong.
        if not -0.10 <= obs <= 0.50:
            return
        self.shortfall_samples += 1
        self.shortfall = obs if self.shortfall_samples == 1 else (
            (1 - self.alpha) * self.shortfall + self.alpha * obs)

    # -- the number StartStage needs ---------------------------------------
    def lam_total(self, *, include_basis: bool) -> float:
        return self.lam + (self.lam_basis if include_basis else 0.0)

    def per_unit_k(self, p: StageParams, *, cost_aware: bool,
                   include_basis: bool, max_share: float) -> float:
        """Lambda for the stage about to start, in the same units as MLL%.

        TWO ESTIMATES, AND THE LARGER WINS. The parts estimate covers what
        can be itemised -- commission, swap, the entry basis. The measured one
        covers everything, including the exit spread and the slippage that no
        field records -- see `observe_stage_result`. Taking the max means a
        fleet with no stage history still sizes against its known costs, and
        one with history is never sized below what it has actually been
        charged.

        **BOTH ARE FRACTIONS, AND BOTH SCALE BY THE MLL.** The parts estimate
        used to be `trades x lambda x risk%`, where `trades` was a learned
        count falling back to a configured N and `risk%` was `MLL/N`. The
        product of those last two IS the MLL -- that is what the divisor
        meant -- so the detour computed a number it already had, through two
        quantities that no longer exist. One multiplication, same answer: on
        the live fleet the old form gave 0.4388 points of a 9-point MLL and
        this gives 0.4157, both of them under the 0.6318 the outcomes measure.
        """
        if not cost_aware or (self.lam_samples <= 0
                              and self.shortfall_samples <= 0):
            return 0.0
        parts = self.lam_total(include_basis=include_basis) * p.mll_points
        # `shortfall x MLL` is the allowance that makes a full max-loss return
        # the sunk cost exactly: K = sunk/(MLL - a) returns K x MLL x (1 - phi),
        # and setting a = phi x MLL makes that sunk, whatever phi is.
        measured = (max(0.0, self.shortfall) * p.mll_points
                    if self.shortfall_samples else 0.0)
        return min(max(parts, measured), p.mll_points * max_share)


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------

def policy(conn: sqlite3.Connection) -> dict:
    """The current factory policy, defaults filled in. One row, versioned."""
    out = dict(POLICY_DEFAULTS)
    row = conn.execute(
        "SELECT * FROM factory_policy ORDER BY version DESC LIMIT 1").fetchone()
    if row is None:
        return out
    for k in out:
        try:
            v = row[k]
        except (IndexError, KeyError):
            continue
        if v is None:
            continue
        out[k] = bool(v) if isinstance(out[k], bool) else (
            type(out[k])(v) if not isinstance(out[k], str) else v)
    out["version"] = row["version"]
    return out


def capacity_lots(conn: sqlite3.Connection, pol: dict | None = None) -> dict:
    """**HOW MANY HEDGE LOTS THIS FLOAT CAN ACTUALLY CARRY.**

    The whole of audit finding F1, as one number, derived rather than typed.

    `max_hedge_lots` is a policy field. It bounds nothing about the account
    the hedges are held on: on 27 Oct it stood at 6.0 against equity of
    $1,362.48, and six lots of gold is $600 of P&L per $1.00 of gold -- so
    the number the system treats as its SAFETY LIMIT permitted a position
    that $2.27 of gold liquidates. The float's own equity and free margin
    were reported on every heartbeat, stored, and read by nothing.

    The derivation, which is deliberately the crude one:

        lots = equity x share / (excursion x value_per_lot_per_dollar)

    `value_per_lot_per_dollar` is the contract size -- 100 for gold, because
    one lot is 100 ounces and therefore $100 of P&L per $1.00 of price. It is
    taken from the agent's own report of what is open, so it is the hedge
    broker's contract size rather than an assumption made here; with nothing
    open it falls back to 100.0, which is right for the only instrument this
    factory has ever traded and is named in the answer either way.

    Crude on purpose. The precise version is "equity to the broker's stop-out
    level", which depends on what is open, at what margin, under whatever
    leverage rule is in force this second -- a number that moves for reasons
    unrelated to the question. This one answers "how far can the instrument
    go against the whole book before the float is gone", and a figure whose
    job is to make somebody look is better crude and stable.

    Returns the inputs as well as the answer, because a ceiling nobody can
    see the working of is a ceiling nobody trusts.
    """
    pol = policy(conn) if pol is None else pol
    excursion = float(pol.get("hedge_capacity_excursion") or 0.0)
    share = float(pol.get("hedge_capacity_equity_share") or 0.0)
    out = {"lots": 0.0, "excursion": excursion, "share": share,
           "action": str(pol.get("hedge_capacity_action") or "warn"),
           "equity": 0.0, "value_per_dollar": 0.0, "dollars_to_zero": None}

    hb = conn.execute(
        "SELECT facts FROM factory_heartbeat WHERE role='hedge' "
        "ORDER BY last_ping DESC LIMIT 1").fetchone()
    facts = {}
    if hb is not None and hb["facts"]:
        try:
            facts = json.loads(hb["facts"]) or {}
        except (ValueError, TypeError):
            facts = {}
    equity = float(facts.get("equity") or 0.0)
    out["equity"] = equity
    out["dollars_to_zero"] = facts.get("dollars_to_zero")

    # **WHAT IS OPEN, FROM THIS HOST'S OWN LEDGER WHEN THE AGENT HAS NOT SAID.**
    # `open_hedge_lots` is reported by an agent that has been restarted since
    # the aggregate ceiling landed; an older one sends nothing, and reading
    # only `facts` would make the whole check silent in exactly the state it
    # most wants to answer. `hedge_position` is this host's own record of what
    # the agent placed, so it is the honest fallback -- and the agent's figure
    # is preferred when it is there because it is read off the broker.
    open_lots = facts.get("open_hedge_lots")
    if open_lots is None:
        row = conn.execute(
            "SELECT COALESCE(SUM(lots), 0) AS lots FROM hedge_position "
            " WHERE state IN ('pending','open','closing') "
            "   AND hedge_ticket IS NOT NULL").fetchone()
        open_lots = float(row["lots"] or 0.0)
    out["open_lots"] = round(float(open_lots or 0.0), 2)

    # $ of P&L per $1.00 of the instrument, PER LOT. The agent reports the
    # total across what is open; divide back out to get the per-lot figure.
    per_lot = 100.0
    total = float(facts.get("open_value_per_dollar") or 0.0)
    if total > 0 and out["open_lots"] > 0:
        per_lot = total / out["open_lots"]
    out["value_per_dollar"] = round(per_lot, 2)

    if equity > 0 and excursion > 0 and share > 0 and per_lot > 0:
        # Rounded DOWN to the lot step. A capacity ceiling that rounds up is
        # not a ceiling, and 0.01 is the step on every symbol this trades.
        raw = equity * share / (excursion * per_lot)
        out["lots"] = float(int(raw * 100) / 100.0)

    # The universal ceiling: notional (account money) the float carries if
    # every open hedge moves `pct` against it. `open_notional` is the agent's
    # own sum, priced with the broker's tick value -- right in any currency.
    pct = float(pol.get("hedge_capacity_excursion_pct") or 0.0)
    out["excursion_pct"] = pct
    out["notional_ceiling"] = (round(equity * share / (pct / 100.0), 2)
                               if equity > 0 and share > 0 and pct > 0 else 0.0)
    on = facts.get("open_notional")
    out["open_notional"] = None if on is None else round(float(on), 2)
    return out


def symbol_map(pol: dict) -> dict[str, str]:
    raw = str(pol.get("symbol_map") or "")
    out: dict[str, str] = {}
    for part in raw.split(","):
        if ":" in part:
            a, b = part.split(":", 1)
            if a.strip() and b.strip():
                out[a.strip()] = b.strip()
    return out


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

def read_ledger(conn: sqlite3.Connection, account_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM hedge_ledger WHERE account_id=?",
                        (account_id,)).fetchone()


# ---------------------------------------------------------------------------
# Stage history
# ---------------------------------------------------------------------------
# `hedge_ledger` holds the stage that is running; `hedge_stage` holds every stage
# that ever ran. The ledger's accumulators are reset by `start_stage` (correctly
# -- see the table's own comment in schema.py), so without this the journey ends
# at "whatever is happening now".
#
# Nothing here is read back into sizing. These functions copy what start_stage
# has already decided.

def open_stage(conn: sqlite3.Connection,
               account_id: int) -> sqlite3.Row | None:
    """The stage row this attempt is currently inside, if any."""
    return conn.execute(
        "SELECT * FROM hedge_stage WHERE account_id=? AND closed_at IS NULL "
        "ORDER BY seq DESC LIMIT 1", (account_id,)).fetchone()


def _record_stage_start(conn: sqlite3.Connection, account_id: int, stage: str,
                        *, sunk: float, k: float, ratio: float,
                        allowance: float, start_balance: float,
                        entry_balance: float | None = None,
                        cover_points: float | None = None,
                        climb_points: float | None = None) -> None:
    """Open a stage row, or re-freeze the one already open.

    Re-freezing is `edit_lineage` correcting the purchase price: same stage, new
    K. The MEASUREMENTS are deliberately left alone there. The ledger does zero
    its accumulators on that path, but those pairs really happened and
    `hedge_position` still holds every one of them -- erasing the count here
    would make the journey disagree with the rows it is summarising.
    """
    # **THE LOTS RATIO IS OFF THE STARTING BALANCE, NOT THE ENTRY.** It has to
    # match `mandate`, which computes `k * 100 / starting_balance`, and K is
    # per percentage point OF THE STARTING BALANCE whatever the stage happened
    # to open at. The entry balance belongs to `prop_balance_in` and to the
    # spans; it has no business in this line.
    lots = (k * 100.0 / start_balance) if start_balance > 0 else 0.0
    entry = start_balance if entry_balance is None else float(entry_balance)
    row = open_stage(conn, account_id)
    if row is not None and row["stage"] == stage:
        # `prop_balance_in` moves with the entry balance, because they are
        # the same fact under two names and the friction estimator reads the
        # first one. The MEASUREMENTS -- pairs, refusals, hedge_pnl -- are
        # still deliberately left alone: those trades really happened.
        conn.execute("""UPDATE hedge_stage SET sunk_at_entry=?, k_per_percent=?,
                            hedge_ratio=?, friction_allowance=?,
                            lots_per_prop_lot=?, entry_balance=?,
                            prop_balance_in=?, cover_points=?, climb_points=?
                        WHERE stage_id=?""",
                     (sunk, k, ratio, allowance, lots, entry, entry,
                      cover_points, climb_points, row["stage_id"]))
        return
    seq = int(conn.execute(
        "SELECT COALESCE(MAX(seq),0) + 1 AS n FROM hedge_stage "
        "WHERE account_id=?", (account_id,)).fetchone()["n"])
    # WHICH ACCOUNT WILL CARRY IT, known at the start rather than only once the
    # first pair opens. A stage with no pairs yet had a NULL hedge account, so
    # the Hedge tab -- which lists the attempts an account carried -- could not
    # see the attempt that was actually running on it. The pair-level stamp in
    # `factory._apply_event` still COALESCEs over this, so a relogin between
    # here and the first trade is recorded where it matters.
    home = conn.execute(
        "SELECT hedge_account_id FROM hedge_account "
        " ORDER BY status='active' DESC, last_seen DESC LIMIT 1").fetchone()
    # **`prop_balance_in` IS WHERE THE HEDGE STARTED, NOT WHERE THE STAGE
    # NOMINALLY DOES.** `close_stage` feeds the friction estimator
    # `moved_points = (bal_out - bal_in) / start * 100`, and the hedge was only
    # present from the entry balance onward. Opening a stage at 101,500 and
    # recording 100,000 here would hand the estimator 1,500 of movement no
    # hedge ever covered, and `Friction.observe_stage_result` is the thing that
    # learns what hedging actually costs.
    conn.execute("""INSERT INTO hedge_stage (account_id, stage, seq,
                        sunk_at_entry, k_per_percent, hedge_ratio,
                        friction_allowance, lots_per_prop_lot,
                        prop_balance_in, entry_balance, cover_points,
                        climb_points, hedge_account_id, outcome, opened_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'running',?)""",
                 (account_id, stage, seq, sunk, k, ratio, allowance,
                  lots, entry, entry, cover_points, climb_points,
                  home["hedge_account_id"] if home else None, now()))


def bump_stage(conn: sqlite3.Connection, account_id: int, *,
               pairs: int = 0, refusals: int = 0, hedge_pnl: float = 0.0,
               exec_cost: float = 0.0, token_trades: int = 0) -> None:
    """Fold one observation into the open stage row. Silent if none is open.

    `token_trades` is counted APART FROM `refusals`, and the distinction is
    the whole point. A refusal means real exposure went uncovered, which makes
    the stage useless as a friction sample -- see `observe_stage_result`. A
    day-count trade covers one ounce of gold against a 10% max loss and must
    not be allowed to throw the measurement away.
    """
    row = open_stage(conn, account_id)
    if row is None:
        return
    conn.execute("""UPDATE hedge_stage SET pairs = pairs + ?,
                        refusals = refusals + ?, hedge_pnl = hedge_pnl + ?,
                        exec_cost = exec_cost + ?,
                        token_trades = token_trades + ? WHERE stage_id=?""",
                 (pairs, refusals, hedge_pnl, exec_cost, token_trades,
                  row["stage_id"]))


def _spans_for(p: StageParams, start_balance: float,
               entry_balance: float | None) -> tuple[float, float, float]:
    """`(entry, cover_points, climb_points)` -- the two spans K is frozen on.

    In percentage points of the STARTING balance, the unit everything else in
    this module is in:

        cover_points  entry -> the fail line      what a blow-up must return
        climb_points  entry -> the target         what a pass will cost

    **AT THE STARTING BALANCE THEY ARE THE FIRM'S OWN TWO NUMBERS, and they are
    returned as exactly those rather than recomputed.** Not an optimisation --
    a correctness one. `100000 * (1 - 0.09)` is `91000.00000000001` in binary
    floating point, so the arithmetic below would hand back `8.999999999999`
    where the firm says 9, and every K in the system would shift in the
    fifteenth decimal place for no reason. Returning the firm's figures when
    nothing has moved makes "a fresh lineage is unchanged" true by
    construction instead of true to a tolerance.

    Below the starting balance is NOT refused here. This function answers an
    arithmetic question; whether a lineage may open there is a policy question
    and belongs to the caller, which is where it is enforced and where it can
    be explained.
    """
    entry = start_balance if entry_balance is None else float(entry_balance)
    if start_balance <= 0 or abs(entry - start_balance) < 0.005:
        return start_balance if start_balance > 0 else entry, \
            p.mll_points, p.target_points
    fail_price = start_balance * (1.0 - p.max_loss_pct)
    target_price = start_balance * (1.0 + p.target_pct)
    return (entry,
            (entry - fail_price) / start_balance * 100.0,
            (target_price - entry) / start_balance * 100.0)


def quote(conn: sqlite3.Connection, firm, stage: str, *,
          sunk_cost: float, start_balance: float,
          entry_balance: float | None = None) -> dict:
    """What K WOULD be. `start_stage` without the writes.

    **It exists so the dialog that asks for a fee can show what the fee buys,
    off the same arithmetic that will freeze it.** The alternative is a second
    copy of the sizing in JavaScript or in the preview endpoint, and two
    places that compute K is the one thing this module has never allowed:
    `start_stage`'s docstring calls itself THE ONLY PLACE K IS COMPUTED, and
    it still is -- it now calls this.

    Takes a firm row and a starting balance rather than an account, because
    the account does not exist yet when the question is asked.
    """
    p = stage_params(conn, firm, stage)
    pol = policy(conn)
    fr = Friction.load(conn)
    fr.alpha = float(pol["friction_alpha"])

    # Floors at zero: once payouts have returned more than has been sunk there
    # is nothing left to recover, K becomes 0 and the hedge simply stops
    # trading. Self-limiting by construction.
    sunk = max(0.0, float(sunk_cost))
    allowance = fr.per_unit_k(
        p, cost_aware=bool(pol["cost_aware_sizing"]),
        include_basis=bool(pol["include_basis_in_lambda"]),
        max_share=float(pol["max_friction_share"]))
    entry, cover_points, climb_points = _spans_for(p, start_balance,
                                                   entry_balance)

    # **THE FALL THAT IS ACTUALLY LEFT, NOT THE FIRM'S PERCENTAGE.** They are
    # the same number on every path bought fresh, and they stop being the same
    # the moment a stage opens above its starting balance -- and the error
    # runs in the one direction this system must never drift in. Open at
    # 101,500 against a 90,000 fail line with 550 sunk:
    #
    #     K on the firm's 10 points  = 58.51/pt -> a blow-up pays 672.90
    #     K on the 11.5 available    = 50.46/pt -> a blow-up pays 580.00
    #
    # The first makes FAILING THE CHALLENGE PROFITABLE, which `mandate` names
    # as the one direction this must never go. The second returns the sunk
    # cost plus the friction it was grossed up for, which is the whole claim.
    denom = cover_points - allowance
    # Re-assert the floor here too: an under-floored denominator is the shape
    # of the runaway-K bug and must not be reachable from any caller. Re-based
    # on the span actually in use, or a short span would slip under a floor
    # set from a longer one.
    denom = max(denom, cover_points * 0.5)

    ratio = max(0.0, float(pol["hedge_ratio"]))
    k = ratio * sunk / denom if denom > 0 else 0.0
    return {
        "stage": stage, "sunk_cost": sunk, "k_per_percent": k,
        "friction_allowance": allowance, "hedge_ratio": ratio,
        "entry_balance": entry, "starting_balance": start_balance,
        "cover_points": cover_points, "climb_points": climb_points,
        "fail_price": start_balance * (1.0 - p.max_loss_pct),
        "target_price": start_balance * (1.0 + p.target_pct),
        # The whole mirror in one number; see `mandate` for the derivation.
        "lots_per_prop_lot": (k * 100.0 / start_balance)
                             if start_balance > 0 else 0.0,
        # Against the spans actually frozen, not the firm's. These two are
        # what the dialog prints as "if it blows" and "if it passes", and
        # they have to describe THIS lineage.
        "expected_fail_gain": k * cover_points,
        "expected_pass_cost": k * climb_points,
        "lambda_exec": fr.lam, "lambda_basis": fr.lam_basis,
        "friction_state": fr.state_json(),
    }


def start_stage(conn: sqlite3.Connection, account_id: int, stage: str, *,
                sunk_cost: float | None = None,
                entry_balance: float | None = None,
                actor: str = "system", fresh: bool = False) -> dict:
    """Freeze K for a stage. The ONLY place K is computed.

    `sunk_cost` None carries the ledger's current figure forward, which is the
    normal path. Pass it explicitly only when seeding a lineage.

    **`entry_balance` IS THE BALANCE THE STAGE ACTUALLY OPENS AT**, and None
    means the starting balance, which is every path that exists today:
    `advance` resets the books to the stage's own start before calling this,
    and `open_lineage` creates the account at it. It is passed only when a
    lineage begins part-way up -- a Phase 2 account bought already in profit,
    or one moved in from the ladder.

    When it differs, THE SPAN K IS SIZED AGAINST DIFFERS WITH IT. See
    `_spans_for`: K is `sunk / (the fall still available)`, and at the
    starting balance that fall IS the firm's max loss, which is why this has
    been right without the distinction until now.
    """
    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        raise ValueError(f"no such account {account_id}")
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    prev = read_ledger(conn, account_id)
    if sunk_cost is None:
        sunk_cost = float(prev["sunk_cost"]) if prev else 0.0

    start_balance = float(account["starting_balance"] or 0.0)
    # **A RE-FREEZE KEEPS THE STAGE'S REAL OPENING.** `edit_lineage` calls
    # this again on a stage that is already running, to correct the purchase
    # price -- and it passes no entry balance, because it is not changing
    # where the stage began. Defaulting to `starting_balance` there would
    # silently re-size K on a span the stage never had: a lineage opened at
    # 101,500 and then corrected from 550 to 600 would come back with the
    # firm's 10 points instead of its own 11.5, which is the whole bug this
    # column exists to prevent, arriving through the back door.
    if entry_balance is None:
        open_row = open_stage(conn, account_id)
        if open_row is not None and open_row["stage"] == stage:
            held = open_row["entry_balance"]
            if held is not None:
                entry_balance = float(held)
    # ONE SIZING AUTHORITY. `quote` is this function's own arithmetic, lifted
    # out so the purchase dialog can show what a fee buys before it is paid.
    q = quote(conn, firm, stage, sunk_cost=sunk_cost,
              start_balance=start_balance, entry_balance=entry_balance)
    sunk = q["sunk_cost"]
    allowance = q["friction_allowance"]
    ratio = q["hedge_ratio"]
    k = q["k_per_percent"]
    entry = q["entry_balance"]
    cover_points = q["cover_points"]
    climb_points = q["climb_points"]

    version = (int(prev["mandate_version"]) if prev else 0) + 1
    conn.execute("""
        INSERT INTO hedge_ledger (account_id, stage, sunk_cost, k_per_percent,
            friction_allowance, friction_accrued, lambda_exec, lambda_basis,
            friction_state, stage_hedge_pnl, stage_trades, hedge_ratio,
            mandate_version, revoked, cover_points, climb_points, updated_at)
        VALUES (?,?,?,?,?,0,?,?,?,0,0,?,?,0,?,?,?)
        ON CONFLICT(account_id) DO UPDATE SET
            stage=excluded.stage, sunk_cost=excluded.sunk_cost,
            k_per_percent=excluded.k_per_percent,
            friction_allowance=excluded.friction_allowance,
            -- **A RE-FREEZE IS NOT A NEW STAGE, AND THIS RESET COULD NOT
            -- TELL THEM APART.** Zeroing the stage counters is right at a
            -- real boundary: a new stage has accrued nothing yet. It is
            -- wrong for the OTHER caller. `edit_lineage` re-freezes the
            -- SAME stage to correct a mis-typed fee or carried-in, and this
            -- line threw away everything the stage had measured so far.
            --
            -- Measured on this box, 1 Dec 2026. Account 2 was funded and
            -- mid-climb with three settled pairs behind it:
            -- `stage_hedge_pnl` -244.76, `friction_accrued` 0.98. A
            -- carried-in correction of 37.82 -- bookkeeping, not a stage
            -- change -- reset all three to zero. The money was not lost
            -- (`hedge_stage` keeps its own row and still read -244.762) but
            -- the ledger's copy is what the Sunk & cover card reads, so
            -- `recovered_banked` went to 0.00 and the card jumped from
            -- -9.04 net and 98% covered to **+236.70 and 125% covered** --
            -- which is F4's own signature, over-cover, reported on a
            -- lineage that was in fact correctly covered. An edit that
            -- changes no position made the one card the design is checked
            -- against say the thing it exists to detect.
            --
            -- `hedge_ledger.x` is the row as it stands, `excluded.x` the one
            -- proposed, and SQLite evaluates every right-hand side against
            -- the OLD row -- so comparing the two stage names here is the
            -- pre-update stage against the incoming one, which is exactly
            -- the question "is this a boundary or a correction?".
            friction_accrued=CASE WHEN hedge_ledger.stage=excluded.stage
                                  THEN hedge_ledger.friction_accrued ELSE 0 END,
            stage_hedge_pnl=CASE WHEN hedge_ledger.stage=excluded.stage
                                 THEN hedge_ledger.stage_hedge_pnl ELSE 0 END,
            stage_trades=CASE WHEN hedge_ledger.stage=excluded.stage
                              THEN hedge_ledger.stage_trades ELSE 0 END,
            lambda_exec=excluded.lambda_exec,
            lambda_basis=excluded.lambda_basis,
            friction_state=excluded.friction_state,
            hedge_ratio=excluded.hedge_ratio,
            mandate_version=excluded.mandate_version,
            cover_points=excluded.cover_points,
            climb_points=excluded.climb_points,
            revoked=0, updated_at=excluded.updated_at
    """, (account_id, stage, sunk, k, allowance, q["lambda_exec"],
          q["lambda_basis"], q["friction_state"], ratio, version,
          cover_points, climb_points, now()))

    # **WHERE A TRAILING LINE STARTS** (v54). Reset at a real boundary --
    # a new stage, or `fresh` (a new funded cycle after a payout that did not
    # clear what is owed) -- and left alone on a re-freeze, which corrects a
    # fee and must not throw away how far the line has already moved.
    if prev is None or prev["stage"] != stage or fresh:
        p_now = stage_params(conn, firm, stage)
        mll_amt = start_balance * p_now.mll_points / 100.0
        entry_now = float(entry if entry else start_balance)
        conn.execute(
            "UPDATE hedge_ledger SET dd_kind=?, dd_peak=?, dd_line=?, "
            "       restrike_pending=0, restrikes=0, last_eod_day=?, "
            "       last_restrike_at=NULL WHERE account_id=?",
            (dd_kind(firm, stage), entry_now, entry_now - mll_amt,
             fleet.trading_day(now(), _col(firm, "daily_reset_hour_utc", 0)),
             account_id))

    # The journey's row for this stage, from the numbers just decided. Here
    # rather than in the callers because this is the one function that knows
    # them, and a wrapper that recomputed K would be a second sizing authority.
    _record_stage_start(conn, account_id, stage, sunk=sunk, k=k, ratio=ratio,
                        allowance=allowance, start_balance=start_balance,
                        entry_balance=entry, cover_points=cover_points,
                        climb_points=climb_points)

    return {"account_id": account_id, "stage": stage, "sunk_cost": sunk,
            "k_per_percent": k, "friction_allowance": allowance,
            "mandate_version": version,
            "entry_balance": entry,
            "cover_points": cover_points, "climb_points": climb_points,
            # Against the spans actually frozen, not the firm's -- these two
            # are what the dashboard prints as "if it blows" and "if it
            # passes", and they have to describe this lineage.
            "expected_fail_gain": k * cover_points,
            "expected_pass_cost": k * climb_points}


def observe_trade(conn: sqlite3.Connection, account_id: int, *,
                  hedge_pnl: float, exec_cost: float,
                  basis_points: float | None = None,
                  stop_distance_points: float | None = None) -> None:
    # NOTE on these two: only their RATIO is used, so the unit is free -- but it
    # must be the SAME unit for both. The caller passes price units, because
    # "points" differ per broker and mixing a 3-decimal basis with a 2-decimal
    # stop put lambda_basis out by 10x.
    """Fold one settled hedge round turn into the ledger.

    Realised hedge P&L accumulates in `stage_hedge_pnl` for reporting and for
    `close_stage`'s PASS accounting. It does NOT touch `sunk_cost` or `K` here --
    that is the -$76,717 bug. Only the friction RATE feeds back, and only into the
    next stage's denominator.
    """
    led = read_ledger(conn, account_id)
    if led is None:
        return
    pol = policy(conn)
    fr = Friction.load(conn)
    fr.alpha = float(pol["friction_alpha"])
    # NO LAMBDA SAMPLE HERE ANY MORE. It needed "what is one trade worth of
    # cover", which needed a risk per trade, which was configured and wrong.
    # The exec cost still accumulates on the ledger below, and `close_stage`
    # divides the stage's total by what the stage promised -- one sample, no
    # assumption about the trades inside it. See `observe_stage_cost`.
    if basis_points is not None and stop_distance_points:
        fr.observe_basis(basis_points=basis_points,
                         stop_distance_points=stop_distance_points)
    fr.save(conn)
    conn.execute("""
        UPDATE hedge_ledger SET
            stage_hedge_pnl = stage_hedge_pnl + ?,
            friction_accrued = friction_accrued + ?,
            stage_trades = stage_trades + 1,
            lambda_exec = ?, lambda_basis = ?, friction_state = ?,
            updated_at = ?
        WHERE account_id = ?
    """, (hedge_pnl, exec_cost, fr.lam, fr.lam_basis, fr.state_json(), now(),
          account_id))
    bump_stage(conn, account_id, pairs=1, hedge_pnl=hedge_pnl,
               exec_cost=exec_cost)


def close_stage(conn: sqlite3.Connection, account_id: int, *,
                outcome: str, record_as: str | None = None) -> dict:
    """Settle a stage. `outcome` is 'passed' | 'blown'.

    `record_as` is what the JOURNEY calls it, when that differs from what the
    ledger has to do. A graduation passes `outcome='passed'` because the funded
    stage's premium is booked the same way -- but it ended in a payout, not a
    promotion, and a journey that labelled it 'passed' would read as though a
    fourth stage followed.

    On a PASS the stage's ACTUAL hedge cost -- premium plus the friction actually
    paid on it -- goes into the sunk ledger, not the theoretical `K x Target%`.
    Booking only the theoretical figure understated sunk by $939 across 22 blown
    lineages in the 2025 run, which under-sized K on the next stage and is why a
    blown lineage settled short of $0 instead of at it.

    Clamped at 3x theoretical so a pathological grind cannot blow the ledger up --
    same defensive reasoning as the K denominator floor.
    """
    led = read_ledger(conn, account_id)
    if led is None:
        raise ValueError(f"no ledger for account {account_id}")
    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    p = stage_params(conn, firm, led["stage"])

    pol = policy(conn)
    fr = Friction.load(conn)
    fr.alpha = float(pol["friction_alpha"])
    # READ BEFORE THE SAVE, AND BEFORE `advance` ZEROES THE ACCUMULATORS. This
    # is the one moment the whole question can be asked: the stage is over, the
    # prop's balance is final, and what the hedge returned against what K said
    # it would return is a subtraction. See `Friction.observe_stage_result`.
    stage_row = open_stage(conn, account_id)
    if stage_row is not None:
        start = float(account["starting_balance"] or 0.0)
        bal_in = float(stage_row["prop_balance_in"] or 0.0)
        bal_out = float(account["balance"] or 0.0)
        if start > 0 and bal_in > 0 and bal_out > 0:
            fr.observe_stage_result(
                k=float(stage_row["k_per_percent"] or 0.0),
                mll_points=p.mll_points,
                moved_points=(bal_out - bal_in) / start * 100.0,
                hedge_pnl=float(stage_row["hedge_pnl"] or 0.0),
                exec_cost=float(stage_row["exec_cost"] or 0.0),
                refusals=int(stage_row["refusals"] or 0))
        # ...and the itemised half of the same bill, from the same row and at
        # the same moment. Both outcomes count: commission is charged on a
        # winning stage exactly as it is on a losing one.
        fr.observe_stage_cost(exec_cost=float(stage_row["exec_cost"] or 0.0),
                              k=float(stage_row["k_per_percent"] or 0.0),
                              mll_points=p.mll_points)

    sunk = float(led["sunk_cost"])
    booked = 0.0
    if outcome == "passed":
        # **THE CLIMB THIS STAGE ACTUALLY MADE, not the firm's target.** They
        # are equal whenever the stage opened at its starting balance, which
        # is every lineage bought fresh. A stage opened part-way up had less
        # ground to cover, so the hedge paid premium over less of it, and
        # charging the full target would overstate the sunk cost carried into
        # the next stage -- which oversizes the next K, which is the
        # compounding this clamp exists to stop.
        #
        # COALESCE over the column, because a ledger row written before v38
        # has no span on it and the firm's target is exactly what it meant.
        climb = led["climb_points"] if "climb_points" in led.keys() else None
        climb = p.target_points if climb is None else float(climb)
        theoretical = float(led["k_per_percent"]) * climb
        actual = -float(led["stage_hedge_pnl"] or 0.0)
        booked = max(theoretical, actual)
        # **A REFUSED HEDGE COST NOTHING, SO THE PASS IS BOOKED AT WHAT IT
        # COST.** The theoretical figure assumes every trade of the stage was
        # mirrored. With a refusal some of the climb was made naked and the
        # hedge never paid for it -- booking K x climb anyway charged account
        # 4 a 600 it never spent (its only trade was refused), doubled its
        # funded K, and over-hedged it: a blow-up would then pay back MORE
        # than was sunk, the one direction this must never go.
        if stage_row is not None and int(stage_row["refusals"] or 0) > 0:
            booked = max(0.0, actual)
        if theoretical > 0:
            booked = min(booked, theoretical * 3.0)
        sunk += booked

    fr.save(conn)
    conn.execute("""
        UPDATE hedge_ledger SET sunk_cost=?, friction_state=?, updated_at=?
        WHERE account_id=?
    """, (sunk, fr.state_json(), now(), account_id))

    # Stamp the journey's row. This must happen here and not in the callers:
    # `advance` then calls `start_stage`, whose ON CONFLICT zeroes the
    # accumulators this read depends on -- the same ordering the caller's own
    # comment warns about.
    if stage_row is not None:
        conn.execute("""UPDATE hedge_stage SET outcome=?, booked_pass_cost=?,
                            sunk_at_exit=?, prop_balance_out=?, closed_at=?
                        WHERE stage_id=?""",
                     (record_as or outcome, booked, sunk,
                      float(account["balance"] or 0.0) or None, now(),
                      stage_row["stage_id"]))
    return {"outcome": outcome, "booked_pass_cost": booked, "sunk_cost": sunk,
            "stage_trades": int(led["stage_trades"] or 0)}


def credit_payout(conn: sqlite3.Connection, account_id: int,
                  net: float) -> dict:
    """Retire sunk cost with a payout, at ACCRUAL -- on the first funded lock.

    Booking the funded PASS premium without crediting the earnings it bought made
    sunk cost, and therefore K, compound 1.3x per lock. Credit and premium are
    netted in the same step for that reason.
    """
    led = read_ledger(conn, account_id)
    if led is None:
        raise ValueError(f"no ledger for account {account_id}")
    sunk = max(0.0, float(led["sunk_cost"]) - float(net))
    conn.execute("UPDATE hedge_ledger SET sunk_cost=?, updated_at=? "
                 "WHERE account_id=?", (sunk, now(), account_id))
    return {"sunk_cost": sunk, "credited": float(net)}


def revoke(conn: sqlite3.Connection, account_id: int, why: str = "") -> None:
    """Graduated, locked, or otherwise done. The agent stops opening new pairs.

    Existing pairs are still managed -- closing a hedge never needs a mandate, and
    the pairing invariant outranks everything.
    """
    conn.execute("UPDATE hedge_ledger SET revoked=1, k_per_percent=0, "
                 "note=?, updated_at=? WHERE account_id=?",
                 (why[:200], now(), account_id))


def _stage_terms(conn: sqlite3.Connection, account_id: int,
                 stage: str) -> StageParams | None:
    """This account's firm terms for this stage, or None if either is missing."""
    account = conn.execute("SELECT firm_id FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        return None
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    return stage_params(conn, firm, stage)


# ---------------------------------------------------------------------------
# Dynamic K: a trailing line (contract 4.2, 4.2.1)
# ---------------------------------------------------------------------------

DD_KINDS = ("static", "eod", "close", "intraday")
_DD_COLUMN = {"eval1": "eval1_dd_kind", "eval2": "eval2_dd_kind",
              "funded": "funded_dd_kind"}


def dd_kind(firm, stage: str) -> str:
    """How this stage's fail line moves: static / eod / close / intraday.

    The per-phase column first; phase 2 falls back to phase 1's, since most
    firms publish one evaluation rule. With no kind on file, the old flag
    decides -- and **a firm that says only "trailing" is read as intraday**,
    the dearest of the three, until its rules say otherwise (contract 7.24).
    """
    # One rule, one place: `fleet.dd_kind`, which the fail line also reads.
    return fleet.dd_kind(firm, stage)


def _dynamic(conn, account_id: int, led) -> bool:
    """Read off the FIRM, not the ledger's cached kind: a firm edited to
    trailing must reach the agent on its next mandate, not on the next prop
    snapshot that happens to refresh the cache."""
    acct = conn.execute("SELECT firm_id FROM prop_account WHERE account_id=?",
                        (account_id,)).fetchone()
    if acct is None:
        return False
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    return firm is not None and dd_kind(firm, led["stage"]) != "static"


def restrike_k(*, owed: float, balance: float, line: float, start: float,
               allowance: float, ratio: float) -> float:
    """K from where the account stands now -- `quote`'s own arithmetic with
    the fall measured from the balance to the line that has moved:

        K = ratio x owed now / (room - allowance),   room = balance - line

    floored at half the room exactly as `quote` floors it, so no caller can
    reach the runaway-K shape. A fall to the line then returns `owed` --
    nothing kept, nothing over-covered (invariant 4)."""
    if start <= 0 or balance <= line:
        return 0.0
    cover = (balance - line) / start * 100.0
    denom = max(cover - allowance, cover * 0.5)
    return max(0.0, ratio) * max(0.0, owed) / denom if denom > 0 else 0.0


def restrike_check(conn: sqlite3.Connection, account_id: int, *,
                   flat: bool, pol: dict | None = None,
                   at: str | None = None) -> dict | None:
    """Move a trailing line and re-strike K when it moves (contract 4.2.1).

    Called on every prop snapshot, with the BROKER's balance -- never our sum
    of closes (contract 7.23).

    * **eod** -- once per firm trading day: if the balance at the roll is a
      new peak, the line moves to `peak - max loss`.
    * **close** -- the firm trails the CLOSED balance: a new peak moves it.
    * **intraday** -- it trails equity; the best this host sees is the
      snapshot, so the line follows the highest balance or equity seen.

    The line moves at the firm whatever we do; K may only follow when the
    account is FLAT. Not flat: `restrike_pending`, and the agent keeps
    re-fetching (the mandate says `restrike_due`). A losing close never moves
    the line, so it never re-strikes. The line stops at the starting balance
    when the firm says it does (`dd_stops_at_start`, the default).

    Under `restrike_mode = shadow` the new K is computed and logged and not
    applied. Returns what it did, or None when there is nothing to do.
    """
    led = read_ledger(conn, account_id)
    if led is None or led["revoked"] or _col(led, "retired_at", None):
        return None
    acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (account_id,)).fetchone()
    if acct is None or acct["closed_at"]:
        return None
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    stage = led["stage"]
    kind = dd_kind(firm, stage)
    if _col(led, "dd_kind", None) != kind:
        conn.execute("UPDATE hedge_ledger SET dd_kind=? WHERE account_id=?",
                     (kind, account_id))
    if kind == "static":
        return None
    pol = pol or policy(conn)
    mode = str(pol.get("restrike_mode") or "auto")
    if mode == "on":
        mode = "auto"
    if mode == "off":
        return None

    start = float(acct["starting_balance"] or 0.0)
    bal = float(acct["balance"] or 0.0)
    eq = float(acct["equity"] or 0.0) or bal
    if start <= 0 or bal <= 0:
        return None
    p = stage_params(conn, firm, stage)
    mll_amt = start * p.mll_points / 100.0
    lock = bool(_col(firm, "dd_stops_at_start", 1))
    peak = float(_col(led, "dd_peak", None) or start)
    line = _col(led, "dd_line", None)
    line = float(line) if line is not None else peak - mll_amt

    stamp = at or now()
    day = fleet.trading_day(stamp, _col(firm, "daily_reset_hour_utc", 0))
    new_peak = peak
    if kind == "eod":
        if _col(led, "last_eod_day", None) != day:
            # The first snapshot of a new firm day carries the balance the
            # day closed on (nothing trades across the roll in between).
            new_peak = max(peak, bal)
            conn.execute("UPDATE hedge_ledger SET last_eod_day=? "
                         " WHERE account_id=?", (day, account_id))
    elif kind == "close":
        new_peak = max(peak, bal)
    else:                                              # intraday
        new_peak = max(peak, bal, eq)

    trail = new_peak - mll_amt
    if lock:
        trail = min(trail, start)
    new_line = max(line, trail)
    moved = new_line > line + 0.005
    if new_peak != peak or moved:
        conn.execute("UPDATE hedge_ledger SET dd_peak=?, dd_line=? "
                     " WHERE account_id=?", (new_peak, new_line, account_id))
    pending = bool(_col(led, "restrike_pending", 0))
    if not (moved or pending):
        return None
    if not flat:
        # The line has moved at the firm; K waits until nothing is open.
        conn.execute("UPDATE hedge_ledger SET restrike_pending=1 "
                     " WHERE account_id=?", (account_id,))
        return {"account_id": account_id, "pending": True, "line": new_line}

    old_k = float(led["k_per_percent"] or 0.0)
    owed = float(led["sunk_cost"] or 0.0) - (
        float(led["stage_hedge_pnl"] or 0.0)
        - float(led["friction_accrued"] or 0.0))
    new_k = restrike_k(owed=owed, balance=bal, line=new_line, start=start,
                       allowance=float(led["friction_allowance"] or 0.0),
                       ratio=float(led["hedge_ratio"] or 0.0))
    applied = mode == "auto" and bal > new_line
    reason = (f"{kind} line moved to {new_line:,.2f} (peak {new_peak:,.2f}); "
              f"owed {owed:,.2f} over {bal - new_line:,.2f} of room")
    conn.execute(
        "INSERT INTO hedge_restrike (account_id, stage, at_ts, kind, old_k, "
        " new_k, balance, line, peak, owed, applied, reason) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (account_id, stage, stamp, kind, old_k, new_k, bal, new_line,
         new_peak, owed, int(applied), reason))
    if applied:
        cover = (bal - new_line) / start * 100.0
        conn.execute(
            "UPDATE hedge_ledger SET k_per_percent=?, "
            "       mandate_version=mandate_version+1, "
            "       restrikes=COALESCE(restrikes,0)+1, restrike_pending=0, "
            "       last_restrike_at=?, cover_points=?, updated_at=? "
            " WHERE account_id=?",
            (new_k, stamp, cover, stamp, account_id))
    else:
        conn.execute("UPDATE hedge_ledger SET restrike_pending=0 "
                     " WHERE account_id=?", (account_id,))
    return {"account_id": account_id, "pending": False, "applied": applied,
            "old_k": old_k, "new_k": new_k, "line": new_line,
            "peak": new_peak, "owed": owed, "kind": kind}


# ---------------------------------------------------------------------------
# The mandate
# ---------------------------------------------------------------------------

def open_lineages(conn: sqlite3.Connection) -> list[int]:
    """Every lineage a hedge may be authorised for, oldest first.

    **THE `LIMIT 1` WAS THE RULE, NOT A DETAIL** (multi-hedge plan 3.2).
    `mandate()` selected `ORDER BY account_id DESC LIMIT 1` and that one
    clause was the whole of "exactly one prop account is hedged at any
    moment" -- an unwritten rule four other pieces were quietly built on.

    A factory lineage is an account WITH A HEDGE LEDGER, no `closed_at`
    and no `retired_at`. Both halves of the join matter: the ladder's own
    funded accounts live in `prop_account` too, and picking one up as
    something to hedge is how a hedge appears on an account nobody is
    covering.

    ASCENDING, which is the opposite of what the singular did. Order is
    load-bearing once there is more than one: the allocator serves the
    float to these in sequence, so the oldest lineage -- the one closest
    to a payout, and therefore to releasing its reservation -- is served
    first. Serving the newest first starves the one about to pay.
    """
    return [int(r["account_id"]) for r in conn.execute("""
        SELECT a.account_id FROM prop_account a
          JOIN hedge_ledger l USING (account_id)
         WHERE a.closed_at IS NULL AND l.retired_at IS NULL
         ORDER BY a.account_id ASC""").fetchall()]


def mandates(conn: sqlite3.Connection) -> list[dict]:
    """Every open lineage's mandate (multi-hedge Phase 1).

    The plural is the real function and the singular is a wrapper, which
    is the way round that lets everything reading one today carry on
    unchanged while the fan-in is built behind it.

    **Each prop role still asks for ITS OWN lineage and gets exactly one.**
    The fan-in happens at the hedge role, which is the only process that
    sees more than one -- and which must be able to say which lineage a
    fill belongs to BEFORE it sizes anything. That is the whole of F3.
    """
    out = []
    for account_id in open_lineages(conn):
        m = mandate(conn, account_id)
        if m is not None:
            out.append(m)
    return out


def mandate(conn: sqlite3.Connection,
            account_id: int | None = None) -> dict | None:
    """What the hedge agent is authorised to do right now.

    Issued per lineage and cached by the agent, so the control host is never on
    the critical path between a prop fill and a hedge order. Sound only because K
    is frozen per stage -- mandates change at stage boundaries, which are days
    apart.

    `hedge_ratio` is ALREADY INSIDE `k_per_percent`. It is carried separately for
    display and the agent must never multiply by it; doing so would square it,
    quietly turning 0.5 into 0.25.
    """
    if account_id is None:
        # A factory lineage is an account WITH A HEDGE LEDGER and no
        # `closed_at`. Both halves matter. `status` is not a flag: while an
        # account is open it mirrors `phase` ('eval1'/'eval2'/'funded'), so
        # there is no 'active' to match on -- looking for one returned no
        # mandate at all and the agent refused every trade. The join is what
        # keeps the ladder's own funded accounts, which live in this table
        # too, from being picked up as something to hedge.
        # **STILL THE NEWEST, AND DELIBERATELY NOT `open_lineages()[0]`.**
        # An agent that asks for "whatever is open" is asking the
        # single-lineage question, and answering it with the OLDEST would
        # change what every existing caller gets. `mandates()` is the
        # function that knows about more than one; this one answers the
        # question it was always asked. With one lineage open they are the
        # same row, which is why this can be left alone.
        ids = open_lineages(conn)
        if not ids:
            return None
        account_id = ids[-1]

    led = read_ledger(conn, account_id)
    if led is None:
        return None
    # A SETTLED ATTEMPT AUTHORISES NOTHING. Its ledger row survives -- it is
    # the record of what happened -- and answering with it is how an agent
    # pinned to a finished lineage stays pinned for ever: it asks for 14, gets
    # a REVOKED mandate with K 0.00, and the agent's fallback never fires
    # because the fallback is for a request that came back EMPTY.
    #
    # On 14 Oct that left the hedge agent holding attempt 14's dead mandate
    # while attempt 15 was running, which means a prop trade placed then would
    # not have been hedged at all. Returning nothing makes `mandate.acquire`
    # fall back to whatever is actually open and say so in the log.
    closed = conn.execute("SELECT closed_at FROM prop_account WHERE account_id=?",
                          (account_id,)).fetchone()
    if closed is not None and closed["closed_at"] is not None:
        return None
    # ...and a GRADUATED one authorises nothing either, though its account is
    # deliberately still open: it belongs to the ladder now, and the ladder
    # is not hedged. Same reasoning as the line above, different column.
    if led["retired_at"] is not None:
        return None
    pol = policy(conn)

    # Hedge lots per prop lot. The whole mirror reduces to this one number:
    #
    #     prop loss  = prop_lots  x C x d        hedge gain = hedge_lots x C x d
    #     want hedge gain = K x (prop loss / starting_balance x 100)
    #     =>  hedge_lots = prop_lots x K x 100 / starting_balance
    #
    # The price move cancels, so no stop distance is needed to size -- and
    # unlike `K x nominal risk%`, this tracks what the trade ACTUALLY risks
    # rather than assuming every one is sized to the nominal figure. Computed
    # here, where K is frozen and the starting balance is known for certain.
    start = float(conn.execute(
        "SELECT starting_balance FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()["starting_balance"] or 0.0)
    k = float(led["k_per_percent"])
    lots_per_prop_lot = (k * 100.0 / start) if start > 0 else 0.0

    # THE SAME NUMBER K IS SIZED FROM. K = sunk / (MLL% - friction), so a loss
    # of exactly MLL% returns the sunk cost and the attempt settles at zero.
    # Past it the hedge pays out MORE than was sunk, which makes failing the
    # challenge profitable -- the one direction this system must never drift in.
    #
    # The agent was carrying its own static `max_loss_pct` in YAML instead, so
    # the breach line and the sizing line were two numbers that had to be kept
    # equal by hand. On 14 Oct they were not: the firm's eval limit is 9% (set
    # deliberately below the broker's 10%, because a 4% trade and a 5% trade
    # use it up and the last 1% is not worth taking), the agent held 10%, and
    # attempt 14 failed at -9.162% without the agent noticing it was dead.
    # There is one number now, and it comes from the firm row.
    terms = _stage_terms(conn, account_id, led["stage"])
    _capacity = capacity_lots(conn, pol)
    return {
        "lineage_id": str(account_id),
        "lots_per_prop_lot": lots_per_prop_lot,
        "starting_balance": start,
        "stage": led["stage"],
        "k_per_percent": float(led["k_per_percent"]),
        # NO `risk_pct_points`. It was max-loss/N, and the agent refused any
        # mandate that arrived without one -- then spent it only in a sizing
        # fallback that assumed every prop trade was exactly that size. See
        # `prop_hedge.core.sizing.size_hedge`, which no longer has that path.
        # Whole points, as the firm row and the rest of this module spell them.
        "max_loss_points": (None if terms is None else
                            float(terms.mll_points)),
        "max_hedge_lots": float(pol["max_hedge_lots"]),
        # **AND THE ONE DERIVED FROM THE FLOAT'S OWN EQUITY.** See
        # `capacity_lots`: `max_hedge_lots` above is what policy permits and
        # this is what the money can carry. The agent applies both; which one
        # bites is whichever is smaller, and only this one moves on its own.
        "capacity_lots": float(_capacity["lots"]),
        "capacity_notional": float(_capacity.get("notional_ceiling") or 0.0),
        "capacity_action": str(_capacity["action"]),
        "hedge_ratio": float(led["hedge_ratio"]),
        "version": int(led["mandate_version"]),
        "issued_at": _utcnow().isoformat(),
        "ttl_seconds": float(pol["mandate_ttl_seconds"]),
        "symbol_map": symbol_map(pol),
        "revoked": bool(led["revoked"]),
        # **BLOCKED: AUTHORISED, BUT NOT RIGHT NOW.** The allocator has
        # found the float short of this lineage's reservation. Unlike
        # `revoked` it is reversible and leaves K alone -- putting K back
        # would be a mid-stage re-strike, which I5 forbids.
        #
        # It is information: the agent hedges either way, because a refused
        # mirror is an uncovered trade. See `factory._block_the_overflow`.
        "blocked": bool(_col(led, "blocked_at", None)),
        "blocked_reason": _col(led, "blocked_reason", "") or "",
        # **K FOLLOWS THIS LINEAGE'S LINE** (v54): the agent re-fetches this
        # mandate after a prop close, before hedging the next entry.
        "dynamic_k": _dynamic(conn, account_id, led),
        "restrike_due": bool(_col(led, "restrike_pending", 0)),
        # Agent-side knobs ride along, so there is one place to change them.
        "execute": bool(pol["execute"]),
        "require_confirm": bool(pol["require_confirm"]),
        "mirror_brackets": bool(pol["mirror_brackets"]),
        "basis_alert_points": float(pol["basis_alert_points"]),
        "deadman_seconds": float(pol["deadman_seconds"]),
        "on_basis_blowout": str(pol["on_basis_blowout"]),
        # **HOW FAR BEYOND THE PROP'S BRACKETS THE MIRROR'S SIT.** Mirrored at
        # the same prices they fire on opposite sides of the spread and the
        # hedge always stops out first; see the v42 migration. Percent of price.
        "mirror_bracket_buffer_pct": float(pol["mirror_bracket_buffer_pct"]),
        "mirror_bracket_spreads": float(pol["mirror_bracket_spreads"]),
        # Whether the mirror is unwound with the prop leg or left on its own
        # brackets. Off by default: the operator chose to let it run.
        "hedge_closes_with_prop": bool(pol["hedge_closes_with_prop"]),
        # At or below this many PROP lots the trade is a day-count trade:
        # tagged, never hedged, never alerted.
        "token_trade_max_lots": float(pol["token_trade_max_lots"]),
    }


# ---------------------------------------------------------------------------
# Effectiveness: was the insurance worth it?
# ---------------------------------------------------------------------------

#: **WHAT A LINEAGE WALKED IN OWING, over and above the fee.**
#:
#: A lineage bought fresh starts its first stage owing exactly the fee, and
#: everything it goes on to owe it LOSES HERE -- the climb through Phase 1 and
#: Phase 2 is a run of negative `hedge_pnl` rows on this same account, so
#: `sum(hedge_pnl) - fee` already has the whole cost of the attempt in it and
#: this is zero.
#:
#: A lineage that ENTERS at Phase 2 or funded did its climbing somewhere else.
#: Its opening `sunk_cost` carries losses that have no row on this account --
#: real money, already gone from the float, but gone before this attempt
#: existed. K is sized on the full figure, correctly; nothing that reported a
#: RESULT was subtracting it.
#:
#: 9 Nov 2026, account 37: entered funded owing 1,800 (600 fee + 1,200 of
#: hedge losses from its evaluations), blew, and the hedge returned 1,867.13
#: against 6.58 of friction. The honest result is +60.55 -- it got its stake
#: back and a little over. The journey row read **+1,260.55**, because the
#: only thing subtracted was the 600 that had a `cash_flow` row.
#:
#: Read off the FIRST stage, not the ledger: `hedge_ledger.sunk_cost`
#: accumulates as stages settle, so by the time an attempt ends it is the
#: whole debt and subtracting that would double-count every loss already in
#: `hedge_pnl`. `sunk_at_entry` on seq 1 is frozen at the moment the lineage
#: opened, before it had placed a single trade, which is exactly the question
#: being asked. The ledger is the fallback for the instant between opening a
#: lineage and its first stage existing.
#:
#: Stored rather than derived since v40 -- `factory.edit_lineage` rewrites a
#: stage's `sunk_at_entry` when a fee is corrected, so the first stage stopped
#: being a safe place to read it from. `{acct}` is substituted with `?` or
#: with an outer column, so the one definition serves a standalone lookup and
#: a correlated subquery alike. **It lives HERE, in the module that owns
#: `hedge_ledger`, because `hedger.effectiveness` needs it as much as
#: `factory` does** -- and `hedger` cannot import `factory`.
CARRIED_IN_SQL = """
    COALESCE((SELECT l2.carried_in FROM hedge_ledger l2
               WHERE l2.account_id = {acct}), 0)
"""


def outstanding_carry(conn: sqlite3.Connection) -> dict:
    """**WHAT THE CHAIN HAS SPENT AND NOT RECOVERED, STILL UNCARRIED.**

    A frozen K does not return the whole sunk, and that is by design rather
    than by accident: K is struck on the sunk at the START of a stage and I5
    forbids re-deriving it mid-stage -- the -$76,717 lesson in this module's
    own header. So a challenge that CLIMBED before it died bled the hedge on
    the way up, the sunk it owes grew, and the blow-up returns only the figure
    K was struck on. The difference is real money.

    **It is not missing from the books.** The loss is `hedge_position`
    realised P&L and `fleet.bankroll`'s `net` has always counted it. What it
    was missing from is the NEXT lineage's `sunk_cost` -- so the successor's K
    was struck as though the chain had broken even, the hedge was under-sized,
    and `payout_plan`'s break-even said the chain was square while it was
    still short. Measured on this box: account 1 blew in eval2 on 17 Nov
    owing 37.82, and account 2 was opened ninety-four seconds later with
    `carried_in: 0.0`.

    **Derived, never stored, and that is what makes double-carrying
    impossible.**

        outstanding = SUM(every closed lineage's shortfall)
                    - SUM(every lineage's carried_in)

    A flag saying "this one has been carried" would be a second source of
    truth that can disagree with the figure it guards; subtracting what has
    already been handed on cannot. It reaches 0 exactly when every dollar the
    chain failed to recover sits in some successor's stake, and it is
    self-correcting if a carry is later edited -- which `edit_lineage` allows.

    The shortfall expression is `_lineage_net` negated, spelled the same way
    here as in `factory._lineage_net` and `factory.journey`, because three
    spellings of "net" is how the number an operator reads as the answer stops
    being it. A lineage that GRADUATED owing money counts too: `graduate`
    retires the hedge on the reasoning that the lineage has paid for itself,
    and a negative net is the case where it has not -- which is invariant I11
    seen from the bookkeeping end.
    """
    row = conn.execute("""
        SELECT COALESCE(SUM(MAX(0, short)), 0) AS shortfall FROM (
            SELECT (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow c
                     WHERE c.account_id=a.account_id AND c.kind='eval_fee')
                 + """ + CARRIED_IN_SQL.format(acct="a.account_id") + """
                 + (SELECT COALESCE(SUM(exec_cost),0) FROM hedge_position h
                     WHERE h.account_id=a.account_id)
                 - (SELECT COALESCE(SUM(realised_pnl),0) FROM hedge_position h
                     WHERE h.account_id=a.account_id)
                 - (SELECT COALESCE(SUM(amount),0) FROM cash_flow c
                     WHERE c.account_id=a.account_id AND c.kind='payout')
                   AS short
              FROM prop_account a JOIN hedge_ledger l USING (account_id)
             WHERE a.closed_at IS NOT NULL
                OR l.retired_at IS NOT NULL)""").fetchone()
    spent = round(float(row["shortfall"] or 0.0), 2)
    carried = round(float(conn.execute(
        "SELECT COALESCE(SUM(carried_in), 0) FROM hedge_ledger"
    ).fetchone()[0] or 0.0), 2)
    amount = round(max(0.0, spent - carried), 2)

    # WHICH lineages, so the purchase dialog can say where the figure came
    # from. A number with no provenance on the one form that can invert this
    # model's incentive is a number the operator is right not to trust.
    rows = conn.execute("""
        SELECT a.account_id, a.label, a.close_reason, a.closed_at,
               (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow c
                 WHERE c.account_id=a.account_id AND c.kind='eval_fee')
             + """ + CARRIED_IN_SQL.format(acct="a.account_id") + """
             + (SELECT COALESCE(SUM(exec_cost),0) FROM hedge_position h
                 WHERE h.account_id=a.account_id)
             - (SELECT COALESCE(SUM(realised_pnl),0) FROM hedge_position h
                 WHERE h.account_id=a.account_id)
             - (SELECT COALESCE(SUM(amount),0) FROM cash_flow c
                 WHERE c.account_id=a.account_id AND c.kind='payout')
               AS short
          FROM prop_account a JOIN hedge_ledger l USING (account_id)
         WHERE a.closed_at IS NOT NULL
         ORDER BY a.closed_at DESC""").fetchall()
    sources = [{"account_id": int(r["account_id"]),
                "label": r["label"], "close_reason": r["close_reason"],
                "closed_at": r["closed_at"],
                "unrecovered": round(float(r["short"]), 2)}
               for r in rows if float(r["short"] or 0.0) > 0.005]
    return {"amount": amount, "unrecovered_total": spent,
            "already_carried": carried, "sources": sources}


def set_carried_in(conn: sqlite3.Connection, account_id: int,
                   amount: float) -> float:
    """Record what this lineage walked in owing. Once, at open.

    Separate from `start_stage` on purpose: a stage is re-frozen whenever K
    moves, and this must not move with it. It is a fact about the LINEAGE.
    """
    amount = max(0.0, float(amount or 0.0))
    conn.execute("UPDATE hedge_ledger SET carried_in=? WHERE account_id=?",
                 (amount, int(account_id)))
    return amount


def funded_outlook(conn: sqlite3.Connection, firm, stage: str, *,
                   sunk_cost: float, start_balance: float,
                   entry_balance: float | None = None) -> dict | None:
    """If this passes everything, can its payout win the stake back?

    Passing costs the hedge, so what is owed at funded is the stake PLUS every
    pass, and the cover there is that over the funded max loss. On a firm with
    a tight one the cover can cost more per point than the split pays. The
    payout card has always said so; by then the challenge has been passed.
    """
    sunk, entry = float(sunk_cost), entry_balance
    phi = max(0.0, Friction.load(conn).shortfall)
    for _ in range(4):
        if stage == "funded":
            break
        q = quote(conn, firm, stage, sunk_cost=sunk,
                  start_balance=start_balance, entry_balance=entry)
        # Gross, as the live bleed is: the climb pays friction too.
        sunk += max(0.0, float(q["expected_pass_cost"])) * (1.0 + phi)
        stage, entry = firm_phase_next(firm, stage) or "funded", None
    mll = float(stage_params(conn, firm, "funded").mll_points or 0.0)
    if mll <= 0 or start_balance <= 0:
        return None
    split = float(_col(firm, "funded_profit_split_pct", 80.0)) / 100.0
    pays = float(_col(firm, "funded_start_balance", 0) or start_balance) / 100.0 * split
    costs = sunk / (mll * (1.0 - phi)) * (1.0 + phi) if sunk > 0 else 0.0
    edge = pays - costs
    return {"sunk": round(sunk, 2), "pays": round(pays, 2),
            "costs": round(costs, 2), "impossible": edge <= 0,
            "break_even_pct": round(sunk / edge, 2) if edge > 0 else None}


def payout_plan(conn: sqlite3.Connection, account_id: int,
                pol: dict | None = None) -> dict | None:
    """What this lineage must climb in FUNDED for a payout to be worth taking.

    **THE TARGET IS A DECISION AND IT WAS A CONSTANT.** `funded_lock_pct` is
    the operator's own answer to "how much do I accumulate before withdrawing"
    -- the schema says so -- but it lives on the FIRM, so every lineage got the
    same number whatever it had cost to arrive. What it must cover is this
    lineage's own sunk cost, and that differs enormously by where it entered.

    **THE SPLIT HURTS TWICE, and this is the only place that says so.** Per 1%
    the account climbs:

        the account gains       base/100
        YOU receive             base/100 x split     <- 80% of it
        the hedge costs you     K x (1 + friction)   <- 100%, it is your float

    so the edge is the difference, and the 80% split pushes break-even up 29%
    against a 100% one. `funded_profit_split_pct` was read in exactly one place
    before this -- at graduation, to turn a gross payout into a net one.

        break-even = sunk / edge          net at X = edge x X - sunk
        suggested  = break-even + buffer  so the buffer BUYS edge x buffer

    **AND IT CAN BE IMPOSSIBLE.** Once K is large enough that the hedge eats
    the whole 800, no climb breaks even and `break_even` is None: the answer
    is to retire the hedge, not to climb. At an 80% split that is a sunk cost
    of about 7,349 -- and the threshold MOVES WITH THE SPLIT, which is one
    more reason it has to be visible.

    Before the funded stage this is a PROJECTION: it books the open stage the
    way `close_stage` would if it settled now -- `max(theoretical, actual)` --
    because that is what will actually be carried in. Exact once funded.
    """
    led = read_ledger(conn, account_id)
    if led is None:
        return None
    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        return None
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    if firm is None:
        return None
    pol = policy(conn) if pol is None else pol
    base = float(account["starting_balance"] or 0.0)
    if base <= 0:
        return None

    stage = str(led["stage"] or account["phase"] or "")
    sunk = float(led["sunk_cost"] or 0.0)
    projected = stage != "funded"
    if projected:
        # Exactly what `close_stage` will book for the stage now open.
        climb = led["climb_points"] if "climb_points" in led.keys() else None
        p_now = stage_params(conn, firm, stage)
        climb = p_now.target_points if climb is None else float(climb)
        theoretical = float(led["k_per_percent"] or 0.0) * climb
        actual = -float(led["stage_hedge_pnl"] or 0.0)
        booked = max(theoretical, actual)
        if theoretical > 0:
            booked = min(booked, theoretical * 3.0)
        sunk += booked

    p_funded = stage_params(conn, firm, "funded")
    fr = Friction.load(conn)
    phi = max(0.0, fr.shortfall)
    mll = float(p_funded.mll_points or 0.0)
    if mll <= 0:
        return None
    k_funded = sunk / (mll * (1.0 - phi)) if sunk > 0 else 0.0

    split = float(_col(firm, "funded_profit_split_pct", 80.0)) / 100.0
    to_bank = base / 100.0 * split          # cash to YOU per point climbed
    hedge_cost = k_funded * (1.0 + phi)     # cash from YOUR float per point
    edge = to_bank - hedge_cost

    buffer_pct = float(pol.get("payout_buffer_pct", 1.0) or 0.0)
    break_even = (sunk / edge) if edge > 0 and sunk > 0 else None
    # **ROUNDED UP, TO THE PRECISION THE PAGE SHOWS.** The card reads two
    # decimals, and a suggestion stored as 2.3046 while the screen says 2.30
    # is two numbers for one thing -- which is how somebody types 2.30 by hand
    # and silently lowers the target. UP rather than nearest because this is a
    # floor plus a buffer: rounding down is the only direction that can put it
    # under the figure it was derived from.
    suggested = None if break_even is None else (
        math.ceil((break_even + buffer_pct) * 100.0) / 100.0)

    def at(pct):
        """Every figure in BOTH currencies -- a bare percent is what let the
        split go unnoticed."""
        if pct is None:
            return None
        pct = float(pct)
        return {"pct": round(pct, 4),
                "account_gain": round(base * pct / 100.0, 2),
                "to_bank": round(to_bank * pct, 2),
                "hedge_cost": round(hedge_cost * pct, 2),
                "net": round(edge * pct - sunk, 2),
                # None when nothing is risked -- an account that risks zero
                # needs an infinite R, and printing one is worse than saying
                # the question does not apply.
                "rr": (round(pct / risk_pct, 2) if risk_pct > 0 else None)}

    # **WHAT THE TARGET ASKS OF ONE TRADE.** A percentage of the starting
    # balance says nothing about whether it is a morning's work or a month's;
    # divided by what the next trade actually risks it becomes an R multiple,
    # which is the unit the trade is planned in. 2.31% at 3.33% risk is 0.69R
    # -- one winner short of its stop distance -- and the same 2.31% at 0.001%
    # is 2,310R, which is the day-count setting telling you it is not a
    # trading configuration. Read off `risk_pct`, the figure the copier sizes
    # to, so it answers for the trade that would be sent now.
    # The one risk: the card writes this same column (`fleetroute.set_plan`).
    risk_pct = float(account["risk_pct"] or 0.0)

    firm_lock = float(_col(firm, "funded_lock_pct", 0.0) or 0.0)
    auto = account["payout_target_auto"] \
        if "payout_target_auto" in account.keys() else 1
    auto = True if auto is None else bool(int(auto))
    chosen = account["payout_target_pct"] \
        if "payout_target_pct" in account.keys() else None
    return {
        "account_id": account_id, "stage": stage, "projected": projected,
        "sunk_at_funded": round(sunk, 2),
        "k_at_funded": round(k_funded, 2),
        "split_pct": round(split * 100.0, 2),
        "friction": round(phi, 5),
        "per_point": {"account_gain": round(base / 100.0, 2),
                      "to_bank": round(to_bank, 2),
                      "hedge_cost": round(hedge_cost, 2),
                      "edge": round(edge, 2)},
        "buffer_pct": buffer_pct,
        "risk_pct": risk_pct,
        "break_even": at(break_even),
        "suggested": at(suggested),
        "firm_lock": at(firm_lock) if firm_lock > 0 else None,
        "firm_lock_pct": firm_lock,
        # What the account is actually held to right now.
        "target_pct": float(chosen) if chosen is not None else firm_lock,
        # Set BY HAND, which is a different statement from "has a value": the
        # tracker writes a value too, and the card has to say which it is.
        "target_is_set": chosen is not None and not auto,
        "tracking": auto,
        "target": at(float(chosen) if chosen is not None else firm_lock),
        # The futility case, named rather than left as a null.
        "impossible": edge <= 0,
        "why": ("" if edge > 0 else
                f"Each 1% this account climbs pays you {to_bank:,.2f} after the "
                f"split, and covering it costs {hedge_cost:,.2f} in hedge "
                f"losses. {sunk:,.2f} is already spent and the funded max loss "
                f"is {mll:g}%, so the cover needed to win it back costs more "
                f"than the climb pays. A wider funded max loss, a higher split "
                f"or a smaller stake is what changes it."),
    }


def effectiveness(conn: sqlite3.Connection) -> dict:
    """Hedged vs the counterfactual of not hedging, measured on real rows.

    The break-even pass rate p* solves

        p.G + (1-p).B  ==  p.G0 + (1-p).B0

    with G/B the measured hedged settlement of a pass/fail and G0/B0 the same
    without the hedge. Below p* the hedge earns its keep; above it, failures are
    too rare to pay for the premium stream. Reported every run so the question is
    answered with this fleet's numbers instead of an assumption.
    """
    rows = conn.execute("""
        SELECT a.account_id, a.status, a.close_reason,
               COALESCE(l.sunk_cost, 0) AS sunk,
               -- 'eval_fee', NOT 'fee'. `cash_flow.kind` carries a CHECK and
               -- 'fee' is not one of its values, so this subquery matched
               -- nothing and `fees` was ZERO for every account. A blown
               -- lineage's UNHEDGED counterfactual therefore read $0 instead of
               -- minus its fee -- and that is the `b0` term the break-even pass
               -- rate is solved from, so the verdict printed below has been
               -- biased against hedging for as long as it has existed.
               -- `_lineage_net` and `factory.state` spell it correctly, which
               -- is what makes this a typo rather than a definition.
               (SELECT COALESCE(SUM(amount),0) FROM cash_flow c
                 WHERE c.account_id = a.account_id AND c.kind='eval_fee') AS fees,
               (SELECT COALESCE(SUM(amount),0) FROM cash_flow c
                 WHERE c.account_id = a.account_id AND c.kind='payout') AS payout,
               -- **THE REST OF THE STAKE.** Zero for a lineage bought fresh;
               -- for one that entered at a later phase it is the hedge losses
               -- it walked in owing. `b0`, the UNHEDGED counterfactual of a
               -- blow-up, is "you lose what you put in" -- and what account 37
               -- put in was 1,800, not the 600 that happened to be a card
               -- charge. Without this the solve reads an imported lineage as
               -- having risked a third of what it did AND as having returned
               -- far more than it did, which pushes p* in both directions at
               -- once.
               """ + CARRIED_IN_SQL.format(acct="a.account_id") + """ AS carried,
               -- Net of friction, matching `factory._lineage_net` and the
               -- model's own "FAIL returns sunk NET of friction".
               (SELECT COALESCE(SUM(realised_pnl - exec_cost),0)
                  FROM hedge_position h
                 WHERE h.account_id = a.account_id) AS hedge_pnl
          FROM prop_account a JOIN hedge_ledger l USING (account_id)
         -- `closed_at`, and `close_reason` below. `account_close` writes
         -- status 'failed' for a blow-up and 'completed' for everything else,
         -- so NONE of 'blown', 'graduated' or 'closed' -- the three values this
         -- filter used to look for -- is ever written to that column. This
         -- query therefore returned no rows at all: `settled` was 0 whatever
         -- had happened, the verdict read "not enough settled lineages to
         -- judge" permanently, and `factory.state`'s readiness gate, which
         -- requires `settled >= 1`, could never be satisfied. Leaving shadow
         -- mode was gated on a number that could not move.
         --
         -- `factory.state`'s own history query already keys off `closed_at` and
         -- `close_reason`; this now matches it. The JOIN is no longer LEFT for
         -- the same reason it is not in `mandate()`: a factory lineage is an
         -- account WITH a hedge ledger, and the ladder's own accounts live in
         -- this table too.
         WHERE a.closed_at IS NOT NULL
    """).fetchall()

    blown = [r for r in rows if r["close_reason"] == "blown"]
    grad = [r for r in rows if r["close_reason"] == "paid_out"]
    n_b, n_g = len(blown), len(grad)

    def mean(xs):
        xs = list(xs)
        return sum(xs) / len(xs) if xs else 0.0

    # The stake is the fee PLUS whatever the lineage carried in -- see
    # `CARRIED_IN_SQL`. Both the hedged outcome and the counterfactual are
    # measured against the same number, which is the only way the difference
    # between them means anything.
    def stake(r):
        return abs(r["fees"]) + float(r["carried"] or 0.0)

    b = mean(r["hedge_pnl"] + r["payout"] - stake(r) for r in blown)
    g = mean(r["hedge_pnl"] + r["payout"] - stake(r) for r in grad)
    b0 = mean(-stake(r) for r in blown)
    g0 = mean(r["payout"] - stake(r) for r in grad)

    settled = n_b + n_g
    pass_rate = (n_g / settled) if settled else 0.0

    # **A MEAN OF NO OBSERVATIONS IS NOT ZERO**, and `mean([])` returning 0.0
    # put that straight into the solve. With nothing graduated yet, `g` and
    # `g0` both read 0 -- which asserts that a PASS is worth nothing, when a
    # pass is the only thing in this model worth anything at all. The
    # arithmetic then collapses to
    #
    #     p* = (b0 - b) / ((0 - b) - (0 - b0)) = (b0 - b)/(b0 - b) = 1.0
    #
    # exactly, whatever the numbers are. The card read "break-even 100.0% --
    # the hedge wins BELOW this" on a fleet with six blown lineages and no
    # passes: the most pessimistic answer there is, manufactured out of
    # missing data rather than measured from anything.
    #
    # None until a lineage has actually paid out. The question needs both
    # branches and only one of them has ever happened.
    p_star = None
    if n_g:
        den = (g - b) - (g0 - b0)
        p_star = ((b0 - b) / den) if abs(den) > 1e-9 else None

    hedged = sum(r["hedge_pnl"] + r["payout"] - abs(r["fees"]) for r in rows)
    unhedged = sum(r["payout"] - abs(r["fees"]) for r in rows)

    if settled < 5:
        verdict = "not enough settled lineages to judge"
    elif hedged >= unhedged:
        verdict = "HEDGE IS EARNING ITS KEEP at this pass rate"
    else:
        verdict = (f"hedge costs {unhedged - hedged:,.0f} of profit; it only pays "
                   f"below a {p_star * 100:.1f}% pass rate - lower hedge_ratio to "
                   f"trade cover for profit")

    return {"settled": settled, "blown": n_b, "graduated": n_g,
            "pass_rate": pass_rate, "break_even_pass_rate": p_star,
            "net_hedged": hedged, "net_unhedged": unhedged,
            "insurance_cost": unhedged - hedged,
            "mean_blown_hedged": b if n_b else None,
            # Null, not 0.0, for the same reason p* is: nothing has graduated,
            # so there is no mean to report and a zero would be read as one.
            "mean_grad_hedged": g if n_g else None,
            "mean_blown_unhedged": b0 if n_b else None,
            "mean_grad_unhedged": g0 if n_g else None,
            "verdict": verdict}
