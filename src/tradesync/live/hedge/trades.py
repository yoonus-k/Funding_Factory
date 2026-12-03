"""The trade record: one row per prop trade, with its mirror beside it.

Read-only. Nothing is stored here: the prop leg is joined in from the sources
that measured it, best first, and each figure carries where it came from.

    copier    the copier's settled deal (VPS only)
    agent     the prop agent's settled deal (`PROP_SETTLED`)
    floating  the last floating P&L before the position vanished (`PROP_CLOSED`)
              -- wrong by up to 47.12 on the live record, so marked approximate

`realised_pnl` on the pair is the WHOLE hedge position; `runon_pnl` is the part
of it after the prop leg closed. Adding the two counts that part twice.

A figure nobody measured is None, never 0.
"""

from __future__ import annotations

import json
import sqlite3

#: Hidden unless asked for: the first never traded, the second is a day-count
#: trade that is not hedged on purpose.
QUIET = ("never_filled", "token")


def _num(v):
    return None if v is None else float(v)


def _events(conn: sqlite3.Connection, shared: set[int]) -> dict:
    """{(account_id|None, ticket): [event, ...]} without the snapshots.

    Two brokers may issue one ticket number. Such an event is filed only under
    the account it names; an unambiguous ticket needs no claim.
    """
    out: dict = {}
    for r in conn.execute(
            "SELECT kind, prop_ticket, payload, at_ts FROM factory_event "
            " WHERE kind <> 'PROP_SNAPSHOT' AND prop_ticket IS NOT NULL "
            " ORDER BY event_id"):
        try:
            ev = json.loads(r["payload"] or "{}")
        except ValueError:
            continue
        # Every other stamp is naive UTC; the agent sends an offset.
        ev["kind"] = r["kind"]
        ev["at"] = (r["at_ts"] or "").replace("+00:00", "") or None
        ticket = int(r["prop_ticket"])
        owner = str(ev.get("lineage_id") or "")
        key = ((int(owner) if owner.isdigit() else None)
               if ticket in shared else None, ticket)
        out.setdefault(key, []).append(ev)
    return out


def _copier(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("""
        SELECT e.account_id, e.slave_ticket, e.volume, e.open_price, e.status,
               c.close_price, c.gross_pnl, c.commission, c.swap, c.net_pnl,
               c.r_multiple, c.close_reason, c.close_source, c.closed_at
          FROM execution e LEFT JOIN execution_close c USING (execution_id)
         ORDER BY e.execution_id""").fetchall()
    return {(r["account_id"], int(r["slave_ticket"] or 0)): r for r in rows}


def _prop_leg(p, evs: list[dict], ex) -> dict:
    by = {}
    for ev in evs:
        by.setdefault(ev["kind"], []).append(ev)
    fill = (by.get("PROP_ORDER_FILLED") or [None])[0]
    placed = (by.get("PROP_ORDER_PLACED") or [None])[0]
    settled = (by.get("PROP_SETTLED") or [None])[-1]
    # A partial close carries no profit; the final one does.
    closes = by.get("PROP_CLOSED") or []
    final = next((e for e in reversed(closes) if e.get("profit") is not None
                  or (e.get("reason") or "") != "partial close"), None)
    first = fill or placed or {}

    leg = {
        "ticket": p["prop_ticket"], "side": p["prop_side"] or first.get("side"),
        "lots": _num(first.get("volume")), "entry": _num(p["prop_entry"]),
        "sl": _num(p["prop_sl"]), "tp": _num(p["prop_tp"]),
        "sl_open": _num(first.get("sl")), "tp_open": _num(first.get("tp")),
        "opened_at": (fill or {}).get("at"), "closed_at": None, "exit": None,
        "gross": None, "commission": None, "swap": None, "net": None,
        "r": None, "reason": None, "source": None,
        "closed": bool(final or settled),
    }
    if fill and fill.get("price"):
        leg["entry"] = float(fill["price"])
    if ex is not None and ex["status"] != "cancelled":
        leg["lots"] = leg["lots"] or _num(ex["volume"])

    if ex is not None and ex["net_pnl"] is not None \
            and ex["close_source"] == "reported":
        leg.update(gross=_num(ex["gross_pnl"]), commission=_num(ex["commission"]),
                   swap=_num(ex["swap"]), net=_num(ex["net_pnl"]),
                   r=_num(ex["r_multiple"]), exit=_num(ex["close_price"]),
                   reason=ex["close_reason"], closed_at=ex["closed_at"],
                   source="copier", closed=True)
    elif settled and settled.get("profit") is not None:
        extra = settled.get("extra") or {}
        gross = float(settled["profit"])
        # `exec_cost` is a cost, so it comes off.
        leg.update(gross=gross, commission=_num(extra.get("commission")),
                   swap=_num(extra.get("swap")),
                   net=gross - float(settled.get("exec_cost") or 0.0),
                   exit=_num(settled.get("close_price")),
                   reason=settled.get("reason"), closed_at=settled["at"],
                   source="agent")
    elif final and final.get("profit") is not None:
        leg.update(net=float(final["profit"]), closed_at=final["at"],
                   source="floating")
    elif final:
        leg["closed_at"] = final["at"]
    if leg["closed_at"] is None and final:
        leg["closed_at"] = final["at"]

    # R from the OPENING stop. The trade's own gross over its own price move is
    # the money per unit of price, so no contract spec is needed.
    if leg["r"] is None and None not in (leg["gross"], leg["exit"],
                                         leg["entry"], leg["sl_open"]):
        move = leg["exit"] - leg["entry"]
        risk = (abs(leg["entry"] - leg["sl_open"]) * abs(leg["gross"] / move)
                if abs(move) > 1e-9 else 0.0)
        leg["r"] = leg["net"] / risk if risk > 0 else None

    leg["mods"] = [{"at": e["at"], "sl": _num(e.get("sl")), "tp": _num(e.get("tp")),
                    "price": _num(e.get("price"))}
                   for e in by.get("PROP_MODIFIED") or []]
    leg["partials"] = [{"at": e["at"], "lots": _num(e.get("volume_closed"))}
                       for e in closes if e.get("reason") == "partial close"]
    leg["filled"] = bool(fill or closes or settled
                         or (ex is not None and ex["status"] in ("open", "closed")))
    leg["token"] = p["state"] == "token" or bool(by.get("HEDGE_TOKEN"))
    leg["refused"] = p["state"] == "refused" or bool(by.get("HEDGE_REFUSED"))
    hedge_closes = by.get("HEDGE_CLOSED") or []
    leg["_hedge_close"] = hedge_closes[-1] if hedge_closes else None
    return leg


def _hedge_leg(p, close: dict | None) -> dict:
    filled = p["hedge_entry"] is not None
    done = p["state"] == "closed"
    source = ((close or {}).get("extra") or {}).get("pnl_source") or ""
    unmeasured = ("NOT MEASURED" in (p["note"] or "")
                  or (close is not None and close.get("profit") is None))
    gross = net = None
    if filled and done and not unmeasured:
        gross = float(p["realised_pnl"] or 0.0)
        net = gross - float(p["exec_cost"] or 0.0)
    return {
        "ticket": p["hedge_ticket"], "side": p["hedge_side"],
        # `lots` holds the prop size on a row that never had a mirror.
        "lots": _num(p["lots"]) if p["hedge_ticket"] is not None else None,
        "entry": _num(p["hedge_entry"]), "exit": _num(p["hedge_exit"]),
        "sl": _num(p["hedge_sl"]), "tp": _num(p["hedge_tp"]),
        "gross": gross, "cost": _num(p["exec_cost"]) if filled else None,
        "net": net, "runon": _num(p["runon_pnl"]) if filled else None,
        "source": source or None, "filled": filled, "closed": filled and done,
        "unmeasured": bool(filled and done and unmeasured),
        "detect_ms": _num(p["detect_latency_ms"]),
        "fill_ms": _num(p["fill_latency_ms"]),
    }


def _status(p, prop: dict, hedge: dict) -> str:
    if not prop["filled"] and not hedge["filled"]:
        if p["state"] == "refused":
            return "refused"
        return "resting" if p["state"] in ("pending", "open", "held") \
            else "never_filled"
    if prop["token"]:
        return "token"
    if hedge["filled"]:
        if not hedge["closed"]:
            # A mirror left on its own brackets has nothing to mirror.
            return "hedge_open" if prop["closed"] else "open"
        if not prop["closed"]:
            return "unhedged"
        return "unmeasured" if hedge["unmeasured"] else "hedged"
    if prop["refused"]:
        return "refused"
    return "unhedged" if prop["closed"] else "open"


def rows(conn: sqlite3.Connection) -> list[dict]:
    pairs = conn.execute("""
        SELECT h.*, s.stage AS stage_name, a.label AS account_label,
               a.starting_balance
          FROM hedge_position h
          LEFT JOIN hedge_stage s ON s.stage_id = h.stage_id
          LEFT JOIN prop_account a ON a.account_id = h.account_id""").fetchall()
    seen: dict[int, int] = {}
    for p in pairs:
        seen[p["prop_ticket"]] = seen.get(p["prop_ticket"], 0) + 1
    shared = {t for t, n in seen.items() if n > 1}
    events, copier = _events(conn, shared), _copier(conn)

    out = []
    for p in pairs:
        t = int(p["prop_ticket"])
        evs = events.get((p["account_id"] if t in shared else None, t), [])
        prop = _prop_leg(p, evs, copier.get((p["account_id"], t)))
        hedge = _hedge_leg(p, prop.pop("_hedge_close"))
        status = _status(p, prop, hedge)
        actual = planned = None
        if prop["gross"] and hedge["gross"] is not None:
            # Opposite signs are the hedge working; same signs read negative.
            actual = -hedge["gross"] / prop["gross"] * 100.0
        if p["k_at_open"] and p["starting_balance"]:
            planned = float(p["k_at_open"]) * 10000.0 / float(p["starting_balance"])
        combined = (prop["net"] + hedge["net"]
                    if prop["net"] is not None and hedge["net"] is not None
                    else None)
        out.append({
            "account_id": p["account_id"], "account": p["account_label"],
            "stage": p["stage_name"] or p["stage"], "symbol": p["symbol"],
            "order_type": p["order_type"], "status": status,
            "opened_at": prop["opened_at"] or p["opened_at"],
            "closed_at": prop["closed_at"] or p["closed_at"],
            "prop": prop, "hedge": hedge, "combined": combined,
            "combined_approx": combined is not None
            and prop["source"] == "floating",
            "offset_pct": actual, "planned_pct": planned,
            "basis_points": _num(p["basis_points"]),
            "k": _num(p["k_at_open"]), "note": p["note"],
        })
    out.sort(key=lambda r: (str(r["closed_at"] or r["opened_at"] or ""),
                            r["prop"]["ticket"]), reverse=True)
    return out


def _totals(rs: list[dict]) -> dict:
    def total(leg):
        vals = [r[leg]["net"] for r in rs if r[leg]["net"] is not None]
        return (sum(vals), len(vals)) if vals else (None, 0)

    pn, pc = total("prop")
    hn, hc = total("hedge")
    both = [r for r in rs if r["offset_pct"] is not None
            and r["planned_pct"] is not None]
    weight = sum(abs(r["prop"]["gross"]) for r in both)
    won = [r for r in rs if r["prop"]["net"] is not None]
    return {
        "trades": len(rs),
        "by_status": {s: sum(r["status"] == s for r in rs)
                      for s in sorted({r["status"] for r in rs})},
        "prop_net": pn, "prop_measured": pc,
        "prop_won": sum(r["prop"]["net"] > 0 for r in won),
        "prop_approx": sum(r["prop"]["source"] == "floating" for r in rs),
        "hedge_net": hn, "hedge_measured": hc,
        "hedge_unmeasured": sum(r["hedge"]["unmeasured"] for r in rs),
        "offset_pct": (sum(r["offset_pct"] * abs(r["prop"]["gross"])
                           for r in both) / weight) if weight else None,
        "planned_pct": (sum(r["planned_pct"] * abs(r["prop"]["gross"])
                            for r in both) / weight) if weight else None,
    }


def history(conn: sqlite3.Connection, *, account_id: int | None = None,
            stage: str | None = None, symbol: str | None = None,
            status: str | None = None, since: str | None = None,
            until: str | None = None, quiet: bool = False,
            limit: int = 50, offset: int = 0) -> dict:
    """One page, the totals behind the whole filter, and what was hidden."""
    every = rows(conn)
    got = [r for r in every
           if (account_id is None or r["account_id"] == account_id)
           and (not stage or r["stage"] == stage)
           and (not symbol or r["symbol"] == symbol)
           and (not since or str(r["closed_at"] or r["opened_at"])[:10] >= since)
           and (not until or str(r["closed_at"] or r["opened_at"])[:10] <= until)]
    hidden: dict[str, int] = {}
    if status:
        got = [r for r in got if r["status"] == status]
    elif not quiet:
        hidden = {s: n for s in QUIET
                  if (n := sum(r["status"] == s for r in got))}
        got = [r for r in got if r["status"] not in QUIET]
    limit, offset = max(1, min(int(limit), 300)), max(0, int(offset))
    return {"trades": got[offset:offset + limit], "total": len(got),
            "limit": limit, "offset": offset, "hidden": hidden,
            "totals": _totals(got),
            # From the whole record, so a filter can always be undone.
            "accounts": sorted({r["account_id"] for r in every
                                if r["account_id"] is not None}),
            "stages": sorted({r["stage"] for r in every if r["stage"]}),
            "symbols": sorted({r["symbol"] for r in every if r["symbol"]}),
            "statuses": sorted({r["status"] for r in every})}
