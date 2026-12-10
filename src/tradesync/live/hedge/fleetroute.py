"""The live side of `fleetrules`: build the snapshot, route a signal, record it.

**Each signal goes to exactly ONE factory account** (the operator, 7 Dec
2026), chosen by the routing rule in the factory policy, among the accounts
that passed every copier safety gate, are flat, and whose need for THIS
signal fits the free float. Before v54 every eligible factory account got the
signal -- copy-all, the simulator's worst case on a shared float.

Called from `router.evaluate` (the one definition of a routing decision, so
`route`, `forecast` and `rehearse` all see it) and recorded from
`router.route`. The arithmetic is `fleetrules`, parity-tested against the
simulator.

**Hand-traded accounts are never refused.** This decides only what the COPIER
sends; a trade placed by hand is hedged like any other, and the dashboard
shows beforehand what it would need and whether the float carries it.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
from datetime import datetime

from tradesync.live.db import now
from tradesync.live.guards import safety
from tradesync.live.hedge import fleetrules as R
from tradesync.live.hedge import hedger

# The copier's word for each reason a factory account did not take a signal.
SKIP_NOT_CHOSEN = "factory_not_chosen"
SKIP_BUSY = "factory_busy"
SKIP_FLOAT_SHORT = "factory_float_short"
SKIP_SYMBOL_CAP = "factory_symbol_cap"
SKIP_FIRM_OPPOSITE = "factory_firm_opposite"
SKIP_FLOAT_UNKNOWN = "factory_float_unknown"
SKIP_NO_LEDGER = "factory_no_ledger"

REASON_LABEL = {
    SKIP_NOT_CHOSEN: "the routing rule gave this signal to another account",
    SKIP_BUSY: "already holds a position or a resting order",
    SKIP_FLOAT_SHORT: "the float cannot carry this trade's need",
    SKIP_SYMBOL_CAP: "enough factory trades are open on this symbol",
    SKIP_FIRM_OPPOSITE: "another account at this firm holds the opposite side",
    SKIP_FLOAT_UNKNOWN: "no fresh float reading - nothing is approved blind",
    SKIP_NO_LEDGER: "no hedge ledger, so nothing to size the hedge from",
}

#: Skips that are routing working as designed, not something to go and fix.
QUIET = frozenset({SKIP_NOT_CHOSEN, SKIP_BUSY})


# ---------------------------------------------------------------------------
# Small readers
# ---------------------------------------------------------------------------

def _f(v, default=0.0) -> float:
    try:
        return default if v is None else float(v)
    except (TypeError, ValueError):
        return default


def _col(row, name, default=None):
    try:
        v = row[name]
    except (IndexError, KeyError, TypeError):
        return default
    return default if v is None else v


def norm_symbol(sym) -> str:
    """One name for one instrument across brokers: XAUUSDm, XAUUSD.r and
    XAUUSD are the same gold. Letters and digits, upper case, the first six."""
    return re.sub(r"[^A-Z0-9]", "", str(sym or "").upper())[:6]


def contracts(pol: dict) -> dict[str, float]:
    """`symbol_contracts` -> {normalised symbol: contract size}. 100 unlisted,
    which is gold's, the only instrument this factory has traded."""
    out: dict[str, float] = {}
    for part in str(pol.get("symbol_contracts") or "").split(","):
        if ":" in part:
            a, b = part.split(":", 1)
            try:
                out[norm_symbol(a)] = float(b)
            except ValueError:
                continue
    return out


def reported_contracts(conn: sqlite3.Connection) -> dict[str, float]:
    """{normalised symbol: contract size} as the agents READ it off the
    broker -- every prop fill carries its symbol's `trade_contract_size`.

    **A GUESS OF 100 PRICED NASDAQ AS GOLD.** USTECm is 1 per lot, so a
    25-lot Nasdaq hedge was held at 105,230 of the float instead of ~1,036,
    and every other account read FLOAT SHORT on a float with 2,200 free."""
    out: dict[str, float] = {}
    try:
        rows = conn.execute(
            "SELECT json_extract(payload,'$.symbol') AS sym, "
            "       json_extract(payload,'$.contract_size') AS c "
            "  FROM factory_event "
            " WHERE kind IN ('PROP_ORDER_FILLED','PROP_ORDER_PLACED') "
            "   AND json_extract(payload,'$.contract_size') > 0 "
            " ORDER BY event_id").fetchall()
    except sqlite3.Error:
        return out
    for r in rows:
        out[norm_symbol(r[0])] = float(r[1])
    return out


def reported_values(conn: sqlite3.Connection) -> dict[str, float]:
    """{normalised symbol: account money per 1.00 of price per lot} from the
    hedge agent's heartbeat -- the broker's tick value, so it is right in any
    quote currency (a contract size is yen on GBPJPY)."""
    out: dict[str, float] = {}
    try:
        rows = conn.execute(
            "SELECT facts FROM factory_heartbeat WHERE role='hedge' "
            " ORDER BY last_ping DESC").fetchall()
    except sqlite3.Error:
        return out
    for r in reversed(rows):            # the newest heartbeat wins
        try:
            got = (json.loads(r[0] or "{}") or {}).get("value_per_price") or {}
        except (TypeError, ValueError):
            continue
        for sym, v in got.items():
            try:
                if float(v) > 0:
                    out[norm_symbol(sym)] = float(v)
            except (TypeError, ValueError):
                continue
    return out


def value_of(pol: dict, symbol, conn: sqlite3.Connection | None = None
             ) -> float:
    """Account money one lot makes or loses per 1.00 of price.

    The broker's own figure when the hedge agent has reported it; otherwise
    the contract size, which is the same thing only when the symbol is quoted
    in the account's currency (gold, US indices -- not GBPJPY)."""
    if conn is not None:
        key = norm_symbol(symbol)
        if key not in contracts(pol):
            got = reported_values(conn).get(key)
            if got:
                return got
    return contract_of(pol, symbol, conn)


def contract_of(pol: dict, symbol, conn: sqlite3.Connection | None = None
                ) -> float:
    """Typed `symbol_contracts` first, then what the broker reported, then
    gold's 100 -- the last only for a symbol nobody has traded yet."""
    key = norm_symbol(symbol)
    typed = contracts(pol)
    if key in typed:
        return typed[key]
    if conn is not None:
        got = reported_contracts(conn).get(key)
        if got:
            return got
    return 100.0


def _is_buy(order_type) -> bool | None:
    """MT5's numbering: even is a buy (0, 2, 4, 6), odd a sell."""
    try:
        return int(order_type) % 2 == 0
    except (TypeError, ValueError):
        s = str(order_type or "").lower()
        if "buy" in s:
            return True
        if "sell" in s:
            return False
        return None


def _age_seconds(stamp) -> float | None:
    if not stamp:
        return None
    try:
        t = datetime.fromisoformat(str(stamp).replace("Z", "").split("+")[0])
        return (datetime.fromisoformat(now()) - t).total_seconds()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# What is open
# ---------------------------------------------------------------------------

def in_flight(conn: sqlite3.Connection, account_id: int) -> bool:
    """A signal routed to this account whose trade is still live: copied, the
    master's signal still open, not withdrawn. Covers the seconds between the
    decision and the fill, and a resting order that has not filled."""
    return conn.execute(
        "SELECT 1 FROM routing_decision d JOIN signal s USING (signal_id) "
        " WHERE d.account_id=? AND d.decision='copy' "
        "   AND d.withdrawn_at IS NULL AND s.status='open' LIMIT 1",
        (account_id,)).fetchone() is not None


def open_trades(conn: sqlite3.Connection, pol: dict) -> dict[int, list[dict]]:
    """Every open factory trade, per account: what it is on, which way, and
    what it still holds of the float.

    Three records, because a trade shows up in them at different moments:
    the copier's decision (sent, maybe not filled), the copier's execution
    (filled on the terminal) and the factory's pair (mirrored). One position
    per account means one trade per account in practice; they are folded so
    a trade seen in two of them counts once."""
    out: dict[int, list[dict]] = {}
    cost = _f(pol.get("gate_cost_pct"), 2.3)
    # 1. Pairs: the hedge is on, so its own size says what it can lose.
    for r in conn.execute(
            "SELECT p.*, l.k_per_percent AS k_now, a.starting_balance AS size "
            "  FROM hedge_position p "
            "  JOIN prop_account a ON a.account_id = p.account_id "
            "  LEFT JOIN hedge_ledger l ON l.account_id = p.account_id "
            " WHERE p.state IN ('pending','open','closing') "
            "   AND p.account_id IS NOT NULL").fetchall():
        aid = int(r["account_id"])
        lots = _f(r["lots"])
        entry = _f(r["prop_entry"])
        tp, sl = _f(r["prop_tp"]), _f(r["prop_sl"])
        c = value_of(pol, r["symbol"], conn)
        win = lots * c * abs(tp - entry) if tp and entry else None
        risk = lots * c * abs(entry - sl) if sl and entry else 0.0
        if win is None:
            # No take profit on the prop side: assume the plan's RR.
            rr = _f(pol.get("plan_default_rr"), 2.0)
            win = risk * rr
        need = win + cost / 100.0 * risk
        out.setdefault(aid, []).append({
            "source": "pair", "symbol": norm_symbol(r["symbol"]),
            "buy": _is_buy(r["prop_side"]), "need": need,
            "ticket": r["prop_ticket"]})
    # 2. Copier executions with no pair yet (filled, not yet mirrored).
    for r in conn.execute(
            "SELECT e.account_id, e.symbol, e.order_type, e.master_ticket "
            "  FROM execution e WHERE e.status='open' "
            "   AND e.account_id IS NOT NULL").fetchall():
        aid = int(r["account_id"])
        if any(t["source"] == "pair" for t in out.get(aid, [])):
            continue
        out.setdefault(aid, []).append({
            "source": "execution", "symbol": norm_symbol(r["symbol"]),
            "buy": _is_buy(r["order_type"]), "need": None,
            "master_ticket": r["master_ticket"]})
    # 3. Decisions in flight: routed, the signal still open.
    for r in conn.execute(
            "SELECT d.account_id, d.factory_need, s.symbol, s.order_type, "
            "       s.master_ticket "
            "  FROM routing_decision d JOIN signal s USING (signal_id) "
            " WHERE d.decision='copy' AND d.withdrawn_at IS NULL "
            "   AND s.status='open'").fetchall():
        aid = int(r["account_id"])
        have = out.get(aid, [])
        if any(t["source"] == "pair" for t in have):
            continue
        ex = next((t for t in have if t["source"] == "execution"), None)
        if ex is not None:
            if ex["need"] is None:
                ex["need"] = r["factory_need"]
            continue
        out.setdefault(aid, []).append({
            "source": "decision", "symbol": norm_symbol(r["symbol"]),
            "buy": _is_buy(r["order_type"]), "need": r["factory_need"],
            "master_ticket": r["master_ticket"]})
    return out


# ---------------------------------------------------------------------------
# The snapshot
# ---------------------------------------------------------------------------

def _float(conn: sqlite3.Connection, pol: dict) -> dict:
    """The float's usable money, and whether it is known well enough to
    approve anything. A reading older than `gate_stale_seconds` approves
    nothing (contract 7.11): silence is not safety."""
    from tradesync.live.hedge import factory
    al = factory.allocation(conn, pol)
    hb = conn.execute("SELECT last_ping FROM factory_heartbeat "
                      " WHERE role='hedge' ORDER BY last_ping DESC LIMIT 1"
                      ).fetchone()
    age = _age_seconds(hb["last_ping"]) if hb else None
    stale_after = _f(pol.get("gate_stale_seconds"), 120.0)
    fresh = age is not None and age <= stale_after
    return {"usable": _f(al.get("usable_equity")),
            "known": bool(al.get("known")) and fresh,
            "age": age, "allocation": al}


def _last_geometry(conn: sqlite3.Connection) -> tuple[float, float]:
    """(price, stop distance) of the most recent signal that had a stop: the
    best estimate of a planned trade's margin when no signal is in hand."""
    r = conn.execute("SELECT price, sl FROM signal WHERE sl IS NOT NULL "
                     "   AND sl > 0 AND price > 0 "
                     " ORDER BY signal_id DESC LIMIT 1").fetchone()
    if r is None:
        return 0.0, 0.0
    return _f(r["price"]), abs(_f(r["price"]) - _f(r["sl"]))


def hedge_leverage(conn: sqlite3.Connection, pol: dict) -> float:
    """The hedge account's leverage, as its agent REPORTS it. The typed
    `gate_leverage` is only the fallback before the agent has said: a
    typed copy of a fact the broker states goes stale the day the tier
    changes, and the margin every "needs" includes would be priced on it."""
    from tradesync.live.hedge import factory
    try:
        got = float(factory._hedge_fact(conn, "leverage") or 0.0)
    except (TypeError, ValueError):
        got = 0.0
    return got if got > 0 else (_f(pol.get("gate_leverage"), 2000.0) or 2000.0)


def trim_buffer(conn: sqlite3.Connection) -> float:
    """The copier's `target_buffer_pct`: how far past the target an
    evaluation's take profit is trimmed to. 0 means it is not trimmed."""
    try:
        r = conn.execute("SELECT target_buffer_pct FROM fleet_policy "
                         " WHERE effective_to IS NULL "
                         " ORDER BY policy_id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        r = None
    return 0.2 if r is None or r[0] is None else max(0.0, float(r[0]))


def reward_cap(phase: str, climb_left: float, buffer_pct: float) -> float | None:
    """The most one trade can win on this account, in % of its base, or None
    for no cap.

    **Only an evaluation whose take profit is trimmed is capped.**
    `router.trimmed_tp` moves an evaluation's take profit to the target plus
    the buffer, so the trade cannot win (and the hedge cannot lose) past that.
    A FUNDED account is never trimmed -- profit past the payout target is
    real money at the split -- so its trade runs to the master's take profit
    and the hedge pays the whole move. Capping it at the climb left made
    "needs" ignore the R typed on the card and understate the float a funded
    trade can draw. With the buffer at 0 nothing is trimmed either."""
    if phase == "funded" or buffer_pct <= 0:
        return None
    return max(0.0, climb_left) + buffer_pct


def snapshot(conn: sqlite3.Connection, pol: dict | None = None) -> dict:
    """Every open lineage as `fleetrules.Account`, plus the free float.

    The next trade is the account's own: its risk is `prop_account.risk_pct`
    -- THE risk, the one the copier sizes with and Fleet shows -- and its R is
    `reserve_rr` typed on its card, else the policy's default RR. Capped by what is left: risk by the room to the line, reward
    by the climb to the target -- the simulator's `nextTrade`."""
    from tradesync.live.hedge import factory
    pol = pol or hedger.policy(conn)
    from tradesync.live.hedge import measure
    cost, cost_from = measure.cost_per_trade(conn, pol)
    lev = hedge_leverage(conn, pol)
    default_rr = _f(pol.get("plan_default_rr"), 2.0) or 2.0
    price, stop = _last_geometry(conn)
    buffer = trim_buffer(conn)
    trades = open_trades(conn, pol)
    flo = _float(conn, pol)

    accounts: list[R.Account] = []
    info: dict[int, dict] = {}
    for aid in hedger.open_lineages(conn):
        led = hedger.read_ledger(conn, aid)
        acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                            (aid,)).fetchone()
        if led is None or acct is None:
            continue
        firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (acct["firm_id"],)).fetchone()
        w = factory._where_it_stands(conn, acct, firm)
        k = 0.0 if led["revoked"] else _f(led["k_per_percent"])
        start = _f(acct["starting_balance"])
        typed_rr = _col(led, "reserve_rr")
        risk = _f(acct["risk_pct"], 1.0) if "risk_pct" in acct.keys() else 1.0
        rr = _f(typed_rr, None) if typed_rr is not None else default_rr
        risk = max(0.0, risk or 0.0)
        rr = max(0.0, rr or 0.0)
        # The routing lock that is somebody else's: a fail-line breach, a
        # refusal, an operator. Ours (the float-short hold) does not count.
        locked = bool(acct["routing_locked"]) and str(
            acct["routing_lock_reason"] or "") not in (
            safety.FLOAT_SHORT_LOCK_REASON,)
        live = bool(k > 0 and not w["ended"] and not locked)
        stake = min(risk, w["line_left"]) if live else 0.0
        cap = reward_cap(str(acct["phase"]), w["climb_left"], buffer)
        take = (stake * rr if cap is None else min(stake * rr, cap)) if live else 0.0
        if stake <= 1e-9 or take <= 1e-9:
            stake = take = 0.0
        later = []
        if acct["phase"] != "funded":
            nxt = hedger.firm_phase_next(firm, acct["phase"])
            while nxt and nxt != "funded":
                p = hedger.stage_params(conn, firm, nxt)
                later.append((float(p.target_points), max(1e-6, risk * rr)))
                nxt = hedger.firm_phase_next(firm, nxt)
        mine = trades.get(aid, [])
        open_need = sum(_f(t["need"]) for t in mine)
        a = R.Account(
            account_id=aid, phase=str(acct["phase"]), k=k,
            stake=stake, take=take, progress=w["bal_pct"], goal=w["target"],
            risk=risk, rr=rr, later=later, live=live, busy=bool(mine),
            margin=R.margin_for(k, stake, stop, price, lev),
            open_need=open_need)
        accounts.append(a)
        info[aid] = {"login": str(acct["broker_login"] or ""),
                     "firm_id": acct["firm_id"], "start": start,
                     "phase": acct["phase"], "typed": typed_rr is not None,
                     "climb_left": w["climb_left"], "line_left": w["line_left"],
                     "ended": w["ended"], "locked": locked,
                     "lock_reason": acct["routing_lock_reason"],
                     "trades": mine}
    floor = _f(pol.get("float_floor"), 0.0)
    held = sum(a.open_need for a in accounts)
    free = flo["usable"] - floor - held
    return {"accounts": accounts, "info": info, "free": free,
            "usable": flo["usable"], "floor": floor, "held": held,
            "known": flo["known"], "age": flo["age"], "trades": trades,
            "cost": cost, "cost_from": cost_from, "lev": lev, "policy": pol,
            "buffer": buffer}


def signal_need(a: R.Account, signal, risk_amount: float, tp_override,
                start: float, snap: dict) -> tuple[float, dict]:
    """What THIS signal would ask of the float on this account.

    stake = the risk the copier sized, in % of the account; take = stake x
    the signal's own reward to risk (the trimmed take profit when there is
    one), else the plan's RR. No cap here: an evaluation's take profit is
    already trimmed to its target (`tp_override`), and a funded one is not
    trimmed and runs to the master's. A stop limit opens at its LIMIT price,
    so that is the entry."""
    pol = snap["policy"]
    entry = _f(_col(signal, "stoplimit")) or _f(_col(signal, "price"))
    sl = _f(_col(signal, "sl"))
    tp = _f(tp_override) or _f(_col(signal, "tp"))
    stop = abs(entry - sl) if sl and entry else 0.0
    stake = risk_amount / start * 100.0 if start else 0.0
    if stop > 0 and tp:
        take = stake * abs(tp - entry) / stop
    else:
        take = stake * (a.rr or _f(pol.get("plan_default_rr"), 2.0))
    if not (stop > 0 and tp):
        # No take profit to measure from: the plan's RR, capped the way the
        # plan is.
        info = snap["info"].get(a.account_id, {})
        cap = reward_cap(str(info.get("phase") or a.phase),
                         _f(info.get("climb_left"), 0.0), snap.get("buffer", 0.2))
        if cap is not None:
            take = min(take, cap)
    margin = R.margin_for(a.k, stake, stop, entry, snap["lev"])
    n = R.need(a.k, stake, take, snap["cost"], margin)
    return n, {"stake": stake, "take": take, "margin": margin,
               "stop": stop, "entry": entry}


# ---------------------------------------------------------------------------
# Route state
# ---------------------------------------------------------------------------

def read_state(conn: sqlite3.Connection) -> tuple[R.RouteState, int | None]:
    r = conn.execute("SELECT * FROM factory_route_state WHERE id=1").fetchone()
    if r is None:
        return R.RouteState(), None
    return (R.RouteState(last=r["last_account"], run=int(r["run"] or 0)),
            r["override_account"])


def write_state(conn: sqlite3.Connection, st: R.RouteState, *,
                override=False, clear_override: bool = False) -> None:
    conn.execute(
        "INSERT INTO factory_route_state (id, last_account, run, updated_at) "
        "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
        "last_account=excluded.last_account, run=excluded.run, "
        "updated_at=excluded.updated_at", (st.last, st.run, now()))
    if clear_override:
        conn.execute("UPDATE factory_route_state SET override_account=NULL "
                     " WHERE id=1")


def set_override(conn: sqlite3.Connection, account_id, *,
                 actor: str = "dashboard") -> dict:
    """The operator's pick for the NEXT signal. Still gated."""
    aid = None if account_id in (None, "", 0, "0") else int(account_id)
    if aid is not None and aid not in hedger.open_lineages(conn):
        return {"ok": False, "error": f"account {aid} is not an open lineage"}
    st, _ = read_state(conn)
    write_state(conn, st)
    conn.execute("UPDATE factory_route_state SET override_account=? "
                 " WHERE id=1", (aid,))
    safety.audit(conn, actor, "factory.route_override", "factory_route_state",
                 1, after={"account_id": aid})
    return {"ok": True, "override_account": aid}


# ---------------------------------------------------------------------------
# Routing a signal
# ---------------------------------------------------------------------------

def route_signal(conn: sqlite3.Connection, verdicts: list[dict], signal,
                 factory_ids: set[int]) -> list[dict]:
    """Give the signal to ONE factory account; turn the others into skips.

    Called at the end of `router.evaluate`. Verdicts on ladder accounts are
    untouched. Under `factory_route_mode = shadow` the choice is computed and
    written on the verdicts (`factory_shadow`) while every copy stands;
    `off` returns them as they were (copy-all)."""
    pol = hedger.policy(conn)
    mode = str(pol.get("factory_route_mode") or "off")
    if mode not in ("on", "shadow"):
        return verdicts
    cands = [v for v in verdicts if v["account_id"] in factory_ids
             and v["decision"] == "copy"]
    if not cands:
        return verdicts
    try:
        out = _route(conn, verdicts, cands, signal, pol, mode)
        # Routing works again: a failure earlier is over. It used to stand
        # (critical, so /health degraded) until someone dismissed it.
        safety.clear_alert(conn, "factory_route_error")
        return out
    except Exception as exc:                                # noqa: BLE001
        # **A BUG HERE MUST NOT BECOME COPY-ALL.** The fallback keeps the
        # one rule that matters most -- one account per signal -- and says
        # loudly that the rest of the routing did not run.
        safety.raise_alert(
            conn, "factory_route_error", "critical",
            f"factory routing failed ({exc}); this signal went to account "
            f"{min(v['account_id'] for v in cands)} only, ungated",
            dedupe_key="factory_route_error")
        if mode == "on":
            keep = min(v["account_id"] for v in cands)
            for v in cands:
                if v["account_id"] != keep:
                    _skip(v, SKIP_NOT_CHOSEN, "routing error fallback")
        return verdicts


def _skip(v: dict, reason: str, detail: str | None = None) -> None:
    v["decision"] = "skip"
    v["reason"] = reason
    v["computed_volume"] = None
    v["computed_risk_pct"] = None
    v["tp_override"] = None
    if detail:
        v["detail"] = detail


def _route(conn, verdicts, cands, signal, pol, mode) -> list[dict]:
    snap = snapshot(conn, pol)
    by_id = {a.account_id: a for a in snap["accounts"]}
    sym = norm_symbol(_col(signal, "symbol")) if signal is not None else ""
    buy = _is_buy(_col(signal, "order_type")) if signal is not None else None
    cap = int(_f(pol.get("max_open_per_symbol"), 1) or 0)

    excluded: dict[int, tuple[str, str]] = {}
    if sym and cap > 0:
        open_here = sum(1 for ts in snap["trades"].values()
                        for t in ts if t["symbol"] == sym)
        if open_here >= cap:
            for v in cands:
                excluded[v["account_id"]] = (
                    SKIP_SYMBOL_CAP,
                    f"{open_here} factory trade(s) already open on {sym}; "
                    f"the limit is {cap}")
    # A firm forbids hedging between its own accounts: never the opposite
    # side of an instrument another account at the same firm holds.
    if sym and buy is not None:
        for v in cands:
            aid = v["account_id"]
            firm_id = snap["info"].get(aid, {}).get("firm_id")
            for other, ts in snap["trades"].items():
                if other == aid or snap["info"].get(other, {}).get(
                        "firm_id") != firm_id:
                    continue
                if any(t["symbol"] == sym and t["buy"] is not None
                       and t["buy"] != buy for t in ts):
                    excluded.setdefault(aid, (
                        SKIP_FIRM_OPPOSITE,
                        f"account {other} at the same firm holds the "
                        f"opposite side of {sym}"))

    needs: dict[int, float] = {}
    parts: dict[int, dict] = {}
    for v in cands:
        aid = v["account_id"]
        a = by_id.get(aid)
        if a is None:
            excluded.setdefault(aid, (SKIP_NO_LEDGER,
                                      REASON_LABEL[SKIP_NO_LEDGER]))
            continue
        if aid in excluded:
            continue
        start = _f(snap["info"][aid]["start"])
        if signal is not None:
            n, part = signal_need(a, signal, _f(v["computed_volume"]),
                                  v.get("tp_override"), start, snap)
        else:
            n, part = R.need_of(a, snap["cost"]), {}
        needs[aid] = n
        parts[aid] = part

    st, override = read_state(conn)
    if not snap["known"]:
        chosen_pick = R.Pick(chosen=[], rule=str(pol.get("routing")),
                             tight=False, free=snap["free"], order=[],
                             needs=needs, why={a: "float_unknown"
                                               for a in needs},
                             missed="float_unknown" if needs else None)
    else:
        seed = int(_col(signal, "signal_id") or 0) if signal is not None else 0
        chosen_pick = R.pick(
            snap["accounts"], needs, str(pol.get("routing") or "adaptive"),
            st, free=snap["free"], tight_at=_f(pol.get("tight_at"), 1.0),
            streak=int(_f(pol.get("route_streak"), 3)),
            cost_pct=snap["cost"], fanout=int(_f(pol.get("route_fanout"), 1)),
            override=override, rnd=random.Random(seed))

    rank_of = {aid: j + 1 for j, aid in enumerate(chosen_pick.order)}
    summary = {"rule": chosen_pick.rule, "tight": chosen_pick.tight,
               "free": round(chosen_pick.free, 2), "mode": mode,
               "chosen": chosen_pick.chosen, "missed": chosen_pick.missed,
               "override": override, "order": chosen_pick.order,
               "known": snap["known"]}
    if not cands:
        return verdicts
    if chosen_pick.missed is None and not chosen_pick.chosen and excluded:
        chosen_pick.missed = next(iter(excluded.values()))[0]
        summary["missed"] = chosen_pick.missed

    for v in cands:
        aid = v["account_id"]
        v["factory_route"] = summary
        v["factory_need"] = round(needs[aid], 2) if aid in needs else None
        v["factory_free"] = round(chosen_pick.free, 2)
        v["factory_rule"] = chosen_pick.rule
        v["factory_rank"] = rank_of.get(aid)
        v["factory_shadow"] = (chosen_pick.chosen[0]
                               if chosen_pick.chosen else None)
        if mode == "shadow":
            continue
        if aid in chosen_pick.chosen:
            p = parts.get(aid, {})
            v["detail"] = (
                f"routed by {R.ORDER_LABEL.get(chosen_pick.rule, chosen_pick.rule)}"
                + (" (float tight)" if chosen_pick.tight else "")
                + f": need {needs[aid]:,.2f} of {chosen_pick.free:,.2f} free"
                + (f", risk {p['stake']:.2f}% to make {p['take']:.2f}%"
                   if p else ""))
            continue
        if aid in excluded:
            reason, detail = excluded[aid]
            _skip(v, reason, detail)
            continue
        why = chosen_pick.why.get(aid, "not_chosen")
        if why == "busy":
            _skip(v, SKIP_BUSY, REASON_LABEL[SKIP_BUSY])
        elif why == "float_short":
            _skip(v, SKIP_FLOAT_SHORT,
                  f"needs {needs.get(aid, 0):,.2f} and {chosen_pick.free:,.2f} "
                  f"is free (float less floor less every open trade's need)")
        elif why == "float_unknown":
            _skip(v, SKIP_FLOAT_UNKNOWN, REASON_LABEL[SKIP_FLOAT_UNKNOWN])
        else:
            to = chosen_pick.chosen[0] if chosen_pick.chosen else None
            _skip(v, SKIP_NOT_CHOSEN,
                  f"went to account {to}" if to else
                  REASON_LABEL[SKIP_NOT_CHOSEN])
    return verdicts


def record(conn: sqlite3.Connection, signal_id: int,
           verdicts: list[dict]) -> dict | None:
    """After the verdicts are written: move the turns pointer, spend the
    override, and record a signal nobody could take (and a deadlock)."""
    summary = next((v.get("factory_route") for v in verdicts
                    if v.get("factory_route")), None)
    if summary is None:
        return None
    if summary["mode"] == "on":
        st, _ = read_state(conn)
        if summary["chosen"]:
            write_state(conn, R.advance(st, summary["chosen"]),
                        clear_override=True)
            safety.clear_alert(conn, "factory_deadlock")
    if summary["missed"]:
        needs = [v.get("factory_need") for v in verdicts
                 if v.get("factory_route") and v.get("factory_need") is not None]
        min_need = min(needs) if needs else None
        conn.execute(
            "INSERT INTO factory_missed (signal_id, at_ts, reason, free, "
            " min_need, detail) VALUES (?,?,?,?,?,?)",
            (signal_id, now(), summary["missed"], summary["free"], min_need,
             json.dumps({"rule": summary["rule"], "mode": summary["mode"],
                         "order": summary["order"]})))
        if summary["mode"] == "on":
            safety.raise_alert(
                conn, "factory_missed", "warn",
                f"signal {signal_id} went to no factory account: "
                + {"float_short": "the float could not carry it",
                   "all_busy": "every account already holds a trade",
                   "float_unknown": "the float reading is stale",
                   }.get(summary["missed"], summary["missed"].replace("_", " ")),
                dedupe_key=f"factory_missed:{signal_id}", once=True,
                detail={"free": summary["free"], "min_need": min_need})
            check_deadlock(conn)
    return summary


def check_deadlock(conn: sqlite3.Connection, snap: dict | None = None) -> float | None:
    """**"Float short: add $X"** (contract 4.9). Raised critical while every
    live account's next trade is too big for the free float and nothing open
    will bring money back; cleared the moment that stops being true."""
    snap = snap or snapshot(conn)
    if not snap["known"]:
        return None
    x = R.deadlock_amount(snap["accounts"], snap["free"], snap["cost"])
    if x is None:
        safety.clear_alert(conn, "factory_deadlock")
        return None
    safety.raise_alert(
        conn, "factory_deadlock", "critical",
        f"Float short: add ${x:,.2f}. No factory account's next trade fits "
        f"the {snap['free']:,.2f} free and nothing open will bring money "
        f"back. Nothing is traded unhedged to break it.",
        dedupe_key="factory_deadlock",
        detail={"add": round(x, 2), "free": round(snap["free"], 2)})
    return x


# ---------------------------------------------------------------------------
# The dashboard's card
# ---------------------------------------------------------------------------

def card(conn: sqlite3.Connection) -> dict:
    """Who would take the NEXT signal, and what every account's next trade
    would need -- for the copier and for a trade placed by hand alike."""
    pol = hedger.policy(conn)
    snap = snapshot(conn, pol)
    st, override = read_state(conn)
    accounts = snap["accounts"]
    needs = {a.account_id: R.need_of(a, snap["cost"]) for a in accounts
             if a.live and a.stake > 0}
    rule = str(pol.get("routing") or "adaptive")
    p = R.pick(accounts, needs, rule, st, free=snap["free"],
               tight_at=_f(pol.get("tight_at"), 1.0),
               streak=int(_f(pol.get("route_streak"), 3)),
               cost_pct=snap["cost"],
               fanout=int(_f(pol.get("route_fanout"), 1)),
               override=override, rnd=random.Random(0))
    rank_of = {aid: j + 1 for j, aid in enumerate(p.order)}
    took = drawn(conn)
    from tradesync.live.hedge import rules as rules_mod
    try:
        standing = rules_mod.all_rules(conn)
    except Exception as exc:                        # noqa: BLE001
        standing = {}
        print(f"[fleetroute] rules failed: {exc}")
    rows = []
    for a in sorted(accounts, key=lambda a: rank_of.get(a.account_id, 99)):
        inf = snap["info"][a.account_id]
        n = needs.get(a.account_id)
        rows.append({
            "account_id": a.account_id, "login": inf["login"],
            "phase": a.phase, "live": a.live, "busy": a.busy,
            "k": round(a.k, 2), "risk_pct": round(a.risk, 4),
            "rr": round(a.rr, 3), "typed": inf["typed"],
            "stake_pct": round(a.stake, 4), "take_pct": round(a.take, 4),
            "start": inf["start"],
            "risk_money": round(inf["start"] * a.stake / 100.0, 2),
            "hedge_gain": round(a.k * a.stake, 2),
            "hedge_cost": round(a.k * a.take, 2),
            "margin": round(a.margin, 2),
            "need": None if n is None else round(n, 2),
            "fits": bool(snap["known"] and n is not None and n < snap["free"]),
            "short_by": (None if n is None or n < snap["free"]
                         else round(n - snap["free"], 2)),
            "open_need": round(a.open_need, 2),
            "trades_left": (None if R.trades_left(a) >= R.FAR
                            else round(R.trades_left(a) % 1e4, 3)),
            "rank": rank_of.get(a.account_id),
            "next": a.account_id in p.chosen,
            "why": p.why.get(a.account_id),
            "ended": inf["ended"], "locked": inf["locked"],
            "lock_reason": inf["lock_reason"],
            "climb_left": round(inf["climb_left"], 4),
            "line_left": round(inf["line_left"], 4),
            "open": [{k: t[k] for k in ("source", "symbol", "need")}
                     for t in inf["trades"]],
            "drawn": took.get(a.account_id, {}).get("drawn"),
            "hedge_net": took.get(a.account_id, {}).get("net"),
            "dd_kind": (standing.get(a.account_id) or {}).get(
                "rules", {}).get("dd_kind"),
            "rules": standing.get(a.account_id),
        })
    missed = [dict(r) for r in conn.execute(
        "SELECT m.signal_id, m.at_ts, m.reason, m.free, m.min_need, s.symbol "
        "  FROM factory_missed m LEFT JOIN signal s ON s.signal_id = m.signal_id "
        " ORDER BY m.id DESC LIMIT 10").fetchall()]
    week = conn.execute(
        "SELECT COUNT(*) FROM factory_missed "
        " WHERE at_ts >= datetime('now','-7 days')").fetchone()[0]
    restrikes = [dict(r) for r in conn.execute(
        "SELECT account_id, stage, at_ts, kind, old_k, new_k, line, owed, "
        "       applied FROM hedge_restrike ORDER BY id DESC LIMIT 10"
    ).fetchall()]
    # The last signal a factory account actually took, for the summary.
    last_routed = conn.execute(
        "SELECT d.account_id, d.decided_at, s.symbol, d.factory_need "
        "  FROM routing_decision d JOIN signal s ON s.signal_id = d.signal_id "
        " WHERE d.decision = 'copy' AND d.factory_need IS NOT NULL "
        " ORDER BY d.decided_at DESC LIMIT 1").fetchone()
    dl = R.deadlock_amount(accounts, snap["free"], snap["cost"]) \
        if snap["known"] else None
    return {
        "ok": True, "mode": str(pol.get("factory_route_mode")),
        "routing": rule, "rule_now": p.rule, "tight": p.tight,
        "orders": [{"value": o, "label": R.ORDER_LABEL[o]} for o in R.ORDERS],
        "tight_at": _f(pol.get("tight_at"), 1.0),
        "streak": int(_f(pol.get("route_streak"), 3)),
        "fanout": int(_f(pol.get("route_fanout"), 1)),
        "floor": snap["floor"], "cost_pct": snap["cost"],
        "cost_from": snap.get("cost_from"),
        "usable": round(snap["usable"], 2), "held": round(snap["held"], 2),
        "free": round(snap["free"], 2), "known": snap["known"],
        "float_age": snap["age"],
        "next": p.chosen[0] if p.chosen else None,
        "override": override, "last": st.last, "run": st.run,
        "accounts": rows, "missed": missed, "missed_week": week,
        "deadlock_add": None if dl is None else round(dl, 2),
        "restrikes": restrikes,
        "last_routed": dict(last_routed) if last_routed else None,
        "restrike_mode": ("auto" if str(pol.get("restrike_mode")) == "on"
                          else str(pol.get("restrike_mode"))),
        "trailing_accounts": sum(1 for r in rows
                                 if (r["dd_kind"] or "static") != "static"),
        "max_open_per_symbol": int(_f(pol.get("max_open_per_symbol"), 1)),
    }


def set_plan(conn: sqlite3.Connection, body: dict, *,
             actor: str = "dashboard") -> dict:
    """The next trade's risk and RR for one account, typed on its card.

    **ONE RISK.** The risk is the account's own `prop_account.risk_pct`,
    written through `control.account_risk` -- the same value the copier
    sizes the next order with and Fleet shows, so changing it here changes it
    there and the other way round. It used to be saved as a separate "plan"
    (`reserve_risk_pct`) that only the factory read, so the card and the
    order that went out could disagree. The RR has no other home; it stays
    on the ledger (`reserve_rr`). Routing, the reservation and "needs" all
    read these two."""
    try:
        aid = int(body.get("account_id"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "account_id is required"}
    if aid not in hedger.open_lineages(conn):
        return {"ok": False, "error": f"account {aid} is not an open lineage"}
    clear = bool(body.get("clear"))
    try:
        risk = None if clear else abs(float(body.get("risk_pct")))
        rr = None if clear else abs(float(body.get("rr")))
    except (TypeError, ValueError):
        return {"ok": False, "error": "type the risk % and the RR"}
    if not clear and (not risk or not rr or risk > 50 or rr > 50):
        return {"ok": False, "error": "risk and RR must be above 0 (and sane)"}
    if not clear:
        from tradesync.live.copier import control
        cur = conn.execute("SELECT risk_pct FROM prop_account WHERE account_id=?",
                           (aid,)).fetchone()
        if cur is None or abs(_f(cur[0], 0.0) - risk) > 1e-12:
            moved = control.account_risk(conn, aid, risk, actor=actor)
            if not moved.get("ok", True):
                return {"ok": False, "error": moved.get("error", "risk refused")}
    conn.execute(
        "UPDATE hedge_ledger SET reserve_risk_pct=NULL, reserve_rr=?, "
        "       reserve_mode=?, reserve_pct=NULL, updated_at=? "
        " WHERE account_id=?",
        (rr, None if clear else "trade", now(), aid))
    safety.audit(conn, actor, "factory.plan", "hedge_ledger", aid,
                 after={"rr": rr})
    return {"ok": True, "account_id": aid, "risk_pct": risk, "rr": rr}


# ---------------------------------------------------------------------------
# Buying the next challenge (contract 4.6)
# ---------------------------------------------------------------------------

def admission(conn: sqlite3.Connection, firm, stage: str, *, sunk: float,
              start: float, risk_pct: float | None = None) -> dict:
    """Would the float carry this challenge's FIRST trade on top of every
    open one? The simulator's `admits`. Answered for the purchase dialog
    always; refused on only when `admit_next_trade` is on."""
    pol = hedger.policy(conn)
    q = hedger.quote(conn, firm, stage, sunk_cost=sunk, start_balance=start)
    p = hedger.stage_params(conn, firm, stage)
    risk = float(risk_pct) if risk_pct else 1.0
    rr = _f(pol.get("plan_default_rr"), 2.0) or 2.0
    stake = min(risk, p.mll_points)
    take = min(stake * rr, p.target_points if stage != "funded" else stake * rr)
    price, stop = _last_geometry(conn)
    lev = hedge_leverage(conn, pol)
    from tradesync.live.hedge import measure
    need = R.need(q["k_per_percent"], stake, take, measure.cost_per_trade(conn, pol)[0],
                  R.margin_for(q["k_per_percent"], stake, stop, price, lev))
    snap = snapshot(conn, pol)
    fits = bool(snap["known"] and need < snap["free"])
    return {"need": round(need, 2), "free": round(snap["free"], 2),
            "known": snap["known"], "fits": fits,
            "enforced": bool(pol.get("admit_next_trade")),
            "risk_pct": stake, "rr": rr, "k_per_percent": q["k_per_percent"],
            "short_by": None if fits else round(max(0.0, need - snap["free"]), 2)}


# ---------------------------------------------------------------------------
# What each account has drawn from the float (contract 4.7, 4.8)
# ---------------------------------------------------------------------------

def drawn(conn: sqlite3.Connection) -> dict[int, dict]:
    """Per open lineage: what its hedges have taken out of the float, net.

    The hedge loses while a prop account climbs, so a lineage on its way to a
    payout has DRAWN on the shared float; one that died has had its hedge pay
    out and returned money. **A payout first refills what its lineage drew**,
    the rest is the bankroll's -- the simulator's `land`. Nothing moves money
    by itself: the dashboard offers the transfer, a person makes it.
    """
    out: dict[int, dict] = {}
    for aid in hedger.open_lineages(conn):
        r = conn.execute(
            "SELECT COALESCE(SUM(realised_pnl),0) pnl, "
            "       COALESCE(SUM(exec_cost),0) cost, COUNT(*) n "
            "  FROM hedge_position WHERE account_id=? AND state='closed'",
            (aid,)).fetchone()
        net = _f(r["pnl"]) - _f(r["cost"])
        out[aid] = {"net": round(net, 2), "drawn": round(max(0.0, -net), 2),
                    "returned": round(max(0.0, net), 2), "pairs": int(r["n"])}
    return out


def refill(conn: sqlite3.Connection, account_id: int, payout_net: float) -> dict:
    """How a payout of `payout_net` splits: back to the float first, up to
    what this lineage drew, and the rest to the bankroll."""
    d = drawn(conn).get(int(account_id), {"drawn": 0.0})
    back = round(min(max(0.0, payout_net), d["drawn"]), 2)
    return {"drawn": d["drawn"], "to_float": back,
            "to_bankroll": round(max(0.0, payout_net) - back, 2)}
