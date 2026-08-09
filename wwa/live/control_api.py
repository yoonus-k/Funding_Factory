"""The control centre, as HTTP. Everything the operator does.

**This module contains no logic, and that is the point.** Each handler unpacks a
request, calls one function in `control.py`, commits, and returns the dict it
got back. `fleetctl.py` calls those same functions and formats them for a
terminal. Neither is the implementation.

That rule is not style. Before `control.py` existed, `fleetctl` held the only
copy of "add an account" and "record a promotion" -- SQL interleaved with
`print()` -- so putting a button on those meant writing the INSERT a second time
here. This repository has already shipped one duplicated model: the CLI carried
its own copy of the engine, the copies drifted, and the divergent one
manufactured exactly the diversification the simulator exists to measure. A
second copy of "which seat does this account take" would be that again, with
money attached.

**Roles.** Every write is `admin`. Reads that only describe the fleet are
`dashboard`, so the browser key that draws the page cannot change what it draws.

It lives in its own module rather than at the end of `api.py` because `api.py`
is already the EA wire protocol and 1300 lines of it -- the two have different
audiences, different auth and different reasons to change.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import control, views
from .auth import Principal, make_guard
from .db import get_db

router = APIRouter()
require = make_guard(get_db)


def _actor(principal: Principal) -> str:
    """Who did it. `audit_log` is worth nothing if half its rows say 'operator'."""
    return principal.node_id


def _apply(result: dict, conn, *, redraw: bool = False):
    """Commit a control call, or turn its refusal into a 400.

    A refusal is data on the way out of `control` and a status code here --
    which is the whole translation this layer performs.
    """
    if not result.get("ok", True):
        conn.rollback()
        return JSONResponse(status_code=400, content=result)
    conn.commit()
    if redraw:
        views.invalidate()
    return result


# ---------------------------------------------------------------------------
# firms
# ---------------------------------------------------------------------------

@router.get("/control/firms", dependencies=[require("dashboard")])
def firms():
    with get_db() as conn:
        return {"firms": control.firm_list(conn)}


@router.post("/control/firms/import")
def firm_import(body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.firm_import(conn, body.get("dir", "./wwa/config/firms")), conn)


@router.post("/control/firms/{firm_id}")
def firm_set(firm_id: str, body: dict, principal: Principal = require("admin")):
    """The rules that actually fail evaluations -- none of which are in the YAML."""
    with get_db() as conn:
        return _apply(control.firm_set(conn, firm_id, body), conn)


# ---------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------

@router.get("/control/accounts", dependencies=[require("dashboard")])
def accounts(include_closed: bool = False):
    with get_db() as conn:
        return control.account_list(conn, include_closed=include_closed)


@router.post("/control/accounts")
def account_add(body: dict, principal: Principal = require("admin")):
    """Add an evaluation you have bought. The form that starts everything."""
    with get_db() as conn:
        return _apply(control.account_add(
            conn,
            firm_id=body.get("firm_id"), login=body.get("login"),
            server=body.get("server"), label=body.get("label"),
            phase=body.get("phase", "eval1"),
            starting_balance=body.get("starting_balance"),
            currency=body.get("currency", "USD"),
            external_ref=body.get("external_ref"),
            purchased_at=body.get("purchased_at"), note=body.get("note"),
            reference=body.get("reference"),
            risk_pct=body.get("risk_pct") or control.DEFAULT_RISK_PCT,
            charge_fee=bool(body.get("charge_fee")), actor=_actor(principal)), conn)


@router.post("/control/accounts/{account_id}/risk")
def account_risk(account_id: int, body: dict, principal: Principal = require("admin")):
    """Set what one trade on this account may lose, in percent of its balance."""
    with get_db() as conn:
        return _apply(control.account_risk(conn, account_id,
                                           body.get("risk_pct"),
                                           _actor(principal)), conn)


@router.post("/control/accounts/{account_id}/close")
def account_close(account_id: int, body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.account_close(conn, account_id,
                                            body.get("reason", "retired"),
                                            _actor(principal)), conn, redraw=True)


@router.post("/control/accounts/{account_id}/credentials")
def account_credentials(account_id: int, body: dict,
                        principal: Principal = require("admin")):
    """Re-point an account at new broker books -- what a pass actually issues."""
    with get_db() as conn:
        return _apply(control.account_credentials(conn, account_id,
                                                  body.get("login"),
                                                  body.get("server"),
                                                  _actor(principal)), conn)


@router.post("/control/accounts/{account_id}/promote")
def promote(account_id: int, body: dict, principal: Principal = require("admin")):
    """Record a pass. A pass is a FIRM decision -- it arrives by email."""
    with get_db() as conn:
        return _apply(control.promote(conn, account_id, body.get("to_phase"),
                                      body.get("reason", "passed"),
                                      body.get("evidence"), _actor(principal),
                                      login=body.get("login"),
                                      server=body.get("server")),
                      conn, redraw=True)


@router.post("/control/accounts/{account_id}/seat")
def seat(account_id: int, body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.seat(conn, account_id, body.get("phase", "eval1"),
                                   _actor(principal)), conn, redraw=True)


@router.post("/control/accounts/{account_id}/unseat")
def unseat(account_id: int, body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.unseat(conn, account_id, body.get("reason", "stood down"),
                                     _actor(principal)), conn, redraw=True)


@router.post("/control/accounts/{account_id}/lock")
def lock(account_id: int, body: dict, principal: Principal = require("admin")):
    """Stop routing to one account. It keeps its seat and its history."""
    with get_db() as conn:
        return _apply(control.lock(conn, account_id, body.get("reason", "operator"),
                                   _actor(principal)), conn)


@router.post("/control/accounts/{account_id}/unlock")
def unlock(account_id: int, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.unlock(conn, account_id, _actor(principal)), conn)


# ---------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------

@router.get("/control/nodes", dependencies=[require("dashboard")])
def nodes():
    with get_db() as conn:
        return {"nodes": control.node_list(conn)}


@router.post("/control/nodes/{node_id}/bind")
def node_bind(node_id: str, body: dict, principal: Principal = require("admin")):
    """Attach a terminal to an account, and backfill what it already reported."""
    with get_db() as conn:
        return _apply(control.node_bind(conn, node_id, int(body["account_id"]),
                                        bool(body.get("force")), _actor(principal)),
                      conn, redraw=True)


# ---------------------------------------------------------------------------
# money
# ---------------------------------------------------------------------------

@router.get("/control/bankroll", dependencies=[require("dashboard")])
def bankroll():
    with get_db() as conn:
        return control.bankroll(conn)


@router.post("/control/cash")
def cash(body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.cash_add(
            conn, kind=body.get("kind"), amount=body.get("amount"),
            account_id=body.get("account_id"), firm_id=body.get("firm_id"),
            currency=body.get("currency", "USD"), at_ts=body.get("at_ts"),
            reference=body.get("reference"), note=body.get("note"),
            actor=_actor(principal)), conn)


@router.get("/control/payouts", dependencies=[require("dashboard")])
def payouts():
    with get_db() as conn:
        return {"payouts": control.payout_list(conn)}


@router.post("/control/payouts")
def payout_request(body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.payout_request(conn, int(body["account_id"]),
                                             float(body["amount"]), body.get("note"),
                                             _actor(principal)), conn)


@router.post("/control/payouts/{payout_id}/receive")
def payout_receive(payout_id: int, body: dict, principal: Principal = require("admin")):
    """Book the money when it ARRIVES. The simulator locks profit the instant a
    balance clears the threshold; a real firm reviews it and sometimes says no."""
    with get_db() as conn:
        return _apply(control.payout_receive(conn, payout_id, body.get("amount"),
                                             body.get("fee"), body.get("reference"),
                                             _actor(principal)), conn)


@router.post("/control/payouts/{payout_id}/deny")
def payout_deny(payout_id: int, body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.payout_deny(conn, payout_id, body.get("reason", "denied"),
                                          _actor(principal)), conn)


# ---------------------------------------------------------------------------
# policy
#
# There is no dispatch endpoint. Routing is not a mode -- the router's decision
# IS what the slaves receive, always.
# ---------------------------------------------------------------------------

@router.get("/control/policy", dependencies=[require("dashboard")])
def policy():
    with get_db() as conn:
        result = control.policy_show(conn)
    if not result.get("ok", True):
        # No policy yet is a SETUP state, not a server fault -- 409 so the page
        # can say "import defaults.yaml" instead of showing an error.
        return JSONResponse(status_code=409, content=result)
    return result


@router.post("/control/policy/import")
def policy_import(body: dict, principal: Principal = require("admin")):
    with get_db() as conn:
        return _apply(control.policy_import(
            conn, body.get("file", "./wwa/config/defaults.yaml"),
            _actor(principal)), conn, redraw=True)


@router.post("/control/policy")
def policy_set(body: dict, principal: Principal = require("admin")):
    """Seats, ladder rung and duty cycle, per level -- editable from the page.

    `reseat` re-applies the new rungs to the accounts already sitting, which is
    almost always what you want: changing the rung from 5 to 1 means nothing to
    a fleet whose seats were all dated under the old one.
    """
    with get_db() as conn:
        result = control.policy_set(conn, body.get("settings", body), _actor(principal))
        if not result.get("ok"):
            conn.rollback()
            return JSONResponse(status_code=400, content=result)
        if body.get("reseat"):
            result["reseated"] = control.reseat_all(conn, _actor(principal))
        conn.commit()
        views.invalidate()
        return result


@router.post("/control/rehearse")
def rehearse_fire(body: dict, principal: Principal = require("admin")):
    """Fire made-up trades through the REAL router, to watch the system work.

    You supply only the outcome -- win or loss, and a percentage. Who copies
    comes from `router.route()`, so resting accounts rest and laddered ones
    wait; passing, blowing up and locking read the firm's own numbers.

    It refuses on a database holding real signals unless forced, because
    rehearsal rows sitting beside real ones would poison the record the ROI is
    measured against.
    """
    from . import rehearse as rehearsal

    with get_db() as conn:
        if body.get("clear"):
            # Reset by default: removing the rehearsal trades but leaving an
            # account promoted to eval2 at a balance those trades produced is
            # not a clear, it is a fleet whose state has no history behind it.
            removed = rehearsal.clear(conn, reset=not body.get("keep_accounts"))
            conn.commit()
            views.invalidate()
            return {"ok": True, "cleared": removed}

        real = rehearsal.is_dirty(conn)
        if real and not body.get("force"):
            return JSONResponse(status_code=400, content={
                "ok": False,
                "error": f"this database holds {real} real signal(s) — rehearsing "
                         "into it would mix made-up trades into the real record"})

        win = body.get("win_pct")
        loss = body.get("loss_pct")
        count = int(body.get("run") or 0)
        if count > 0:
            results = rehearsal.session(conn, min(count, 500),
                                        float(body.get("win_rate", 45)),
                                        float(win or 1.5), float(loss or 1.0),
                                        body.get("seed"))
            conn.commit()
            views.invalidate()
            return {"ok": True, "trades": len(results),
                    "taken": sum(len(r["took"]) for r in results),
                    "events": [{"seq": r["seq"], **outcome}
                               for r in results for outcome in r["outcomes"]
                               if outcome["event"]]}

        if win is None and loss is None:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": "give it an outcome: a win % or a loss %"})
        pct = float(win) if win is not None else -abs(float(loss))
        result = rehearsal.fire(conn, pct)
        conn.commit()
        views.invalidate()
        return {"ok": True, **result}


@router.get("/control/overlap", dependencies=[require("dashboard")])
def overlap():
    """The number the whole architecture exists to hold down."""
    with get_db() as conn:
        return control.overlap(conn)


@router.get("/control/audit", dependencies=[require("dashboard")])
def audit(limit: int = 50):
    with get_db() as conn:
        return {"audit": control.audit_log(conn, limit)}


# ---------------------------------------------------------------------------
# the live chart
# ---------------------------------------------------------------------------

@router.get("/live/version", dependencies=[require("dashboard")])
def live_version():
    """Two MAX()s and a COUNT. This is what the browser polls."""
    with get_db() as conn:
        return views.version(conn)


@router.get("/live/calendar", dependencies=[require("dashboard")])
def live_calendar(width: int = 1100, row_height: int = 22,
                  pipeline_first: bool = False):
    """The rotation calendar, as the Vega-Lite spec the simulator itself builds.

    Not a bespoke shape for a hand-written chart -- the literal output of
    `wwa.viz.calendar.rotation_calendar`, so the page the fleet is managed from
    and the page the model is studied on cannot draw two different pictures of
    one set of rules.
    """
    try:
        with get_db() as conn:
            return views.calendar_spec(conn, width=width, row_height=row_height,
                                       pipeline_first=pipeline_first)
    except Exception as error:                        # noqa: BLE001
        # A fleet with no accounts, no policy or no signals is the NORMAL state
        # on day one. It has to render as an explanation, not a 500.
        return JSONResponse(status_code=200, content={
            "spec": None, "summary": None,
            "unavailable": f"{type(error).__name__}: {error}"})
