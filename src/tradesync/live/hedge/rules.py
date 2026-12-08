"""Where each account stands against the rules its firm fails accounts on.

Read-only. For the stage an account is in now: its consistency score (by
trading day or by closed trade, as the firm counts it), the trading days it
has against the minimum, the days left before a time limit, the firm's cap on
risk per trade against the account's own plan, the day cap, and how far into
the payout cycle a funded account is.

The figures come from the trade record (`trades.rows`), the prop leg's own
settled deal, so a rule is judged on the same profit the firm sees.

**Consistency** is the most one unit may be of the stage's total profit:
`best unit / total profit`. Over the limit, the account must make more in
OTHER units before it may pass or be paid: `best / limit - total` more.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from tradesync.live.copier import fleet
from tradesync.live.db import now
from tradesync.live.hedge import hedger, trades

_CACHE: dict = {"key": None, "rows": None}


def _rows(conn: sqlite3.Connection) -> list[dict]:
    """The trade record, rebuilt only when something new has happened."""
    key = conn.execute(
        "SELECT (SELECT MAX(event_id) FROM factory_event), "
        "       (SELECT COUNT(*) FROM execution_close), "
        "       (SELECT COUNT(*) FROM hedge_position)").fetchone()
    key = tuple(key)
    if _CACHE["key"] != key or _CACHE["rows"] is None:
        _CACHE["rows"] = trades.rows(conn)
        _CACHE["key"] = key
    return _CACHE["rows"]


def _col(row, name, default=None):
    try:
        v = row[name]
    except (IndexError, KeyError, TypeError):
        return default
    return default if v is None else v


def _days_between(a: str | None, b: str | None) -> float | None:
    try:
        ta = datetime.fromisoformat(str(a).replace("Z", "").split("+")[0])
        tb = datetime.fromisoformat(str(b).replace("Z", "").split("+")[0])
    except (TypeError, ValueError):
        return None
    return (tb - ta).total_seconds() / 86400.0


def firm_rules(firm, phase: str) -> dict:
    """The firm's rules for one phase, with each fallback applied once."""
    funded = phase == "funded"
    cons = _col(firm, "funded_consistency_pct" if funded
                else "eval_consistency_pct")
    if cons is None:
        cons = _col(firm, "consistency_max_day_pct")
    min_days = _col(firm, "funded_min_trading_days") if funded else None
    if min_days is None and not funded:
        min_days = _col(firm, "min_trading_days")
    return {
        "consistency_pct": float(cons) if cons else None,
        "consistency_basis": str(_col(firm, "consistency_basis", "day") or "day"),
        "min_days": int(min_days) if min_days else None,
        "max_days": (int(_col(firm, "eval_max_days")) if not funded
                     and _col(firm, "eval_max_days") else None),
        "max_risk_pct": _col(firm, "funded_max_risk_pct" if funded
                             else "eval_max_risk_pct"),
        "day_cap_pct": _col(firm, "day_cap_pct"),
        "daily_loss_pct": _col(firm, "daily_loss_pct"),
        "payout_cycle_days": (_col(firm, "payout_cycle_days") if funded else None),
        "payout_lag_days": (_col(firm, "payout_lag_days") if funded else None),
        "dd_kind": hedger.dd_kind(firm, phase),
    }


def account_rules(conn: sqlite3.Connection, account_id: int,
                  rows: list[dict] | None = None) -> dict | None:
    acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                        (account_id,)).fetchone()
    if acct is None:
        return None
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (acct["firm_id"],)).fetchone()
    if firm is None:
        return None
    phase = str(acct["phase"])
    r = firm_rules(firm, phase)
    stage = hedger.open_stage(conn, account_id)
    since = stage["opened_at"] if stage is not None else None
    start = float(acct["starting_balance"] or 0.0)
    hour = _col(firm, "daily_reset_hour_utc", 0)

    mine = [t for t in (rows if rows is not None else _rows(conn))
            if t["account_id"] == account_id and t["prop"]["net"] is not None
            and t["closed_at"] and (since is None or str(t["closed_at"]) >= str(since))]
    by_day: dict[str, float] = {}
    for t in mine:
        d = fleet.trading_day(str(t["closed_at"]), hour)
        by_day[d] = by_day.get(d, 0.0) + float(t["prop"]["net"])
    total = sum(by_day.values())
    units = (list(by_day.values()) if r["consistency_basis"] == "day"
             else [float(t["prop"]["net"]) for t in mine])
    best = max(units) if units else 0.0

    # The score is shown for EVERY account, with or without a firm limit:
    # "how much of this stage's profit is one day" is worth knowing before a
    # firm with the rule is bought, and a blank tile reads as "not tracked".
    limit = float(r["consistency_pct"]) if r["consistency_pct"] else None
    score = (best / total * 100.0) if total > 0 and best > 0 else None
    need_total = best / (limit / 100.0) if (limit and best > 0) else 0.0
    if r["consistency_basis"] == "day":
        series = sorted(by_day.items())
    else:
        series = [(str(t["closed_at"])[:16], float(t["prop"]["net"]))
                  for t in sorted(mine, key=lambda t: str(t["closed_at"]))]
    cons = {"limit_pct": limit, "basis": r["consistency_basis"],
            "score_pct": None if score is None else round(score, 2),
            "best": round(best, 2), "total": round(total, 2),
            "units": len(units),
            "ok": limit is None or score is None or score <= limit + 1e-9,
            "more_needed": (round(max(0.0, need_total - total), 2)
                            if limit else None),
            "series": [{"at": k, "net": round(v, 2)} for k, v in series[-40:]]}

    today = fleet.trading_day(now(), hour)
    days_done = len(by_day)
    age = _days_between(since, now()) if since else None
    out = {
        "account_id": account_id, "phase": phase, "rules": r,
        "consistency": cons,
        "trading_days": {"done": days_done, "min": r["min_days"],
                         "ok": not r["min_days"] or days_done >= r["min_days"]},
        "time_limit": None, "max_risk": None, "day_cap": None, "payout": None,
        "stage_profit": round(total, 2),
        "stage_profit_pct": round(total / start * 100.0, 3) if start else None,
        "today_profit": round(by_day.get(today, 0.0), 2),
    }
    if r["max_days"] and age is not None:
        out["time_limit"] = {"days": r["max_days"], "used": round(age, 1),
                             "left": round(r["max_days"] - age, 1),
                             "ok": age < r["max_days"]}
    if r["max_risk_pct"]:
        # The one risk, the one the copier sizes with.
        plan = float(_col(acct, "risk_pct", 1.0) or 1.0)
        out["max_risk"] = {"limit_pct": float(r["max_risk_pct"]),
                           "plan_pct": plan,
                           "ok": plan <= float(r["max_risk_pct"]) + 1e-9}
    if r["day_cap_pct"]:
        p = hedger.stage_params(conn, firm, phase)
        cap = p.target_points * float(r["day_cap_pct"]) / 100.0 * start / 100.0
        out["day_cap"] = {"cap": round(cap, 2),
                          "today": out["today_profit"],
                          "left": round(cap - out["today_profit"], 2),
                          "ok": out["today_profit"] <= cap + 1e-6}
    if phase == "funded" and r["payout_cycle_days"] and age is not None:
        out["payout"] = {"cycle_days": int(r["payout_cycle_days"]),
                         "used": round(age, 1),
                         "left": round(max(0.0, r["payout_cycle_days"] - age), 1),
                         "lag_days": r["payout_lag_days"]}
    warn = []
    if cons["limit_pct"] and not cons["ok"]:
        warn.append(f"consistency {cons['score_pct']:.1f}% is over the "
                    f"{cons['limit_pct']:g}% rule: make {cons['more_needed']:,.2f} "
                    f"more on other {'days' if cons['basis'] == 'day' else 'trades'}")
    if not out["trading_days"]["ok"]:
        warn.append(f"{days_done} of {r['min_days']} trading days")
    if out["time_limit"] and out["time_limit"]["left"] < 3:
        warn.append(f"{out['time_limit']['left']:.1f} days left")
    if out["max_risk"] and not out["max_risk"]["ok"]:
        warn.append(f"the plan risks {out['max_risk']['plan_pct']:g}% against "
                    f"the firm's {out['max_risk']['limit_pct']:g}% cap")
    if out["day_cap"] and not out["day_cap"]["ok"]:
        warn.append("today is over the firm's day cap")
    # **ONE LOSS PAST THE DAILY LINE KILLS THE ACCOUNT ON THE WRONG RULE.**
    # K is sized so a fall to the MAX-LOSS line returns the fee. A trade that
    # risks more than the daily limit fails the account at the daily line
    # first, short of max loss, so the hedge returns only that share of it.
    # 9 Dec: 5% risk against a 2.5% daily limit on a 5% max loss -- a loss
    # would have recovered half the fee, and nothing said so.
    risk = float(_col(acct, "risk_pct", 0.0) or 0.0)
    daily = float(r["daily_loss_pct"] or 0.0)
    if daily > 0 and risk >= daily - 1e-9:
        warn.append(f"one loss at {risk:g}% risk breaks the firm's {daily:g}% "
                    f"daily limit before the max-loss line, so the hedge "
                    f"returns only part of the fee - keep risk under {daily:g}%")
    out["warnings"] = warn
    return out


def all_rules(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = _rows(conn)
    out = {}
    for aid in hedger.open_lineages(conn):
        r = account_rules(conn, aid, rows)
        if r is not None:
            out[aid] = r
    return out
