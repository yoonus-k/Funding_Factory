"""The four numbers that size the float, measured on the live record.

Contract section 8: cost per trade, refusal rate, gap size and payout lag
"decide the float more than anything else. Until measured, the simulator's
defaults stand and are labelled as defaults." This measures them, says how
many samples each rests on, and hands them to the simulator in the form its
"From the live box" box reads -- so the next float is sized on this box's
own trading rather than on a default.

Read-only. A figure with no sample is None, never 0: 0 refusals measured on
three trades and 0 refusals on three hundred are different answers.
"""
from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timedelta

from tradesync.live.copier import fleet
from tradesync.live.db import now
from tradesync.live.hedge import hedger, trades
from tradesync.live.hedge.fleetroute import contract_of


def _since(days: int) -> str:
    return (datetime.fromisoformat(now()) - timedelta(days=days)).isoformat()


def _med(xs):
    return round(statistics.median(xs), 3) if xs else None


def _costs(conn: sqlite3.Connection, pol: dict, since: str) -> list[float]:
    """What each round turn cost the hedge, as % of the hedge's own money at
    the stop."""
    out = []
    for r in conn.execute(
            "SELECT symbol, lots, prop_entry, prop_sl, exec_cost "
            "  FROM hedge_position WHERE state='closed' AND closed_at >= ? "
            "   AND lots > 0 AND prop_sl IS NOT NULL AND prop_entry IS NOT NULL",
            (since,)).fetchall():
        at_stop = float(r["lots"]) * contract_of(pol, r["symbol"], conn) * abs(
            float(r["prop_entry"]) - float(r["prop_sl"]))
        if at_stop > 0:
            out.append(abs(float(r["exec_cost"] or 0.0)) / at_stop * 100.0)
    return out


# Below this many round turns the typed `gate_cost_pct` stands.
COST_MIN_SAMPLES = 20


def cost_per_trade(conn: sqlite3.Connection, pol: dict, *, days: int = 90
                   ) -> tuple[float, str]:
    """**ONE COST PER TRADE.** The measured median once there are enough
    round turns, else the typed `gate_cost_pct` -- labelled which. Routing's
    "needs" and Economics -> Measured live read this same figure; routing
    used to use the typed one for ever, beside a measurement that said
    otherwise."""
    costs = _costs(conn, pol, _since(days))
    if len(costs) >= COST_MIN_SAMPLES:
        return round(statistics.median(costs), 3), "measured"
    typed = pol.get("gate_cost_pct")
    return (2.3 if typed is None else float(typed)), "typed"


def measured(conn: sqlite3.Connection, *, days: int = 90) -> dict:
    pol = hedger.policy(conn)
    since = _since(days)

    # 1. Cost per trade, % of the stop: `_costs`.
    costs = _costs(conn, pol, since)

    # 2. Refused hedges, as a share of every pair.
    n_pairs = conn.execute(
        "SELECT COUNT(*) FROM hedge_position WHERE opened_at >= ? "
        "   AND state NOT IN ('never_filled')", (since,)).fetchone()[0]
    n_refused = conn.execute(
        "SELECT COUNT(*) FROM hedge_position WHERE opened_at >= ? "
        "   AND state='refused'", (since,)).fetchone()[0]

    # 3. Gaps: losing prop trades that closed beyond their stop.
    losses = gaps = 0
    excess = []
    days_traded: set[str] = set()
    closed = 0
    for t in trades.rows(conn):
        p = t["prop"]
        if not t["closed_at"] or str(t["closed_at"]) < since:
            continue
        closed += 1
        days_traded.add(fleet.trading_day(str(t["closed_at"]), 0))
        if p["net"] is None or p["net"] >= 0 or not (p["entry"] and p["sl"]
                                                     and p["exit"]):
            continue
        stop = abs(float(p["entry"]) - float(p["sl"]))
        if stop <= 0:
            continue
        losses += 1
        over = (abs(float(p["exit"]) - float(p["entry"])) - stop) / stop
        if over > 0.02:
            gaps += 1
            excess.append(over * 100.0)

    # 4. Payout lag: requested to received, days.
    lags = []
    for r in conn.execute(
            "SELECT requested_at, received_at FROM payout_request "
            " WHERE received_at IS NOT NULL").fetchall():
        try:
            a = datetime.fromisoformat(str(r["requested_at"]).split("+")[0])
            b = datetime.fromisoformat(str(r["received_at"]).split("+")[0])
            lags.append((b - a).total_seconds() / 86400.0)
        except ValueError:
            continue

    allowances = [float(r[0]) for r in conn.execute(
        "SELECT friction_allowance FROM hedge_ledger "
        " WHERE friction_allowance IS NOT NULL")]

    out = {
        "days": days,
        "cost_pct": _med(costs), "cost_n": len(costs),
        "refuse_pct": (round(n_refused / n_pairs * 100.0, 2)
                       if n_pairs else None), "refuse_n": n_pairs,
        "gap_chance_pct": (round(gaps / losses * 100.0, 2)
                           if losses else None),
        "gap_size_pct": (round(statistics.mean(excess), 1)
                         if excess else None), "gap_n": losses,
        "payout_lag_days": _med(lags), "payout_n": len(lags),
        "trades_per_day": (round(closed / len(days_traded), 2)
                           if days_traded else None),
        "trades_n": closed,
        "allowance_points": _med(allowances),
    }
    # What the simulator's "From the live box" box reads: only what was
    # measured, so a default it already has is not overwritten with nothing.
    t = {}
    if out["cost_pct"] is not None:
        t["cost"] = out["cost_pct"]
    if out["refuse_pct"] is not None:
        t["refuse"] = out["refuse_pct"]
    if out["gap_chance_pct"] is not None:
        t["gapChance"] = out["gap_chance_pct"]
    if out["gap_size_pct"] is not None:
        t["gapSize"] = out["gap_size_pct"]
    funded = ({"payLag": round(out["payout_lag_days"])}
              if out["payout_lag_days"] is not None else {})
    out["simulator"] = {"source": "live", "measured_at": now(),
                        "t": t, "funded": funded}
    return out
