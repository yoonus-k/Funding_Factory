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

**Auth.** Every route here is behind the one dashboard key -- this module is the
browser's surface, and the only surface reachable from off the box. There used
to be a role split (reads `dashboard`, writes `admin`) over a per-node key
table; `auth.py` records why that went. `ACTOR` is the same guard plus a name
for `audit_log`, which is worth nothing if half its rows say 'operator'.

It lives in its own module rather than at the end of `api.py` because `api.py`
is already the EA wire protocol and 1300 lines of it -- the two have different
audiences, different auth and different reasons to change.
"""

from __future__ import annotations

import pathlib

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from tradesync import operator
from tradesync.live.guards import safety
from tradesync.live.copier import control, fleet, views
from tradesync.live.routes.auth import ACTOR, DASHBOARD
from tradesync.live.db import get_db

router = APIRouter()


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
# alerts
# ---------------------------------------------------------------------------

@router.post("/control/alerts/clear")
def alert_clear(body: dict, actor: str = ACTOR):
    """Dismiss one open alert by its dedupe key.

    Not a mute: a condition that is still true raises itself again on the next
    check. See `control.alert_clear`.
    """
    with get_db() as conn:
        return _apply(control.alert_clear(
            conn, str(body.get("dedupe_key") or ""), actor=actor), conn)


@router.post("/control/alerts/clear-all")
def alert_clear_all(body: dict | None = None, actor: str = ACTOR):
    """Dismiss every open alert, or every one of one severity."""
    with get_db() as conn:
        return _apply(control.alert_clear_all(
            conn, actor=actor, severity=(body or {}).get("severity")), conn)


# ---------------------------------------------------------------------------
# firms
# ---------------------------------------------------------------------------

@router.get("/control/firms", dependencies=[DASHBOARD])
def firms():
    with get_db() as conn:
        return {"firms": control.firm_list(conn)}


#: Where the firm YAMLs live, resolved from the PACKAGE rather than the
#: working directory. `./tradesync/config/firms` is correct on the VPS,
#: where the service runs from `/opt/tradesync`, and wrong in a checkout,
#: where the package sits under `src/` -- so the same button worked in
#: one place and answered "no such directory" in the other. A path
#: relative to the module is right in both, because it is the same file
#: either way.
FIRM_CONFIG_DIR = str(
    pathlib.Path(control.__file__).resolve().parent.parent.parent
    / "config" / "firms")


@router.post("/control/firms/import")
def firm_import(body: dict, actor: str = ACTOR):
    """Seed firms from `tradesync/config/firms/*.yaml`.

    An upsert of rows the operator has already written down, not a sync:
    a firm already on file is left exactly as it is, because the numbers
    an account is being judged on must not move because a file says
    something else.
    """
    with get_db() as conn:
        return _apply(
            control.firm_import(conn, body.get("dir") or FIRM_CONFIG_DIR,
                                only_missing=True),
            conn)


@router.post("/control/firms")
def firm_add(body: dict, actor: str = ACTOR):
    """A firm is a RULE SET. A challenge with different numbers is a new one."""
    with get_db() as conn:
        fields = {k: v for k, v in body.items() if k not in ("firm_id", "label")}
        return _apply(control.firm_add(conn, firm_id=body.get("firm_id", ""),
                                       label=body.get("label"), actor=actor,
                                       **fields), conn, redraw=True)


@router.post("/control/firms/{firm_id}/delete")
def firm_delete(firm_id: str, actor: str = ACTOR):
    """Refused while anything still reads its numbers -- see `control.firm_delete`."""
    with get_db() as conn:
        return _apply(control.firm_delete(conn, firm_id, actor), conn, redraw=True)


@router.post("/control/firms/{firm_id}")
def firm_set(firm_id: str, body: dict, actor: str = ACTOR):
    """The rules that actually fail evaluations -- none of which are in the YAML."""
    with get_db() as conn:
        return _apply(control.firm_set(conn, firm_id, body), conn, redraw=True)


# ---------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------

@router.get("/control/accounts", dependencies=[DASHBOARD])
def accounts(include_closed: bool = False):
    with get_db() as conn:
        return control.account_list(conn, include_closed=include_closed)


@router.post("/control/accounts")
def account_add(body: dict, actor: str = ACTOR):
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
            fee=body.get("fee"),
            charge_fee=bool(body.get("charge_fee")), actor=actor), conn)


@router.get("/control/accounts/{account_id}/delete", dependencies=[DASHBOARD])
def account_delete_preview(account_id: int):
    """What a delete would destroy. Read-only; the page shows it in the dialog."""
    with get_db() as conn:
        return control.account_delete_preview(conn, account_id)


@router.post("/control/accounts/{account_id}/delete")
def account_delete(account_id: int, body: dict, actor: str = ACTOR):
    """Erase an account and every row that referenced it.

    Separate from `close`, which keeps all of it. This is for the row that
    should never have been here.
    """
    with get_db() as conn:
        return _apply(control.account_delete(conn, account_id,
                                             body.get("confirm"), actor),
                      conn, redraw=True)


@router.post("/control/accounts/{account_id}/payout-target")
def account_payout_target(account_id: int, body: dict, actor: str = ACTOR):
    """Set the profit this account accumulates before a payout is taken.

    `{"target_pct": 2.31}`, or `{"target_pct": null}` to go back to the firm's
    own figure. Funded accounts only -- an evaluation's target is the firm's
    rule and not a choice. The suggestion usually comes from the `payout`
    block on `/factory/state`, which is derived live and never stored.
    """
    with get_db() as conn:
        return _apply(control.account_payout_target(
            conn, account_id, body.get("target_pct"), actor), conn)


@router.post("/control/accounts/{account_id}/risk")
def account_risk(account_id: int, body: dict, actor: str = ACTOR):
    """Set what one trade on this account may lose, in percent of its balance."""
    with get_db() as conn:
        return _apply(control.account_risk(conn, account_id,
                                           body.get("risk_pct"),
                                           actor), conn)


@router.post("/control/accounts/{account_id}/rebaseline")
def account_rebaseline(account_id: int, actor: str = ACTOR):
    """Accept the current record-versus-broker gap as known, and clear the alert."""
    with get_db() as conn:
        return _apply(control.account_rebaseline(conn, account_id, actor), conn,
                      redraw=True)


@router.post("/control/accounts/{account_id}/close")
def account_close(account_id: int, body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.account_close(conn, account_id,
                                            body.get("reason", "retired"),
                                            actor), conn, redraw=True)


@router.post("/control/accounts/renumber")
def accounts_renumber(body: dict, actor: str = ACTOR):
    """Compact the ids to 1..N. Refuses once the fleet has a trade record."""
    with get_db() as conn:
        return _apply(control.accounts_renumber(conn, body.get("order"),
                                                bool(body.get("force")), actor),
                      conn, redraw=True)


@router.post("/control/accounts/{account_id}")
def account_set(account_id: int, body: dict, actor: str = ACTOR):
    """Correct an account's details. The id never changes; everything else can."""
    with get_db() as conn:
        return _apply(control.account_set(conn, account_id, body, actor),
                      conn, redraw=True)


@router.post("/control/accounts/{account_id}/credentials")
def account_credentials(account_id: int, body: dict,
                        actor: str = ACTOR):
    """Re-point an account at new broker books -- what a pass actually issues."""
    with get_db() as conn:
        return _apply(control.account_credentials(conn, account_id,
                                                  body.get("login"),
                                                  body.get("server"),
                                                  actor), conn)


@router.post("/control/accounts/{account_id}/promote")
def promote(account_id: int, body: dict, actor: str = ACTOR):
    """Record a pass. A pass is a FIRM decision -- it arrives by email."""
    with get_db() as conn:
        return _apply(control.promote(conn, account_id, body.get("to_phase"),
                                      body.get("reason", "passed"),
                                      body.get("evidence"), actor,
                                      login=body.get("login"),
                                      server=body.get("server")),
                      conn, redraw=True)


@router.post("/control/accounts/{account_id}/seat")
def seat(account_id: int, body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.seat(conn, account_id, body.get("phase", "eval1"),
                                   actor), conn, redraw=True)


@router.post("/control/accounts/{account_id}/unseat")
def unseat(account_id: int, body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.unseat(conn, account_id, body.get("reason", "stood down"),
                                     actor), conn, redraw=True)


@router.post("/control/accounts/{account_id}/lock")
def lock(account_id: int, body: dict, actor: str = ACTOR):
    """Stop routing to one account. It keeps its seat and its history."""
    with get_db() as conn:
        return _apply(control.lock(conn, account_id, body.get("reason", "operator"),
                                   actor), conn)


@router.post("/control/accounts/{account_id}/unlock")
def unlock(account_id: int, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.unlock(conn, account_id, actor), conn)


# ---------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------

@router.get("/control/nodes", dependencies=[DASHBOARD])
def nodes():
    with get_db() as conn:
        return {"nodes": control.node_list(conn)}


@router.post("/control/nodes/{node_id}/bind")
def node_bind(node_id: str, body: dict, actor: str = ACTOR):
    """Attach a terminal to an account, and backfill what it already reported."""
    with get_db() as conn:
        return _apply(control.node_bind(conn, node_id, int(body["account_id"]),
                                        bool(body.get("force")), actor),
                      conn, redraw=True)


@router.get("/control/nodes/{node_id}/forget", dependencies=[DASHBOARD])
def node_forget_preview(node_id: str):
    """What forgetting this terminal would remove, and what it would keep.

    A GET, readable with the browser's own key, because the dialog shows it
    before the button does anything -- same reason `/control/reset` has one.
    """
    with get_db() as conn:
        return control.node_forget_preview(conn, node_id)


@router.post("/control/nodes/{node_id}/forget")
def node_forget(node_id: str, body: dict | None = None, actor: str = ACTOR):
    """Remove a terminal that is not coming back.

    Every id an EA has ever sent in `X-Node-Id` leaves a row, so a renamed
    terminal or a changed `MASTER_ID` shows up as a second one forever. Refused
    while the node is online -- `register_node` upserts on every sync, so the
    row would be back within a poll -- and refused outright while it is bound.
    """
    with get_db() as conn:
        return _apply(control.node_forget(conn, node_id,
                                          force=bool((body or {}).get("force")),
                                          actor=actor), conn, redraw=True)


# ---------------------------------------------------------------------------
# money
# ---------------------------------------------------------------------------

@router.get("/control/bankroll", dependencies=[DASHBOARD])
def bankroll():
    with get_db() as conn:
        return control.bankroll(conn)


@router.get("/control/cash", dependencies=[DASHBOARD])
def cash_ledger(limit: int = 200):
    """Every movement with a running balance. The bankroll's own working."""
    with get_db() as conn:
        return {"flows": fleet.cash_ledger(conn, limit=limit)}


@router.post("/control/cash")
def cash(body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.cash_add(
            conn, kind=body.get("kind"), amount=body.get("amount"),
            account_id=body.get("account_id"), firm_id=body.get("firm_id"),
            currency=body.get("currency", "USD"), at_ts=body.get("at_ts"),
            reference=body.get("reference"), note=body.get("note"),
            actor=actor), conn)


@router.get("/control/payouts", dependencies=[DASHBOARD])
def payouts():
    with get_db() as conn:
        return {"payouts": control.payout_list(conn)}


@router.post("/control/payouts")
def payout_request(body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.payout_request(conn, int(body["account_id"]),
                                             float(body["amount"]), body.get("note"),
                                             actor), conn)


@router.post("/control/payouts/{payout_id}/receive")
def payout_receive(payout_id: int, body: dict, actor: str = ACTOR):
    """Book the money when it ARRIVES. The simulator locks profit the instant a
    balance clears the threshold; a real firm reviews it and sometimes says no."""
    with get_db() as conn:
        return _apply(control.payout_receive(conn, payout_id, body.get("amount"),
                                             body.get("fee"), body.get("reference"),
                                             actor), conn)


@router.post("/control/payouts/{payout_id}/deny")
def payout_deny(payout_id: int, body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.payout_deny(conn, payout_id, body.get("reason", "denied"),
                                          actor), conn)


# ---------------------------------------------------------------------------
# policy
#
# There is no dispatch endpoint. Routing is not a mode -- the router's decision
# IS what the slaves receive, always.
# ---------------------------------------------------------------------------

@router.get("/control/policy", dependencies=[DASHBOARD])
def policy():
    with get_db() as conn:
        result = control.policy_show(conn)
    if not result.get("ok", True):
        # No policy yet is a SETUP state, not a server fault -- 409 so the page
        # can say "import defaults.yaml" instead of showing an error.
        return JSONResponse(status_code=409, content=result)
    return result


@router.post("/control/policy/import")
def policy_import(body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.policy_import(
            conn, body.get("file", "./tradesync/config/defaults.yaml"),
            actor), conn, redraw=True)


@router.post("/control/policy")
def policy_set(body: dict, actor: str = ACTOR):
    """Seats, ladder rung and duty cycle, per level -- editable from the page.

    `reseat` re-applies the new rungs to the accounts already sitting, which is
    almost always what you want: changing the rung from 5 to 1 means nothing to
    a fleet whose seats were all dated under the old one.
    """
    with get_db() as conn:
        result = control.policy_set(conn, body.get("settings", body), actor)
        if not result.get("ok"):
            conn.rollback()
            return JSONResponse(status_code=400, content=result)
        if body.get("reseat"):
            result["reseated"] = control.reseat_all(conn, actor)
        conn.commit()
        views.invalidate()
        return result


# ---------------------------------------------------------------------------
# the news guard
#
# There is no "enable" endpoint of its own: the switch is a policy column, so it
# supersedes with everything else and every routing decision keeps the
# `policy_id` that says whether the guard was on when it was made.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# the channel
# ---------------------------------------------------------------------------
#
# **`/control/notify/*`, never `/telegram/*`.** That prefix is already taken by
# an INBOUND signal source -- `/telegram/signal`, `/telegram/pending`,
# `/telegram/force_entry` -- which feeds trades into the copier and is
# loopback-only. Everything here is outbound and sits behind the dashboard key.
# Reusing the word would put "a trade arrived" and "we announced a trade" on one
# prefix across two different auth boundaries.


@router.get("/control/notify", dependencies=[DASHBOARD])
def notify_state(limit: int = 50):
    with get_db() as conn:
        return control.notify_state(conn, limit)


@router.post("/control/notify/settings")
def notify_settings(body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.notify_set(conn, body or {}, actor), conn)


@router.post("/control/notify/test")
def notify_test(body: dict | None = None, actor: str = ACTOR):
    """Send one message now and say what happened to it."""
    with get_db() as conn:
        return _apply(control.notify_test(conn, actor), conn)


@router.post("/control/notify/retry")
def notify_retry(body: dict | None = None, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.notify_retry(conn, actor), conn)


@router.get("/control/news", dependencies=[DASHBOARD])
def news_list(days: int = 14):
    with get_db() as conn:
        try:
            return control.news_list(conn, days)
        except control.router.NoPolicy as error:
            return JSONResponse(status_code=409,
                                content={"ok": False, "error": str(error)})


@router.post("/control/news/refresh")
def news_refresh(body: dict | None = None, actor: str = ACTOR):
    """Pull the calendar now. **The one route here that reaches the internet.**

    Deliberately never called on the poll path: an outbound HTTPS request with a
    twenty-second timeout, in the path five terminals hit ten times a second, is
    how the copier gets wedged. A systemd timer drives it every half hour and
    this is the button beside it.
    """
    with get_db() as conn:
        return _apply(control.news_refresh(
            conn, int((body or {}).get("days", 14)), actor), conn)


@router.post("/control/news/{news_id}/ignore")
def news_ignore(news_id: int, body: dict | None = None, actor: str = ACTOR):
    body = body or {}
    with get_db() as conn:
        return _apply(control.news_ignore(
            conn, news_id, bool(body.get("ignored", True)),
            body.get("note"), actor), conn)


@router.post("/control/news/blackout")
def news_blackout(body: dict, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.news_blackout(
            conn, body.get("from", ""), body.get("to", ""),
            body.get("note") or "manual blackout", actor), conn)


@router.post("/control/news/blackout/{news_id}/clear")
def news_blackout_clear(news_id: int, actor: str = ACTOR):
    with get_db() as conn:
        return _apply(control.news_blackout_clear(conn, news_id, actor), conn)


@router.post("/control/rehearse")
def rehearse_fire(body: dict, actor: str = ACTOR):
    """Fire made-up trades through the REAL router, to watch the system work.

    You supply only the outcome -- win or loss, and a percentage. Who copies
    comes from `router.route()`, so resting accounts rest and laddered ones
    wait; passing, blowing up and locking read the firm's own numbers.

    It refuses on a database holding real signals unless forced, because
    rehearsal rows sitting beside real ones would poison the record the ROI is
    measured against.
    """
    from tradesync.live.copier import rehearse as rehearsal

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


@router.get("/control/halt", dependencies=[DASHBOARD])
def halt_preview():
    """The switch's state, plus what pressing it would stop and what it would not.

    Both halves, always. A preview that counted only what stops would let "the
    fleet is halted" be read as "I am flat", and the positions still in the
    market are the reason that reading is expensive.
    """
    with get_db() as conn:
        return control.halt_preview(conn)


@router.post("/control/halt")
def halt_fleet(body: dict, actor: str = ACTOR):
    """Stop the fleet copying, and take back every instruction not yet in the market.

    `on` is read with an explicit default of True: this route exists to be the
    emergency stop, so a caller that says nothing must not be taken to have asked
    for the fleet to START trading. Pass `{"on": false}` to clear it.
    """
    with get_db() as conn:
        if body.get("on", True):
            result = control.halt(conn, reason=body.get("reason") or "manual",
                                  actor=actor)
        else:
            result = control.unhalt(conn, actor=actor)
        return _apply(result, conn, redraw=True)


@router.get("/control/reset", dependencies=[DASHBOARD])
def reset_preview(keep_cash: bool = True, wipe_accounts: bool = False):
    """What a full reset would destroy, table by table, with row counts.

    A GET, and readable with the browser's own key, because the page shows it
    *before* the button does anything. "Reset the system" means different things
    to the person pressing it and to the schema, and the gap between those two
    is where a real trading record dies.
    """
    with get_db() as conn:
        return control.system_reset_preview(conn, keep_cash=keep_cash,
                                            wipe_accounts=wipe_accounts)


@router.post("/control/reset")
def reset_system(body: dict, actor: str = ACTOR):
    """Empty the live record and put every account back at eval1, unseated.

    Everything the system PRODUCED goes; everything it WAS TOLD stays -- keys,
    firms, the fleet policy, the terminals and the audit log. `confirm` must
    carry the literal word, because this is one request away from deleting the
    record the ROI is measured against and a dialog is a thing people dismiss.

    `reseat` puts the fleet straight back on its opening seats. It is off, and
    is read with `bool(body.get(...))` rather than a default of True for the
    same reason `keep_cash` is read the other way round: a caller that says
    nothing must not be taken to have asked for live evaluations to start
    receiving orders again. Seating is an act, not a side effect.
    """
    with get_db() as conn:
        return _apply(control.system_reset(
            conn, confirm=body.get("confirm"),
            # Defaulted TRUE, and read with an explicit default rather than
            # `bool(body.get(...))`: a caller that says nothing about the money
            # must not be taken to mean "destroy it". Clearing the ledger is a
            # thing you ask for.
            keep_cash=bool(body.get("keep_cash", True)),
            wipe_accounts=bool(body.get("wipe_accounts")),
            reseat=bool(body.get("reseat")),
            actor=actor), conn, redraw=True)


@router.get("/control/trades", dependencies=[DASHBOARD])
def trades(limit: int = 50, offset: int = 0, account_id: int | None = None,
           symbol: str | None = None, status: str | None = None):
    """The master's trades, each with every account's verdict and outcome.

    One request, because the question is one question. `/executions/history` is
    per terminal and `/routing/recent` is per decision; joining them in the
    browser would put the `(account_id, master_ticket)` join -- the one whose
    absence makes a copied winner read as a skip -- in a second place.
    """
    with get_db() as conn:
        return control.trade_history(conn, limit=limit, offset=offset,
                                     account_id=account_id, symbol=symbol,
                                     status=status)


@router.get("/control/overlap", dependencies=[DASHBOARD])
def overlap():
    """The number the whole architecture exists to hold down."""
    with get_db() as conn:
        return control.overlap(conn)


@router.get("/control/operator", dependencies=[DASHBOARD])
def operator_get():
    """Who this fleet reports as.

    **NOT ACCESS CONTROL**, and the sweep that found this gap called it
    that, which was wrong. It is one row in `meta`: a label that
    prefixes every outbound Telegram message so several fleets
    reporting into one supergroup can be told apart. `checks/operator.py`
    asserts no SQL in `tradesync/live/` ever mentions the column, which
    is the whole safety argument -- a value that is never in a predicate
    cannot be missing from one.

    It was settable only from `fleetctl`, so the label that identifies
    every message you receive could not be read or changed from the
    place those messages point at.
    """
    with get_db() as conn:
        return {"operator_id": operator.operator_id(conn)}


@router.post("/control/operator")
def operator_set(body: dict, actor: str = ACTOR):
    """Set or clear the label. Empty clears it, which is valid: unset is
    correct for a single fleet and only disambiguates several."""
    with get_db() as conn:
        was = operator.operator_id(conn)
        now_id = operator.set_operator_id(
            conn, str((body or {}).get("operator_id") or "").strip())
        safety.audit(conn, actor, "operator_set", "meta", "operator_id",
                     before={"operator_id": was},
                     after={"operator_id": now_id})
        conn.commit()
        return {"ok": True, "operator_id": now_id, "was": was}


@router.get("/control/audit", dependencies=[DASHBOARD])
def audit(limit: int = 50, offset: int = 0, actor: str | None = None,
          action: str | None = None, subject_id: str | None = None,
          subject_type: str | None = None, q: str | None = None):
    """Who did what, filtered and paged.

    The shape changed from `{"audit": [...]}` to a dict carrying the
    total and the facets, and the old key is still the list, so a caller
    that only reads `audit` is unaffected.
    """
    with get_db() as conn:
        return control.audit_log(conn, limit, offset=offset, actor=actor,
                                 action=action, subject_id=subject_id,
                                 subject_type=subject_type, q=q)


# ---------------------------------------------------------------------------
# the live chart
# ---------------------------------------------------------------------------

@router.get("/live/version", dependencies=[DASHBOARD])
def live_version():
    """Two MAX()s and a COUNT. This is what the browser polls."""
    with get_db() as conn:
        return views.version(conn)


@router.get("/live/calendar", dependencies=[DASHBOARD])
def live_calendar(width: int = 1100, row_height: int = 22,
                  pipeline_first: bool = False):
    """The rotation calendar, as the Vega-Lite spec the simulator itself builds.

    Not a bespoke shape for a hand-written chart -- the literal output of
    `tradesync.viz.calendar.rotation_calendar`, so the page the fleet is managed from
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
