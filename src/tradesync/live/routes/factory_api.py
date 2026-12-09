"""The Funding Factory, as HTTP. Agents in, dashboard out.

Same rule as `control_api.py`: **no logic here.** Each handler unpacks a request,
calls one function in `hedger.py` or `factory.py`, commits, and returns the dict.
The ledger lives in one place or it lives in three.

AUTH
----
Two surfaces with different reachability, so two guards:

* `/factory/events`, `/factory/mandate`, `/factory/heartbeat` are the AGENT wire.
  The prop host is the operator's PC, off the VPS, so these are published and
  guarded by `MASTER` -- exactly the argument `auth.py` makes for the master EA's
  endpoints. An unauthenticated endpoint that drives orders on a personal account
  is the last thing to leave open on the internet.
* `/factory/state` and the operator actions are the browser's, behind `DASHBOARD`.

A mandate is read-only authorisation data, but it still tells a caller the account
size and the stage, so it is guarded with the rest of the agent wire rather than
left open.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from tradesync.live.copier import wiring
from tradesync.live.guards import news, safety
from tradesync.live.hedge import factory, firmlab, fleetroute, hedger, trades
from tradesync.live.routes.auth import ACTOR, DASHBOARD, MASTER
from tradesync.live.db import get_db, now

router = APIRouter()


def _apply(result: dict, conn):
    if not result.get("ok", True):
        conn.rollback()
        return JSONResponse(status_code=400, content=result)
    conn.commit()
    return result


# ---------------------------------------------------------------------------
# Wiring the box to match the purchase
# ---------------------------------------------------------------------------
#
# **THE PASSWORD IS TAKEN OUT OF THE BODY BEFORE THE BODY GOES ANYWHERE.**
#
# It arrives in the request because the operator typed it into the purchase
# dialog, and that is the whole point of that dialog: the moment you know the
# login is the moment you know the password, and making it a second trip to a
# window on the VPS is what the earlier design got wrong.
#
# But a body travels further than a parameter. `factory.open_lineage` writes
# selected fields of it into an audit row; a refusal from any layer below can
# echo back what it was given; and an unhandled exception rendered in a
# traceback prints the arguments its frame was called with. So the secret is
# POPPED here, at the edge, and what continues inward is a dict that no longer
# contains it. It lives in one local, writes one root-only file, and is never
# returned, stored or logged.
_SECRET_KEYS = ("password", "broker_password", "terminal_password")


def _take_password(body: dict) -> str | None:
    """Remove and return the password, under any of its spellings."""
    found = None
    for key in _SECRET_KEYS:
        value = body.pop(key, None)
        if value and not found:
            found = str(value)
    return found


def _wire(account_id: int, terminal: str, password: str | None, actor: str,
          force: bool = False) -> dict:
    """Point a terminal at an account, after the purchase has committed.

    Never raises into the handler. A purchase that succeeded must not come back
    as a failure because a terminal would not restart -- the fee really left
    the card. The caller merges this under `wiring` and the dialog reads the
    step list.
    """
    try:
        out = wiring.wire_from_account(
            get_db, int(account_id), terminal=terminal, password=password,
            force=force)
    except (wiring.FleetHostError, wiring.WiringRefused) as error:
        return {"ok": False, "error": str(error), "steps": [],
                "terminal": terminal}
    except Exception as error:                              # noqa: BLE001
        # Deliberately broad. Everything below this point is box-shaped --
        # file writes, `systemctl`, a shell script -- so the failures are
        # permissions, a full disk, a unit that would not come up. None of them
        # is a reason to lose the lineage that was just bought, and the
        # operator needs the message rather than a 500.
        return {"ok": False, "error": f"{type(error).__name__}: {error}",
                "steps": [], "terminal": terminal}
    # The login and the server are already on the account row with their own
    # audit trail. What is new here is WHICH TERMINAL now holds it, which
    # nothing else records. No password: it is not in `out` to begin with.
    try:
        with get_db() as conn:
            safety.audit(conn, actor, "factory.wire", "prop_account",
                         str(account_id),
                         after={k: out.get(k) for k in
                                ("terminal", "login", "server", "verified")})
            conn.commit()
    except Exception:                                       # noqa: BLE001
        pass
    return out


# ---------------------------------------------------------------------------
# Agent wire
# ---------------------------------------------------------------------------

@router.post("/factory/events")
def ingest(body: dict, node_id: str = MASTER):
    """Events from either role. Idempotent on (kind, prop_ticket).

    At-least-once delivery is the contract: agents buffer locally and replay on
    reconnect, so the same fill WILL arrive twice. Deduplication happens here, in
    `factory.ingest`, rather than being trusted to the network.
    """
    with get_db() as conn:
        return _apply(factory.ingest(conn, body.get("events") or [],
                                     node_id=node_id), conn)


@router.get("/factory/trades", dependencies=[DASHBOARD])
def trade_history(account_id: int | None = None, stage: str | None = None,
                  symbol: str | None = None, status: str | None = None,
                  since: str | None = None, until: str | None = None,
                  quiet: bool = False, limit: int = 50, offset: int = 0):
    """Every prop trade with its mirror, filtered and paged."""
    with get_db() as conn:
        return trades.history(
            conn, account_id=account_id, stage=stage, symbol=symbol,
            status=status, since=since, until=until, quiet=quiet,
            limit=limit, offset=offset)


@router.get("/factory/events")
def outbound(since: str = "0", for_role: str = "hedge", node_id: str = MASTER):
    """Events the other role has not collected yet.

    This is the `http` bus's hop two: the prop role posts, the hedge role polls.
    With the `direct` bus the hedge role gets them in one hop instead and this
    endpoint is just the catch-up path after an outage.
    """
    with get_db() as conn:
        return factory.outbound(conn, since=since, for_role=for_role)


@router.get("/factory/mandates")
def mandates(node_id: str = MASTER):
    """**EVERY open lineage's mandate, for a hedge role serving N of them.**

    The singular endpoint answers "what should I be doing", which is the
    single-lineage question and is what every agent asked until now. This
    one answers "what lineages exist and what is each one's size", which
    is the only question a shared hedge account can act on: a fill has to
    be sized from ITS OWN lineage's K, and an agent holding one mandate
    sizes every fill from whichever arrived last.

    Deliberately NOT a replacement. An older agent keeps calling the
    singular and keeps working, because with one lineage open the two
    answers are the same row.
    """
    with get_db() as conn:
        out = hedger.mandates(conn)
        return {"mandates": out, "count": len(out),
                # So the agent can tell "no lineage is open" from "I could
                # not ask" without inspecting an empty list -- the same
                # distinction `fetch_mandate` already makes, and the one
                # that decides whether to stand a hedge down.
                "answered": True,
                "reason": "" if out else "no open lineage"}


@router.post("/factory/match")
def match_lineage(body: dict, node_id: str = MASTER):
    """`{login, node_id, lineage_id?}` -> the open challenge it belongs to.
    Read-only, on the agent guard beside the mandates."""
    with get_db() as conn:
        return factory.match_lineage(conn, body)


@router.get("/factory/mandate")
@router.get("/factory/mandate/{lineage_id}")
def mandate(lineage_id: str | None = None, node_id: str = MASTER):
    """What the hedge agent may do. Cached by the agent; see hedger.mandate."""
    with get_db() as conn:
        m = hedger.mandate(conn, int(lineage_id) if lineage_id else None)
        if m is None:
            # Not an error. No lineage is active, so there is nothing to hedge and
            # the agent should refuse to open rather than guess.
            return {"mandate": None,
                    "reason": "no active lineage"}
        return {"mandate": m}


@router.post("/factory/heartbeat")
def heartbeat(body: dict, node_id: str = MASTER):
    with get_db() as conn:
        return _apply(factory.heartbeat(conn, body, node_id=node_id), conn)


# ---------------------------------------------------------------------------
# Operator surface
# ---------------------------------------------------------------------------

@router.get("/factory/state", dependencies=[DASHBOARD])
def state(account_id: int | None = None):
    with get_db() as conn:
        return factory.state(conn, focus=account_id)


@router.get("/factory/portfolio", dependencies=[DASHBOARD])
def portfolio():
    """Every open account and the factory's totals -- the Portfolio tab."""
    with get_db() as conn:
        return factory.portfolio(conn)


@router.get("/factory/journey", dependencies=[DASHBOARD])
def journey(limit: int = 40):
    """Every attempt, every stage inside it, and the bankroll walk.

    Separate from `/factory/state` rather than another key on it: state is
    polled while the tab is open and describes the present, this reads the whole
    history and changes only when a stage does. One is on a 4-second clock and
    the other is not.
    """
    with get_db() as conn:
        return factory.journey(conn, limit=limit)


@router.get("/factory/journey/{account_id}", dependencies=[DASHBOARD])
def journey_curve(account_id: int):
    """One lineage's prop climb and hedge cost over a shared timeline.

    Its own endpoint rather than a field on `/factory/journey`: that one is
    the aggregate across every attempt and is polled, and a per-lineage
    event series on it would make the list page pay for a chart nobody has
    opened yet.
    """
    with get_db() as conn:
        return factory.journey_curve(conn, int(account_id))


@router.post("/factory/lineage/preview", dependencies=[DASHBOARD])
def lineage_preview(body: dict):
    """What buying this would freeze. Writes nothing.

    POST rather than GET because it takes the same body as the purchase, and
    one shape for both is what keeps the screen and the button in step.
    """
    with get_db() as conn:
        return factory.open_preview(conn, body)


@router.post("/factory/lineage")
def lineage_open(body: dict, actor: str = ACTOR):
    """Buy a challenge: create the account, record the fee, freeze K.

    `{firm_id, fee?, phase?, starting_balance?, opening_balance?,
    carried_in?}`. Everything but `firm_id` defaults to a freshly bought
    Phase 1 account.

    `carried_in` is hedge losses this account took in phases played before it
    entered the factory -- real money, already out of the float, with no row
    anywhere on this account. The stake is `fee + carried_in`, and K is sized
    on that. `sunk_cost` is still accepted as the whole stake INCLUDING the
    fee; see `factory._resolve_stake` for why the dialog stopped sending it.

    **AND IT WIRES THE BOX.** Given `terminal` (plus `broker_login`,
    `broker_server` and `password`) the purchase also points that terminal's
    own auto-login at the new account, moves the prop agent's attach
    assertion, restarts both, and waits to see the agent report the new login.
    One submit, instead of a purchase here, a file edit over SSH, a password
    typed into a window on the VPS and a developer in the loop -- which is
    what swapping an account used to cost.

    The purchase COMMITS FIRST and the wiring is reported separately under
    `wiring`. The two cannot be atomic -- one is a transaction, the other is
    two files and two service restarts -- and of the two it is the purchase
    that must never roll back: the fee really left the card. A wiring step that
    fails names itself, and the Factory tab offers to run the phase again.
    """
    password = _take_password(body)
    terminal = str(body.pop("terminal", "") or "").strip()
    with get_db() as conn:
        result = factory.open_lineage(conn, body, actor=actor)
        if not result.get("ok", True):
            conn.rollback()
            return JSONResponse(status_code=400, content=result)
        conn.commit()
        account_id = int(result["account_id"])
    # Outside the `with`, so the purchase's connection is closed before the
    # wiring starts waiting on heartbeats written to the same database file.
    if terminal:
        result["wiring"] = _wire(account_id, terminal, password, actor)
    return result


@router.get("/factory/preflight")
def preflight(_node: str = MASTER):
    """Will the next prop trade be hedged, and if not, why not?

    Computed server-side from the live heartbeats, so the browser never has to
    decide what "ready" means -- same rule as `fleet.node_status`.

    On the AGENT guard rather than the dashboard one, so the setup window can
    draw it. That window holds the master key and deliberately does not hold
    the dashboard key: the dashboard key can halt the fleet and reset the
    database, and making the operator paste a second secret to see a health
    panel is how a secret ends up in more places than it should be. `_master`
    accepts the dashboard key as well, for exactly that reason, so the browser
    is unaffected.

    This widens nothing. The rows name a login, a lineage and a mode;
    `/factory/mandate` is already on this guard and names the account size, the
    stage and K.
    """
    with get_db() as conn:
        return factory.preflight(conn)


@router.get("/firmlab", dependencies=[DASHBOARD])
def lab_list():
    """The products being judged, each with its answer."""
    with get_db() as conn:
        return firmlab.listing(conn)


@router.post("/firmlab/judge", dependencies=[DASHBOARD])
def lab_judge(body: dict):
    """One product's answer. Writes nothing."""
    return firmlab.judge(body)


@router.post("/firmlab/save", dependencies=[DASHBOARD])
def lab_save(body: dict):
    with get_db() as conn:
        return _apply(firmlab.save(conn, body, now=now()), conn)


@router.post("/firmlab/{profile_id}/delete", dependencies=[DASHBOARD])
def lab_delete(profile_id: int):
    with get_db() as conn:
        return _apply(firmlab.delete(conn, profile_id), conn)


@router.post("/factory/float/plan", dependencies=[DASHBOARD])
def float_plan(body: dict):
    """What one trade would ask of the float. Writes nothing."""
    with get_db() as conn:
        return factory.float_plan(conn, body)


@router.post("/factory/float/reserve")
def float_reserve(body: dict, actor: str = ACTOR):
    """What one account keeps reserved: the full climb, or one trade."""
    with get_db() as conn:
        return _apply(factory.float_reserve(conn, body, actor=actor), conn)


# ---------------------------------------------------------------------------
# Routing: who takes the next signal (v54)
# ---------------------------------------------------------------------------

@router.get("/factory/route", dependencies=[DASHBOARD])
def route_card():
    """Who would take the next signal, every account's next-trade need
    against the free float, missed signals and recent re-strikes."""
    with get_db() as conn:
        return fleetroute.card(conn)


@router.post("/factory/route/override")
def route_override(body: dict, actor: str = ACTOR):
    """Send the NEXT signal to this account (still gated). null clears."""
    with get_db() as conn:
        return _apply(fleetroute.set_override(conn, body.get("account_id"),
                                              actor=actor), conn)


@router.get("/factory/measured", dependencies=[DASHBOARD])
def measured(days: int = 90):
    """Cost per trade, refusals, gaps and payout lag, measured on this box,
    and the same figures in the simulator's import form."""
    from tradesync.live.hedge import measure
    with get_db() as conn:
        return measure.measured(conn, days=max(1, min(int(days), 3650)))


@router.get("/factory/rules", dependencies=[DASHBOARD])
def account_rules():
    """Every open account against its firm's rules: consistency, trading
    days, time limit, risk cap, day cap, payout cycle."""
    from tradesync.live.hedge import rules
    with get_db() as conn:
        return {"ok": True, "accounts": rules.all_rules(conn)}


@router.post("/factory/plan")
def plan_set(body: dict, actor: str = ACTOR):
    """One account's next trade: risk % and RR, typed on its card."""
    with get_db() as conn:
        return _apply(fleetroute.set_plan(conn, body, actor=actor), conn)


@router.post("/factory/lineage/edit")
def lineage_edit(body: dict, actor: str = ACTOR):
    """Correct the fee, label or broker login on an OPEN lineage.

    The fee re-derives K, so this is a sizing change and not just bookkeeping.
    `factory.edit_lineage` says why it is kept separate from the lifecycle.
    """
    with get_db() as conn:
        return _apply(factory.edit_lineage(conn, body, actor=actor), conn)


@router.get("/factory/lineage/delete", dependencies=[DASHBOARD])
def lineage_delete_preview(account_id: int | None = None):
    """What a delete would destroy. Read-only; shown before the button acts."""
    with get_db() as conn:
        return factory.delete_lineage_preview(conn, account_id)


@router.post("/factory/lineage/delete")
def lineage_delete(body: dict, actor: str = ACTOR):
    """Erase a lineage that should never have existed.

    Deliberately NOT `advance outcome=blown`: that records a challenge bought
    and lost, and it counts in the pass rate and the net. `confirm` must be the
    account id typed back.
    """
    with get_db() as conn:
        return _apply(factory.delete_lineage(conn, body, actor=actor), conn)


@router.post("/factory/advance")
def advance(body: dict, actor: str = ACTOR):
    """A stage ended. `outcome` is 'passed' or 'blown'.

    **A PASS USUALLY MEANS NEW CREDENTIALS.** The firm does not hand you the
    same account at a higher level, it issues a new login -- which is why
    `factory.advance` already takes `login` and `server`. So this takes
    `terminal` and `password` as well and runs the same wiring phase as a
    purchase: a stage change and a new challenge behave identically, and
    neither one sends anybody to the VPS with a text editor.

    Nothing is wired on `blown`: the account is closed and the mandate
    revoked, and there is no next account to point a terminal at yet.
    """
    password = _take_password(body)
    terminal = str(body.pop("terminal", "") or "").strip()
    with get_db() as conn:
        result = factory.advance(conn, body, actor=actor)
        if not result.get("ok", True):
            conn.rollback()
            return JSONResponse(status_code=400, content=result)
        conn.commit()
        account_id = int(result.get("account_id") or 0)
        outcome = str(result.get("outcome") or "")
    if terminal and account_id and outcome == "passed":
        result["wiring"] = _wire(account_id, terminal, password, actor)
    return result


@router.post("/factory/hedge/close")
def close_hedge(body: dict, actor: str = ACTOR):
    """Ask the hedge agent to close one mirror now.

    The control host holds no terminal, so this puts an instruction on the bus
    and the agent acts on its next poll. There is no equivalent for the prop
    leg on purpose: the prop side is read-only. Close the trade on the master
    and the copier closes the prop copy.
    """
    with get_db() as conn:
        return _apply(factory.close_hedge(conn, body, actor=actor), conn)


@router.get("/factory/news/options", dependencies=[DASHBOARD])
def news_options():
    """Every impact level and instrument tag the calendar actually carries.

    So the hedge news window's two filters can be CHECKBOXES. They were
    hard-coded -- every high and medium event on every instrument -- which on
    18 Nov 2026 meant eight windows in a day where one of them was about gold.
    """
    with get_db() as conn:
        return news.calendar_options(conn)


@router.get("/factory/terminals", dependencies=[DASHBOARD])
def terminals():
    """Every MT5 terminal on this box and what it is currently logged into.

    Feeds the terminal picker in the purchase dialog. Read-only, and it reads
    `Login=` and `Server=` out of each `startup.ini` while deliberately not
    reading the line between them -- `has_password` is a yes/no.

    `on_fleet_host` false is the normal answer on the operator's PC, where the
    dashboard runs against a copy of the database. The picker hides itself
    rather than offering terminals that are not there.
    """
    return {"ok": True, "fleet_host": wiring.on_fleet_host(),
            "terminals": wiring.terminals(),
            # The server names that actually resolve on this box, so the form
            # can offer them instead of asking the operator to spell
            # "FundedNext-Server 2" from memory. That one string, spelt without
            # its space, has cost two incidents.
            "servers": wiring.known_servers()}


@router.post("/factory/wire")
def wire(body: dict, actor: str = ACTOR):
    """Run the wiring phase again, on its own.

    The retry behind a purchase whose files went down but whose fee went
    through, and the way to move a live lineage onto a different terminal.
    Takes `{account_id?, terminal, password?, force?}` and reads the login and
    the server off the account row, because the database is the one place
    those are allowed to be decided.

    `password` is optional: a re-wire of credentials that have not changed
    keeps the one already stored in that terminal's ini.
    """
    password = _take_password(body)
    terminal = str(body.get("terminal") or "").strip()
    if not terminal:
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "which terminal? none was given"})
    account_id = body.get("account_id")
    if not account_id:
        with get_db() as conn:
            account_id, why = factory._which_lineage(conn, None)
        if account_id is None:
            return JSONResponse(status_code=400, content={
                "ok": False, "error": why})
    out = _wire(int(account_id), terminal, password, actor,
                force=bool(body.get("force")))
    if not out.get("ok", True):
        return JSONResponse(status_code=400, content=out)
    return out


@router.post("/factory/graduate")
def graduate(body: dict, actor: str = ACTOR):
    """Take the first payout, retire the ledger, offer the account to the ladder."""
    with get_db() as conn:
        return _apply(factory.graduate(conn, body, actor=actor), conn)


@router.post("/factory/confirm")
def confirm(body: dict, actor: str = ACTOR):
    """Release a hedge that is waiting on operator confirmation (Phase 1)."""
    with get_db() as conn:
        return _apply(factory.confirm(conn, body, actor=actor), conn)


@router.post("/factory/policy")
def policy_set(body: dict, actor: str = ACTOR):
    """Append a new policy version. Never updates in place -- the old row is the
    record of what the fleet was actually running at the time."""
    with get_db() as conn:
        return _apply(factory.set_policy(conn, body, actor=actor), conn)


@router.post("/factory/roles/{node_id}/forget")
def role_forget(node_id: str, actor: str = ACTOR):
    """Remove an agent from the Agents table.

    **NOT `/control/nodes/{id}/forget`**, which retires an MT5 terminal
    from the copier's `node` table. These are the Python agents'
    heartbeats, a different population drawn as a similar table.
    """
    with get_db() as conn:
        return _apply(factory.forget_role(conn, node_id, actor=actor), conn)


# ---------------------------------------------------------------------------
# The hedge accounts: the money the whole thing is paid for out of
# ---------------------------------------------------------------------------

@router.get("/factory/hedge", dependencies=[DASHBOARD])
def hedge(hedge_account_id: int | None = None):
    """The accounts the hedges are placed on, and everything about one of them.

    Its own endpoint rather than a corner of `/factory/journey`: the hedge
    account is not part of an attempt's journey -- it outlives every attempt --
    and a chart that can be zoomed needs more points than the 4-second poll can
    carry. Fetched when the Hedge tab is opened.
    """
    with get_db() as conn:
        return factory.hedge(conn, hedge_account_id)


@router.post("/factory/hedge/account")
def hedge_account_save(body: dict, actor: str = ACTOR):
    """Label an account, or change which one is active.

    It does NOT create one: that is `/factory/hedge/account/new`, kept separate
    so this path cannot conjure a row by being handed an id that does not
    exist. What is editable here is what a human knows and a broker API does
    not -- what to call it, and which one is in use.
    """
    with get_db() as conn:
        return _apply(factory.hedge_account_save(conn, body, actor=actor), conn)


@router.post("/factory/hedge/account/new")
def hedge_account_create(body: dict, actor: str = ACTOR):
    """Write a hedge account down before any agent has reported it.

    The ordinary way in is still the agent: a heartbeat carries the login, the
    balance and the currency read off the terminal that will place the orders,
    which is the one source that cannot be mistyped AND the one that proves
    something can trade there. This exists for the gap that leaves -- an
    account whose agent is not running that you need in the books now, usually
    to record what it was funded with before the figure is forgotten.

    The row is UNCLAIMED until a heartbeat names its login, and cannot be made
    the active account until then.
    """
    with get_db() as conn:
        return _apply(factory.hedge_account_create(conn, body, actor=actor), conn)


@router.post("/factory/hedge/movement")
def hedge_movement(body: dict, actor: str = ACTOR):
    """Record capital going into a hedge account, or profit coming out.

    The one thing about a hedge account that no API can know: where its money
    came from, and where it went. Everything else on the Hedge tab is read off
    the agent's heartbeat.
    """
    with get_db() as conn:
        return _apply(factory.hedge_movement(conn, body, actor=actor), conn)


@router.post("/factory/hedge/retire")
def hedge_retire(body: dict, actor: str = ACTOR):
    """Close an account's record, with the balance it finished on.

    Retiring is not deleting. The attempts it carried are settled against it
    and its funding rows are what explain the bankroll, so the row stays and
    stops being the active one.
    """
    with get_db() as conn:
        return _apply(factory.hedge_retire(conn, body, actor=actor), conn)
