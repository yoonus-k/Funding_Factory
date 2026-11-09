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

from . import factory, hedger
from .auth import ACTOR, DASHBOARD, MASTER
from .db import get_db

router = APIRouter()


def _apply(result: dict, conn):
    if not result.get("ok", True):
        conn.rollback()
        return JSONResponse(status_code=400, content=result)
    conn.commit()
    return result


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


@router.get("/factory/events")
def outbound(since: str = "0", for_role: str = "hedge", node_id: str = MASTER):
    """Events the other role has not collected yet.

    This is the `http` bus's hop two: the prop role posts, the hedge role polls.
    With the `direct` bus the hedge role gets them in one hop instead and this
    endpoint is just the catch-up path after an outage.
    """
    with get_db() as conn:
        return factory.outbound(conn, since=since, for_role=for_role)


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
def state():
    with get_db() as conn:
        return factory.state(conn)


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
    """
    with get_db() as conn:
        return _apply(factory.open_lineage(conn, body, actor=actor), conn)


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
    """A stage ended. `outcome` is 'passed' or 'blown'."""
    with get_db() as conn:
        return _apply(factory.advance(conn, body, actor=actor), conn)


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
