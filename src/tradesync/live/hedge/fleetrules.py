"""Who gets the next signal, and may it go -- the simulator's rules, live.

**THE SAME RULES AS `docs/plans/research/hedge_engine.js`**, function for
function, so a fleet the simulator measured is the fleet the box runs.
`tests/suites/test_fleet_parity.py` feeds both the same snapshot and requires
the same order, the same need and the same verdict; change a rule in one and
that test fails until the other has it. The contract is
`docs/plans/multi-hedge/allocator_contract.md` 4.3-4.5.1.

Pure arithmetic over a snapshot. Nothing here reads the database: `fleetroute`
builds the snapshot from live tables and calls these.

All prop figures are in % of the account's starting size; money is the hedge
account's currency; K is hedge money per 1% of the prop account.

    need      = K x (take + cost x stake) + margin            contract 4.3
    margin    = stake x K x price / (stop x leverage)          lots x contract x price / lev
    free      = float - floor - sum of every open trade's need
    may go   <=> need < free                                    contract 4.4
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

#: Every routing rule the simulator has. adaptive is the one the operator
#: chose on 7 Dec (tight_at 1 since 10 Dec); the rest are here so they can be run live and
#: compared (contract 4.5).
ORDERS = ("turns", "closest", "capped", "spread", "least-need",
          "funded-first", "random", "adaptive")

ORDER_LABEL = {
    "turns": "turns (round robin)",
    "closest": "closest to done",
    "capped": "closest, max streak",
    "spread": "furthest from done",
    "least-need": "least float needed",
    "funded-first": "funded first, then turns",
    "random": "random",
    "adaptive": "adaptive: turns, closest when the float is tight",
}

#: "Not live" in `left`, and "no trade" in the least-need key -- the
#: simulator's own sentinels, so the orders tie-break identically.
FAR = 1e9


@dataclass
class Account:
    """One open lineage, as routing sees it.

    `live` is False for an account that cannot take a trade at all right now
    (finished, waiting out its days, held by a person). `busy` is an account
    that already holds a position or a resting order: one position per prop
    account, always (contract 4.5.1). A busy account is still live -- its
    next trade counts towards `tight` exactly as in the simulator.
    """
    account_id: int
    phase: str                    # eval1 | eval2 | funded
    k: float                      # hedge money per 1% of the prop account
    stake: float                  # % the next trade risks
    take: float                   # % the next trade aims to make
    progress: float = 0.0         # % made so far this stage
    goal: float = 0.0             # % this stage needs (funded: its payout target)
    risk: float = 0.0             # % risked per trade at this stage (the plan)
    rr: float = 0.0               # reward to risk at this stage (the plan)
    later: list = field(default_factory=list)   # [(target, risk*rr)] of stages after this
    live: bool = True
    busy: bool = False
    margin: float = 0.0           # hedge margin of the next trade
    open_need: float = 0.0        # what an OPEN trade on it holds of the float

    @property
    def funded(self) -> bool:
        return self.phase == "funded"


def need(k: float, stake: float, take: float, cost_pct: float,
         margin: float = 0.0) -> float:
    """What the float must be able to lose on one trade, margin included.

    A prop WIN is a hedge LOSS: `K x take`. Costs are paid on the stake either
    way. `cost_pct` is the share of the stop, in percent (2.3 = 2.3%)."""
    return k * (take + cost_pct / 100.0 * stake) + margin


def margin_for(k: float, stake: float, stop: float, price: float,
               leverage: float) -> float:
    """Hedge lots x contract x price / leverage, without knowing the contract.

    prop lots = (stake% x size) / (stop x contract); hedge lots = prop lots x
    K x 100 / size -- the size and the contract cancel, leaving the same
    expression the simulator uses (`marginFor`)."""
    if stop <= 0 or leverage <= 0 or price <= 0:
        return 0.0
    return stake * k * price / (stop * leverage)


def need_of(a: Account, cost_pct: float) -> float:
    return need(a.k, a.stake, a.take, cost_pct, a.margin)


def trades_left(a: Account) -> float:
    """Trades still to go before this account is done (simulator `left`).

    Its own stage at its planned risk x RR, then every stage after it. A
    funded account is nearest of all, since its payout ends it, so an
    evaluation is pushed back by 1e4."""
    if not a.live:
        return FAR
    per = max(1e-6, a.risk * a.rr)
    n = max(0.0, a.goal - a.progress) / per
    if a.funded:
        return n
    for target, step in a.later:
        n += target / max(1e-6, step)
    return 1e4 + n


def tight(accounts: list[Account], free: float, tight_at: float,
          cost_pct: float) -> bool:
    """The float is tight when it cannot cover `tight_at` x every live
    account's next trade (simulator `tight`)."""
    want = sum(need_of(a, cost_pct) for a in accounts if a.live and a.stake > 0)
    return want > 0 and free < want * tight_at


@dataclass
class RouteState:
    """What the previous signals left behind: the turns pointer and the
    capped rule's streak. `last` is the account that took the last signal."""
    last: int | None = None
    run: int = 0


def turns_order(accounts: list[Account], last: int | None) -> list[Account]:
    """Round robin, starting just after the account that traded last.

    The simulator keeps an index (`F.turn = last.i + 1`); live keeps the
    account id, because lineages come and go and an index would drift onto
    a different account. On a fixed list the two are the same order."""
    ids = sorted(accounts, key=lambda a: a.account_id)
    if last is None or not ids:
        return ids
    start = next((j for j, a in enumerate(ids) if a.account_id > last), 0)
    return ids[start:] + ids[:start]


def rank(accounts: list[Account], order: str, state: RouteState, *,
         free: float = 0.0, tight_at: float = 1.0, streak: int = 3,
         cost_pct: float = 2.3, rnd: random.Random | None = None
         ) -> tuple[list[Account], str]:
    """Every account in the order the rule offers it the trade, and the rule
    actually applied (adaptive resolves to turns or closest).

    Mirrors `rank` in hedge_engine.js line for line."""
    if order not in ORDERS:
        order = "turns"
    turns = turns_order(accounts, state.last)
    o = order
    if o == "adaptive":
        o = "closest" if tight(accounts, free, tight_at, cost_pct) else "turns"
    if o == "turns":
        return turns, o
    if o == "random":
        out = turns[:]
        r = rnd or random.Random()
        for i in range(len(out) - 1, 0, -1):
            j = int(r.random() * (i + 1))
            out[i], out[j] = out[j], out[i]
        return out, o

    def key(a: Account) -> float:
        if o == "funded-first":
            return 0 if a.live and a.funded else 1
        if o == "least-need":
            if not a.live:
                return 1e12
            return need_of(a, cost_pct) if a.stake > 0 else 1e11
        d = trades_left(a)
        return -d if (o == "spread" and d < FAR) else d

    out = [a for _, _, a in sorted(
        ((key(a), j, a) for j, a in enumerate(turns)),
        key=lambda t: (t[0], t[1]))]
    if o == "capped" and state.last is not None and state.run >= streak:
        hit = next((a for a in out if a.account_id == state.last), None)
        if hit is not None:
            out.remove(hit)
            out.append(hit)
    return out, o


@dataclass
class Pick:
    """One signal's routing: who takes it, and why every other one does not."""
    chosen: list[int]
    rule: str                     # the rule applied (adaptive resolved)
    tight: bool
    free: float                   # free float before this signal
    order: list[int]              # every account in the order offered
    needs: dict                   # account_id -> need of this signal on it
    why: dict                     # account_id -> reason it was not chosen
    missed: str | None = None     # 'float_short' | 'all_busy' | None


def pick(accounts: list[Account], candidates: dict[int, float], order: str,
         state: RouteState, *, free: float, tight_at: float = 1.0,
         streak: int = 3, cost_pct: float = 2.3, fanout: int = 1,
         override: int | None = None, rnd: random.Random | None = None
         ) -> Pick:
    """Offer one signal down the rule's order; the first `fanout` accounts
    that are candidates, flat, and whose need fits the free float take it.

    `candidates` maps each account that may take THIS signal (it passed every
    safety gate) to the need of this signal on it. Accounts outside it are
    still ranked -- a rule ranks the whole fleet -- but never chosen.

    `override` is the operator's pick for this one signal: offered first,
    still gated (contract 4.5: the trader may override, the gate still
    applies). Copies open together, so each one's need is held before the
    next is tested, as the simulator's `held` does."""
    ordered, rule = rank(accounts, order, state, free=free, tight_at=tight_at,
                         streak=streak, cost_pct=cost_pct, rnd=rnd)
    is_tight = tight(accounts, free, tight_at, cost_pct)
    if override is not None:
        first = [a for a in ordered if a.account_id == override]
        ordered = first + [a for a in ordered if a.account_id != override]
    chosen: list[int] = []
    why: dict[int, str] = {}
    held = 0.0
    want = max(1, int(fanout or 1))
    short = 0
    for a in ordered:
        if a.account_id not in candidates:
            continue
        if len(chosen) >= want:
            why[a.account_id] = "not_chosen"
            continue
        if a.busy:
            why[a.account_id] = "busy"
            continue
        n = candidates[a.account_id]
        if not (n < free - held):
            why[a.account_id] = "float_short"
            short += 1
            continue
        chosen.append(a.account_id)
        held += n
    missed = None
    if candidates and not chosen:
        missed = "float_short" if short else "all_busy"
    return Pick(chosen=chosen, rule=rule, tight=is_tight, free=free,
                order=[a.account_id for a in ordered],
                needs=dict(candidates), why=why, missed=missed)


def advance(state: RouteState, chosen: list[int]) -> RouteState:
    """The state after a signal: who traded last and for how long in a row
    (simulator `F.last` / `F.run`)."""
    if len(chosen) == 1:
        if state.last == chosen[0]:
            return RouteState(last=chosen[0], run=state.run + 1)
        return RouteState(last=chosen[0], run=1)
    if chosen:
        return RouteState(last=chosen[-1], run=0)
    return state


def deadlock_amount(accounts: list[Account], free: float,
                    cost_pct: float) -> float | None:
    """**"Float short: add $X"** (contract 4.9). Every live account blocked and
    nothing open that will bring money back: X is the smallest next-trade
    need minus the free float. None when it is not a deadlock."""
    live = [a for a in accounts if a.live and a.stake > 0]
    if not live or any(a.busy for a in accounts):
        return None
    needs = [need_of(a, cost_pct) for a in live]
    if any(n < free for n in needs):
        return None
    return max(0.0, min(needs) - free)
