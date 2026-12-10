"""THE FACTORY OPERATIONS, once. `factory_api` and any CLI both call these.

Lineage lifecycle, event ingestion, the dashboard payload. The hedge MATH is in
`hedger.py`; this is the bookkeeping around it.

**This module writes almost no SQL against the existing tables, deliberately.**
`control.account_add`, `control.promote` and `control.account_close` already own
buying an evaluation, moving it up a level and closing it -- including the fee
cash-flow row, the seat the router has to free, the phase_transition row and the
audit entry. Re-implementing any of that here would be the second copy of a model
this repository has already shipped once and regretted. What the factory adds is
the hedge ledger either side of those calls.

Same contract as `control.py`: a refusal is a dict with `ok: False` and a reason,
not an exception.

PERCENT UNITS
-------------
`firm` stores percentages as WHOLE NUMBERS -- `eval_fail_pct = 10.0` means 10%.
`hedger.StageParams` keeps them that way and exposes `*_points`, which is also
what the workbook and the agent use. Nothing in the factory divides by 100 except
where a fraction is genuinely wanted.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, timedelta

from tradesync.live import db, schema
from tradesync.live.copier import control, fleet
from tradesync.live.guards import news, safety
from tradesync.live.hedge import hedger

STAGE_NEXT = schema.PHASE_NEXT
LIVE_STATES = ("pending", "held", "confirmed", "open", "closing")

#: The order types that REST at the broker rather than filling on arrival.
#: Values are `prop_hedge.core.events.OrderType`, which crosses the wire as its
#: string.
PENDING_TYPES = ("limit", "stop", "stop_limit")


def _placed_state(ev) -> str:
    """What a HEDGE_PLACED actually created.

    **A RESTING MIRROR IS NOT AN OPEN POSITION**, and this branch used to write
    a literal `'open'` for both. A pending prop order is mirrored as a pending
    order at the same price -- that is the whole reason entry basis is zero by
    construction -- so for the entire time both legs are waiting, the board
    said two positions were open, the lots were counted as live cover, and the
    only hint that nothing had traded was an empty `hedge_entry` column.
    """
    return ("pending"
            if str(ev.get("order_type") or "").lower() in PENDING_TYPES
            else "open")
#  While open, `prop_account.status` mirrors `phase`; on close control.py writes
#  'failed' for a blow-up and 'completed' otherwise. The factory reads those
#  rather than inventing 'blown'/'graduated' of its own.
OPEN_STATUSES = schema.PHASES


#  `db.now()` is naive UTC and byte-compatible with every timestamp already on
#  disk -- see its docstring. An offset-aware stamp here made `fleet.node_status`
#  raise on the subtraction, so the Factory tab could not render at all.
from tradesync.live.db import now


#: How recently an identical hedge transfer has to have been recorded before
#: `hedge_movement` asks whether it was meant twice. Short on purpose: two
#: deliberate transfers of the same size minutes apart are an ordinary thing,
#: and a guard that argues with ordinary things gets clicked through. See the
#: comment in `hedge_movement` for the 4 Nov 2026 double pull it is named for.
DUPLICATE_TRANSFER_SECONDS = 180.0


def _refuse(why: str, **extra) -> dict:
    return {"ok": False, "reason": why, **extra}


def _ok(**extra) -> dict:
    return {"ok": True, **extra}


# ---------------------------------------------------------------------------
# Lineage lifecycle
# ---------------------------------------------------------------------------

def active_lineage(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The one account the factory is currently running.

    A factory lineage is an account with a hedge ledger and no `closed_at`. The
    join matters: the ladder's own funded accounts are in this table too and must
    never be picked up as something to hedge.
    """
    # `retired_at` AND `closed_at`, and both are load-bearing. A blown
    # lineage closes the account; a graduated one hands it back open, at
    # `funded`, for the ladder to seat. Without the first clause that
    # handed-back account stays the active lineage for ever -- the Factory
    # tab goes on drawing it, `advance` would settle it a second time, and
    # the next challenge cannot be bought because one is "still live".
    return conn.execute("""
        SELECT a.* FROM prop_account a
          JOIN hedge_ledger l USING (account_id)
         WHERE a.closed_at IS NULL AND l.retired_at IS NULL
         ORDER BY a.account_id DESC LIMIT 1""").fetchone()


def _effective_target(plan: dict | None, p) -> float:
    """The climb this account is actually working toward, in points.

    The firm's `funded_lock_pct` unless this lineage has a payout target of
    its own, which every funded one in the factory does -- see
    `hedger.payout_plan` and `factory.refresh_payout_target`. An EVALUATION
    has no payout target and falls through to the firm's figure, which for it
    is the real one.
    """
    # `payout_plan` PROJECTS a funded target during an evaluation, so having
    # one is not being held to it: a 2% challenge read as passed at 0.5%.
    if plan and p.payout_eligible:
        tgt = plan.get("target_pct")
        if tgt is not None and float(tgt) > 0:
            return float(tgt)
    return float(p.target_points)


def _resolve_stake(conn: sqlite3.Connection, body: dict,
                   fee: float) -> tuple[float, float]:
    """`(sunk, carried_in)` from whatever the caller spelled it as.

    **THE FORM ASKS FOR THE PART IT CANNOT KNOW, not the total.** It used to
    ask for the fee AND the total sunk cost, with the second one defaulting to
    the first, and nothing on the screen said whether the total included the
    fee or sat on top of it. It included it -- so "600 fee, 1,800 sunk" and
    "600 fee, 1,200 of hedge losses" were the same purchase typed two ways,
    and only one of them was right.

    Now there is one unknown, `carried_in`, and

        sunk = fee + carried_in

    is stated on the screen as it is typed. `sunk_cost` is still accepted,
    because `fleetctl` and anything already posting to the API spell it that
    way; given it, `carried_in` is whatever it has over the fee.
    """
    carried = body.get("carried_in")
    if carried not in (None, ""):
        # An EXPLICIT figure, including an explicit 0, which is the operator
        # writing the shortfall off. `not in (None, "")` is what keeps those
        # two apart, and it has to: silence and zero mean opposite things
        # here, exactly as they do for `keep_cash` and `reseat`.
        carried = abs(float(carried))
        return fee + carried, carried
    sunk = body.get("sunk_cost")
    if sunk not in (None, ""):
        sunk = abs(float(sunk))
        return sunk, max(0.0, sunk - fee)

    # **SILENCE USED TO MEAN ZERO, AND ZERO WAS WRONG.** A frozen K does not
    # return the whole sunk (I5, and `hedger.outstanding_carry` has the
    # arithmetic), so a chain that has buried a challenge is owed money its
    # successor must recover before `payout_plan` can honestly call the chain
    # square. It was dropped: account 1 blew owing 37.82 and account 2 opened
    # ninety-four seconds later at `carried_in: 0.0`, so every K on it was
    # struck 4% light and its break-even read 1.3007% against a true 1.3623%.
    #
    # **The default is to carry, and that is the direction the repo's own rule
    # points.** `keep_cash` and `reseat` were both fixed because a caller that
    # said nothing was taken to have asked for the destructive outcome; here
    # the destructive outcome is the ZERO -- it silently writes off real money
    # and under-sizes the hedge. Under-cover is the safe direction for I3, so
    # nothing is put at risk by defaulting the other way; what is at risk is
    # the operator believing a target has cleared a chain that it has not.
    #
    # A write-off stays one keystroke away: pass `carried_in: 0`.
    return _carry_default(conn, fee)


def _carry_default(conn: sqlite3.Connection, fee: float) -> tuple[float, float]:
    """`(sunk, carried_in)` for a purchase that named neither.

    Wrapped so `open_preview` and `open_lineage` cannot drift, and so a
    failure to read the chain degrades to the OLD behaviour rather than
    refusing a purchase. A buy that cannot happen because the carry lookup
    broke would be this fix costing more than the bug: the fee is a real
    charge on a card and the operator is standing at the dialog.

    **The fallback ALERTS rather than passing quietly.** Opening at the fee
    alone is precisely the defect this function exists to end, so a silent
    retreat to it would reinstate the bug under a `try`. This module has no
    logger and should not grow one for a line nobody reads; an alert is the
    surface the operator already watches.
    """
    try:
        carry = max(0.0, round(float(
            hedger.outstanding_carry(conn)["amount"]), 2))
    except Exception as exc:
        safety.raise_alert(
            conn, "carry_lookup_failed", "warn",
            "could not work out what the previous lineage left owing - this "
            "purchase opened at its fee alone, so check carried-in by hand",
            dedupe_key="carry_lookup_failed",
            detail={"error": repr(exc), "fee": fee,
                    "note": "hedger.outstanding_carry raised. The stake may "
                            "be short by whatever the last blow-up did not "
                            "recover; `edit_lineage` corrects it."})
        return fee, 0.0
    return fee + carry, carry


def open_lineage(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Buy a challenge, and freeze K for it.

    `phase`, `opening_balance` and `sunk_cost` all default to what a freshly
    bought Phase 1 account means -- eval1, the firm's start balance, and the
    fee -- so the ordinary purchase is still two fields. They exist because an
    evaluation does not have to be hedged from its first trade to be worth
    hedging, and one that reached Phase 2 unhedged still has a fee to win back
    and a fall to be insured against.

    SEQUENTIAL: refuses while one is still live. One account at a time is the
    whole design -- concurrency belongs to the ladder, downstream of graduation.
    It is also what keeps hedge exposure to a single account's worth; two hedged
    accounts at this sizing would not be fundable on one bankroll.
    """
    # **SEQUENTIAL BY SETTING, NOT BY `if`** (multi-hedge Phase 2, item 7).
    #
    # This was a flat refusal and the docstring above still explains why:
    # one account at a time keeps hedge exposure to a single account's
    # worth, and two hedged accounts at this sizing would not be fundable
    # on one bankroll. All of that remains true at `max_lineages = 1`,
    # which is the shipped default and what the box runs today.
    #
    # What changes is that lifting it is an ACT -- a policy change, with
    # an audit row and a version -- rather than a deploy. And lifting it
    # alone is not enough: the refusal below also requires the allocator
    # to be ENFORCING, because a second lineage on a shared float with
    # nothing deciding who gets it is F2, the one irreversible fault in
    # the design. A margin call closes every hedge at once and every prop
    # position becomes naked at the same instant.
    #
    # So the order the plan insists on is enforced here rather than
    # merely documented: Phase 1 observes, Phase 2 throws the switch, and
    # only then can a second challenge be bought.
    pol_now = hedger.policy(conn)
    cap_lineages = max(1, int(pol_now.get("max_lineages") or 1))
    open_now = hedger.open_lineages(conn)
    if len(open_now) >= cap_lineages:
        live = active_lineage(conn)
        return _refuse(
            f"{len(open_now)} lineage(s) already open and `max_lineages` is "
            f"{cap_lineages}. The factory runs one challenge at a time until "
            f"that setting says otherwise; settle this one, or raise the "
            f"limit once the allocator is enforcing.",
            account_id=(live["account_id"] if live is not None else None))
    # **THE RESERVATION MONITORS; IT DOES NOT REFUSE A PURCHASE** (the
    # operator's decision, 9 Dec 2026). Buying a challenge puts nothing on
    # the float -- the first trade does -- and every trade is already gated
    # where it happens: `fleetroute` offers a signal only to an account whose
    # need fits the free float, logs a `factory_missed` when none does, and
    # raises `factory_deadlock` with the shortfall. Refusing here as well
    # only stopped an account being bought while repeating that gate. An
    # over-committed float is reported with the purchase, and stays on the
    # gate and the Portfolio tab, rather than blocking it.
    alloc_now = allocation(conn, pol_now)
    float_warning = None
    if open_now and alloc_now["verdict"] == "over":
        float_warning = (
            f"the float is over-committed: {alloc_now['committed']:,.2f} "
            f"reserved against {alloc_now['usable_equity']:,.2f} usable, "
            f"before this account's first trade. Trades that do not fit the "
            f"free float will be skipped until it is topped up.")

    firm_id = body.get("firm_id")
    if not firm_id:
        return _refuse("firm_id is required")
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (firm_id,)).fetchone()
    if firm is None:
        return _refuse(f"no such firm {firm_id!r}")

    fee = body.get("fee")
    fee = abs(float(fee)) if fee is not None else abs(float(firm["eval_fee"] or 0))

    # **WHICH STAGE, AND WHERE IT OPENS.** Both were `eval1` and "the firm's
    # start balance" until now, because every lineage was bought fresh. An
    # evaluation that reached Phase 2 before anyone thought to hedge it is
    # still a thing worth hedging, and it does not begin at Phase 1.
    stage = str(body.get("phase") or "eval1").strip().lower()
    if stage not in hedger.STAGES:
        return _refuse(f"phase must be one of {', '.join(hedger.STAGES)}, "
                       f"not {stage!r}")
    p1 = hedger.stage_params(conn, firm, stage)

    default_start = float(
        (firm["funded_start_balance"] if stage == "funded"
         else firm["eval_start_balance"]) or 0.0)
    start = body.get("starting_balance")
    start = default_start if start in (None, "") else abs(float(start))

    # **NEVER BELOW THE STARTING BALANCE.** The house rule, and it is also the
    # only direction the arithmetic is safe in: K is sized on the fall still
    # available, so opening BELOW the start leaves less of it than the firm's
    # max loss and a blow-up returns less than was sunk. Opening above leaves
    # more, which `hedger._spans_for` prices correctly. Refused rather than
    # priced, because an account already down is a worse bet than a fresh one
    # at the same fee and the hedge cannot fix that.
    opening = body.get("opening_balance")
    opening = start if opening in (None, "") else abs(float(opening))
    if start > 0 and opening < start - 0.005:
        return _refuse(
            "an account opens in the factory at its starting balance or "
            "better. {} is {:,.2f} below the {:,.2f} this {} starts at -- the "
            "hedge would be sized on a shorter fall than the fee it has to "
            "win back.".format(format(opening, ",.2f"), start - opening,
                               start, stage),
            opening_balance=opening, starting_balance=start)

    target_price = start * (1.0 + p1.target_pct)
    if start > 0 and opening >= target_price - 0.005:
        return _refuse(
            "{} is already at or past the {} target of {}. There is nothing "
            "for a hedge to cover; book the stage instead.".format(
                format(opening, ",.2f"), stage, format(target_price, ",.2f")),
            opening_balance=opening, target=round(target_price, 2))

    # **THE FEE AND THE SUNK COST ARE TWO DIFFERENT NUMBERS, and they have
    # been the same one since day one because a fresh lineage has only ever
    # spent the fee.**
    #
    #   fee        what left your CARD          -> a bankroll cash_flow row
    #   sunk_cost  what the hedge must WIN BACK -> the ledger, and nothing else
    #
    # They part company the moment a lineage starts at a later stage. An
    # account that cost 600, where the hedge lost 600 in Phase 1 and 1,200 in
    # Phase 2 and is now funded, has 2,400 to win back -- and 1,800 of that
    # left the FLOAT weeks ago and is already in the float's balance. Writing
    # it as a cash flow now would count it twice and leave the bankroll wrong
    # by 1,800. Only the fee is money moving today.
    #
    # Left at the 600 default instead, K would be a quarter of what it should
    # be, a blow-up would return 638, and the system would report a lineage
    # that settled at zero while 1,762 of it did not come back.
    sunk, carried = _resolve_stake(conn, body, fee)

    # **THERE IS NO SECOND ANSWER TO "WHAT PAID FOR THIS".** A prop firm is
    # paid by card, out of your own money. The hedge float is money sitting at
    # a broker so it can carry a position, and moving it to the bankroll is a
    # REAL act the operator performs at the broker -- so it is recorded when
    # they say they did it, from the Hedge tab's withdraw button, and never as
    # a side effect of a purchase.
    #
    # The side effect is what went wrong twice in one day. 16 Oct 2026: the
    # first version booked the fee straight against the float, so the books
    # read 2,400 against a broker holding 3,000. The second version recorded a
    # withdrawal first -- correct bookkeeping, and still wrong, because nothing
    # moved at the broker either: buying attempt 17 wrote a 600 withdrawal that
    # never happened, the attempt was then deleted, and the bankroll was left
    # 600 richer than it was with the float's book 600 short of Exness.
    #
    # One action, one meaning. The operator asked for exactly this.
    if str(body.get("paid_from") or "bankroll").strip().lower() \
            not in ("", "bankroll"):
        return _refuse(
            "a challenge fee is always a bankroll expense. To move money out "
            "of a hedge float, record the withdrawal itself from the Hedge tab "
            "-- that is a real transfer at the broker and it belongs on its own "
            "row.")

    # `prop_account` is UNIQUE on (firm_id, broker_login, broker_server), and a
    # challenge is normally bought BEFORE its credentials arrive by email -- so a
    # blank login is the honest starting state, and two blanks would collide.
    # Placeholders keep lineages distinct until `control.account_credentials`
    # fills in the real ones.
    # **ONLY IF THE FLOAT CARRIES ITS FIRST TRADE** (contract 4.6, v55),
    # when `admit_next_trade` is on: the first trade's need on top of every
    # open trade's. Off by default -- the simulator measured it changes
    # nothing under adaptive routing -- and the dialog shows the answer
    # either way.
    if hedger.open_lineages(conn):
        from tradesync.live.hedge import fleetroute
        adm = fleetroute.admission(conn, firm, stage, sunk=sunk, start=start)
        if adm["enforced"] and not adm["fits"]:
            return _refuse(
                f"the float carries {adm['free']:,.2f} free and this "
                f"challenge's first trade needs {adm['need']:,.2f}"
                + (f" -- {adm['short_by']:,.2f} short" if adm["known"]
                   else " -- and the float reading is stale")
                + ". Add money to the hedge account, or switch off 'buy only "
                "when the float carries the first trade' in the settings.")

    login = str(body.get("broker_login") or "").strip()
    server = str(body.get("broker_server") or "").strip()
    if (bad := _login_problem(conn, login)):
        return _refuse(bad)
    if login:
        server = server or _server_for(conn, login) or "pending"
        _release_login(conn, login, server)
    if not login:
        seq = conn.execute("SELECT COALESCE(MAX(account_id),0)+1 n "
                           "FROM prop_account").fetchone()["n"]
        login, server = f"pending-{seq}", server or "pending"

    # The fee, against the BANKROLL. One row, and it is NOT refused when the
    # bankroll is short: a fee larger than the cash on hand is a true thing to
    # record, and the operator's instruction was explicit -- it shows as a
    # negative `available` until a withdrawal or a deposit covers it. Refusing
    # here would mean the books could not describe something that had already
    # happened, which is the one failure a ledger cannot recover from.
    added = control.account_add(
        conn, firm_id=firm_id, login=login, server=server,
        label=body.get("label") or "factory", phase=stage,
        starting_balance=start,
        charge_fee=True, fee=fee,
        # NO `risk_pct` FROM HERE. It used to be seeded with the stage's
        # nominal max-loss/N, which no longer exists -- and it never belonged
        # to the factory anyway: `prop_account.risk_pct` is what the SLAVE EA
        # sizes a copied trade to, and the factory's prop account is traded by
        # hand. `account_add`'s own 1% default stands, and `fleetctl account
        # risk` sets it if this account is ever put on the copier.
        actor=actor,
        note=body.get("note") or "funding factory lineage")
    if not added.get("ok", True):
        return added
    account_id = int(added["account_id"])

    # **THE BOOKS OPEN WHERE THE OPERATOR SAYS, NOT AT THE FIRM'S START.**
    # `account_add` seeds every balance from `starting_balance` and opens the
    # day there, which is right for a fresh account and wrong for one that
    # begins at 101,500. Restated here rather than threaded through
    # `account_add`, because this is the only caller that can open anywhere
    # else and the ladder's own path must keep its one meaning.
    if abs(opening - start) >= 0.005:
        stamp = now()
        conn.execute("""UPDATE prop_account SET balance=?, equity=?,
                            peak_balance=?, trough_balance=?, updated_at=?
                          WHERE account_id=?""",
                     (opening, opening, opening, opening, stamp, account_id))
        fleet.open_a_fresh_day(conn, account_id, opening, stamp=stamp)

    # The sunk cost is everything the hedge must recover. On a fresh lineage
    # that is the fee and nothing else; see the note above for when it is not.
    started = hedger.start_stage(conn, account_id, stage, sunk_cost=sunk,
                                 entry_balance=opening)
    # **AND THE PART OF IT THAT HAPPENED ELSEWHERE, on the ledger, once.** It
    # is not a stage fact: `start_stage` runs again every time K is re-frozen
    # and this must not move when it does. Everything that reports a RESULT
    # reads it -- `_lineage_net`, `journey`, the Hedge tab's history and
    # `hedger.effectiveness` -- because it is the only component of the stake
    # with no row of its own anywhere else.
    hedger.set_carried_in(conn, account_id, carried)

    # **THE ALERT DOES NOT OUTLIVE ITS CONDITION.** `advance` raises
    # `lineage_shortfall:<id>` naming money a dead lineage did not recover,
    # and the whole of what it asks for is that the figure walk into the next
    # purchase. It just has. Leaving the alert up would teach the operator to
    # scroll past an alert that is already answered, which is the lesson
    # `recon_drift` cost 2,154 repeats to learn.
    #
    # Keyed by the SOURCE lineage, not this one, and cleared only when the
    # chain is square -- a partial carry leaves it standing, because it is
    # still true. `outstanding_carry` is re-read AFTER the write for exactly
    # that reason: the question is what is left, not what was taken.
    if carried > 0.005:
        try:
            left = hedger.outstanding_carry(conn)
            if float(left["amount"]) <= 0.005:
                for src in left.get("sources") or []:
                    safety.clear_alert(
                        conn, f"lineage_shortfall:{src['account_id']}")
        except Exception:
            # The carry is recorded; a stale alert is cosmetic beside it.
            pass

    safety.audit(conn, actor, "factory.open_lineage", "prop_account", account_id,
                 after={"fee": fee, "sunk_cost": sunk, "carried_in": carried,
                        "phase": stage,
                        "starting_balance": start, "opening_balance": opening,
                        "k_per_percent": started["k_per_percent"],
                        "cover_points": started["cover_points"],
                        "climb_points": started["climb_points"],
                        "max_loss_pct": p1.mll_points,
                        "paid_from": "bankroll"})
    out = {"ok": True, "account_id": account_id, "fee": fee,
           "paid_from": "bankroll", **started}
    if float_warning:
        out["warning"] = float_warning
    return out


def _login_problem(conn: sqlite3.Connection, login: str,
                   mine: int | None = None) -> str:
    """Why this login cannot be used, or ''. One login is one live account:
    the login is how every event is attributed."""
    if _login_is_unset(login):
        return ""
    r = conn.execute(
        "SELECT account_id, label FROM prop_account WHERE broker_login=? "
        "   AND closed_at IS NULL AND account_id IS NOT ?",
        (login, mine)).fetchone()
    return "" if r is None else (
        f"login {login} already belongs to account {r['account_id']}. Each "
        f"account needs its own login")


def _release_login(conn: sqlite3.Connection, login: str, server: str) -> None:
    """Let a login that a FINISHED account used be used again.

    A demo is reset and traded again, and `UNIQUE (firm, login, server)` binds
    closed rows too -- so the second purchase died on the constraint. The old
    row keeps its login, which its history is drawn from; only the server name
    beside it says whose it was.
    """
    if _login_is_unset(login):
        return
    for r in conn.execute("SELECT account_id, broker_server FROM prop_account "
                          "WHERE broker_login=? AND closed_at IS NOT NULL",
                          (login,)).fetchall():
        if str(r["broker_server"]) == server:
            conn.execute("UPDATE prop_account SET broker_server=? "
                         "WHERE account_id=?",
                         (f"{server} (account {r['account_id']}, closed)",
                          r["account_id"]))


def _server_for(conn: sqlite3.Connection, login: str) -> str:
    """The server name the terminal on this login reports, if one does."""
    for r in conn.execute("SELECT facts FROM factory_heartbeat WHERE "
                          "role='prop' ORDER BY last_ping DESC"):
        try:
            f = json.loads(r["facts"] or "{}")
        except (ValueError, TypeError):
            continue
        if str(f.get("broker_login") or "") == login:
            return str(f.get("broker_server") or "")
    return ""


def open_preview(conn: sqlite3.Connection, body: dict) -> dict:
    """What buying this would freeze, before a row is written.

    **THE PURCHASE DIALOG NEVER SHOWED WHAT THE FEE BOUGHT.** Its own hint
    said the fee is the sunk cost K is derived from and that a wrong price is
    a wrong hedge size for the whole lineage -- and then the number was typed
    into a box and the account existed. K arrived afterwards, in a toast.
    Changing the firm changed the target, the fail line and the list price,
    and nothing on the screen moved.

    Every figure here comes from `hedger.quote`, which IS `start_stage`'s
    arithmetic, so the screen cannot disagree with what the button does.
    Writes nothing and takes no lock.
    """
    firm_id = body.get("firm_id")
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (firm_id,)).fetchone() if firm_id else None
    if firm is None:
        return _refuse(f"no such firm {firm_id!r}")

    stage = str(body.get("phase") or "eval1").strip().lower()
    if stage not in hedger.STAGES:
        return _refuse(f"phase must be one of {', '.join(hedger.STAGES)}")

    fee = body.get("fee")
    fee = abs(float(firm["eval_fee"] or 0)) if fee in (None, "") \
        else abs(float(fee))
    start = float((firm["funded_start_balance"] if stage == "funded"
                   else firm["eval_start_balance"]) or 0.0)
    given = body.get("starting_balance")
    if given not in (None, ""):
        start = abs(float(given))
    opening = body.get("opening_balance")
    opening = start if opening in (None, "") else abs(float(opening))
    sunk, carried = _resolve_stake(conn, body, fee)

    q = hedger.quote(conn, firm, stage, sunk_cost=sunk,
                     start_balance=start, entry_balance=opening)

    # What the float can carry, which is the one figure nothing else on the
    # page would have told you until the first trade was refused.
    cap = hedger.capacity_lots(conn)
    lots = float(q["lots_per_prop_lot"])
    bank = _factory_bankroll(conn)

    # **WHAT CANNOT BE DETECTED HERE, AND WHAT CAN.**
    #
    # A blow-up now returns the sunk cost BY CONSTRUCTION -- that is what
    # sizing K on the real span means -- so comparing the two can never find
    # anything. The danger has moved: it is no longer a wrong span, it is a
    # wrong SUNK COST. Claim 2,400 was spent on an account that cost 600 and
    # the hedge is four times the size it should be, a blow-up returns 2,400
    # of which 1,800 is profit, and failing the challenge becomes the outcome
    # worth having.
    #
    # The system cannot know what the hedge really spent off its own books.
    # What it knows is the fee, so the EXCESS over the fee is what it reports
    # and the dialog colours. Claiming it is legitimate -- that is the whole
    # point of the field -- but it is a claim, and it is the one number on
    # that form that can quietly invert the model's incentive.
    claimed = round(carried, 2)

    # **WHERE THAT NUMBER CAME FROM, because the dialog pre-fills it now.**
    # `_resolve_stake` defaults carried-in to whatever the chain has spent and
    # not recovered, which is right and is also a figure appearing in a box
    # the operator did not type -- and this is the one field on the form that
    # can invert the model's incentive. So the preview carries the derivation
    # beside it: the total, what has already been handed on, and which dead
    # lineages it is owed by. A pre-filled number with no provenance is a
    # number the operator is right to distrust and wrong to accept.
    try:
        chain = hedger.outstanding_carry(conn)
    except Exception as exc:
        chain = {"amount": 0.0, "unrecovered_total": 0.0,
                 "already_carried": 0.0, "sources": [], "error": repr(exc)}

    # And what a lineage may NOT open at. Reported rather than refused,
    # because a preview whose job is to explain cannot answer "no" and stop
    # there -- the dialog disables the button and shows this.
    # `open_lineage` refuses for real, on the same two conditions.
    blocked = None
    if start > 0 and opening < start - 0.005:
        blocked = ("{:,.2f} is {:,.2f} below the {:,.2f} this {} starts at. "
                   "An account opens in the factory at its starting balance "
                   "or better.").format(opening, start - opening, start, stage)
    elif start > 0 and opening >= q["target_price"] - 0.005:
        blocked = ("{:,.2f} is already at or past the {} target of {:,.2f}. "
                   "There is nothing for a hedge to cover.").format(
                       opening, stage, q["target_price"])

    blocked = blocked or _login_problem(
        conn, str(body.get("broker_login") or "").strip()) or None

    # The float's answer for this challenge's first trade (contract 4.6).
    admit = None
    if hedger.open_lineages(conn):
        from tradesync.live.hedge import fleetroute
        try:
            admit = fleetroute.admission(conn, firm, stage, sunk=sunk,
                                         start=start)
        except Exception as exc:                    # noqa: BLE001
            admit = {"error": str(exc)}
        if admit and admit.get("enforced") and not admit.get("fits"):
            blocked = blocked or (
                f"the float carries {admit['free']:,.2f} free and the first "
                f"trade needs {admit['need']:,.2f}")

    p = hedger.stage_params(conn, firm, stage)
    # The quote already carries stage, sunk_cost, starting_balance and
    # entry_balance, so they are spread in rather than named twice -- two
    # sources for one figure on a screen whose whole job is to be trusted.
    return _ok(
        firm_id=firm["firm_id"], fee=fee, opening_balance=opening,
        target_pct=p.target_points, max_loss_pct=p.mll_points,
        list_fee=float(firm["eval_fee"] or 0),
        bankroll=bank.get("available"),
        blocked=blocked, admission=admit,
        funded=hedger.funded_outlook(conn, firm, stage, sunk_cost=sunk,
                                     start_balance=start,
                                     entry_balance=opening),
        claimed_over_fee=claimed, carried_in=claimed,
        carry_available=float(chain.get("amount") or 0.0),
        carry_sources=chain.get("sources") or [],
        carry_already=float(chain.get("already_carried") or 0.0),
        capacity_lots=float(cap["lots"]),
        capacity_action=str(cap["action"]),
        prop_lots_affordable=(float(cap["lots"]) / lots) if lots > 0 else None,
        **{k: v for k, v in q.items()
           if k not in ("friction_state", "lambda_exec", "lambda_basis")})


def edit_lineage(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Correct what was typed wrong when the challenge was bought.

    **Not a second way to run the lifecycle.** The stage, the balance and the
    hedge history are outcomes, and they move only through `advance` and
    `graduate`. What is editable here is what a human entered by hand at
    purchase and can simply have got wrong: the fee, the label, and the broker
    login, which usually arrives by email a day after the account does.

    The two money fields are the ones with teeth. The stake is
    `fee + carried_in` and K is derived from it, so an account opened at the
    wrong price hedges at the wrong size for its entire life -- and the error
    is invisible, because every number downstream of it stays
    self-consistent. (`carried_in` is hedge losses taken in phases played
    before the factory saw the account; it is zero for anything bought
    fresh.) Correcting either does three things at once:

      * rewrites the `eval_fee` cash-flow row so the bankroll matches the card
        statement, with the old figure kept in the audit log -- the same repair
        `control.account_credentials` makes for a mistyped login. **Only the
        fee does this**: money lost hedging an earlier phase left the float
        when it was lost, and booking it today would count it twice;
      * shifts the ledger's sunk cost by the DELTA rather than resetting it, so
        friction a passed stage has already booked survives the correction;
      * re-freezes K through `hedger.start_stage`, which bumps the mandate
        version; agents pick it up within `mandate_refresh_seconds`.
    """
    account_id, why = _which_lineage(conn, body.get("account_id"))
    if not account_id:
        return _refuse(why)
    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        return _refuse("no such account {}".format(account_id))
    if account["closed_at"] is not None:
        return _refuse(
            "account {} is closed. A settled lineage is the record of what "
            "happened -- correct it before it settles, or delete it if it "
            "should never have existed.".format(account_id))
    led = hedger.read_ledger(conn, int(account_id))
    if led is None:
        return _refuse("account {} has no hedge ledger - it is not a factory "
                       "lineage".format(account_id))

    before, after = {}, {}

    # ---- the cosmetic one --------------------------------------------------
    label = body.get("label")
    if label is not None:
        label = str(label).strip()
        if label and label != account["label"]:
            before["label"], after["label"] = account["label"], label
            conn.execute("UPDATE prop_account SET label=?, updated_at=? "
                         "WHERE account_id=?", (label, now(), account_id))

    # ---- the credentials, which control.py already owns --------------------
    login = str(body["broker_login"]).strip() if body.get("broker_login") is not None else None
    server = str(body["broker_server"]).strip() if body.get("broker_server") is not None else None
    if (bad := _login_problem(conn, login or "", int(account_id))):
        return _refuse(bad)
    if login and not server and str(account["broker_server"]) in ("", "pending"):
        server = _server_for(conn, login) or None
    if login:
        _release_login(conn, login, server or str(account["broker_server"]))
    if login or server:
        moved = control.account_credentials(conn, int(account_id),
                                            login=login or None,
                                            server=server or None, actor=actor)
        if not moved.get("ok", True):
            return moved
        before["login"] = account["broker_login"]
        before["server"] = account["broker_server"]
        after["login"], after["server"] = moved["login"], moved["server"]

    # ---- the fee, and therefore K ------------------------------------------
    started = None
    if body.get("fee") is not None:
        try:
            fee = abs(float(body["fee"]))
        except (TypeError, ValueError):
            return _refuse("fee {!r} is not a number".format(body["fee"]))

        row = conn.execute(
            "SELECT COALESCE(SUM(ABS(amount)),0) AS paid FROM cash_flow "
            "WHERE account_id=? AND kind='eval_fee'", (account_id,)).fetchone()
        was = float(row["paid"])
        if abs(fee - was) > 1e-9:
            # Sum-then-replace rather than UPDATE on one row: correct even when a
            # reset was booked as a second eval_fee against the same account.
            conn.execute("DELETE FROM cash_flow WHERE account_id=? AND "
                         "kind='eval_fee'", (account_id,))
            if fee:
                booked = control.cash_add(
                    conn, kind="eval_fee", amount=fee, account_id=int(account_id),
                    firm_id=account["firm_id"],
                    at_ts=account["purchased_at"] or now(),
                    note="fee corrected on the factory lineage", actor=actor)
                if not booked.get("ok", True):
                    return booked

            # The DELTA, not the fee. A stage that passed has already booked what
            # the hedge actually cost into sunk; that is a measurement, and a
            # price correction has no business erasing it.
            sunk = max(0.0, float(led["sunk_cost"]) + (fee - was))
            started = hedger.start_stage(conn, int(account_id), account["phase"],
                                         sunk_cost=sunk, actor=actor)
            before["fee"], after["fee"] = was, fee
            before["sunk_cost"] = float(led["sunk_cost"])
            after["sunk_cost"] = sunk
            before["k_per_percent"] = float(led["k_per_percent"])
            after["k_per_percent"] = started["k_per_percent"]

    # **THE OTHER HALF OF THE STAKE.** Same delta treatment as the fee and
    # for the same reason: `sunk_cost` has each passed stage's measured
    # friction booked into it by now, and a correction to what was typed at
    # purchase has no business erasing a measurement. Without this the only
    # way to fix a mistyped carried-in was to delete the lineage and buy it
    # again, which throws away the hedge history with it.
    want = body.get("carried_in")
    if want not in (None, ""):
        want = abs(float(want))
        had = float(led["carried_in"] or 0.0)
        if abs(want - had) > 1e-9:
            sunk = max(0.0, float(conn.execute(
                "SELECT sunk_cost FROM hedge_ledger WHERE account_id=?",
                (account_id,)).fetchone()["sunk_cost"]) + (want - had))
            hedger.set_carried_in(conn, int(account_id), want)
            started = hedger.start_stage(conn, int(account_id),
                                         account["phase"], sunk_cost=sunk,
                                         actor=actor)
            before["carried_in"], after["carried_in"] = had, want
            after["sunk_cost"] = sunk
            after["k_per_percent"] = started["k_per_percent"]

    if not after:
        return _refuse("nothing to change - give a fee, carried-in, label, "
                       "login or server")

    note = body.get("note")
    if note is not None:
        conn.execute("UPDATE prop_account SET note=?, updated_at=? "
                     "WHERE account_id=?", (str(note), now(), account_id))
        after["note"] = str(note)

    safety.audit(conn, actor, "factory.edit_lineage", "prop_account", account_id,
                 before=before, after=after)
    out = {"ok": True, "account_id": int(account_id), "changed": after, "was": before}
    if started:
        out["k_per_percent"] = started["k_per_percent"]
        out["mandate_version"] = started.get("mandate_version")
    return out


def delete_lineage_preview(conn: sqlite3.Connection,
                           account_id: int | None = None) -> dict:
    """Exactly what deleting this lineage destroys, before anything is.

    Thin over `control.account_delete_preview`, so the row counts come from one
    place, plus the two questions specific to a factory lineage: has it taken
    real money, and has it actually hedged anything.
    """
    account_id, why = _which_lineage(conn, account_id)
    if not account_id:
        return _refuse(why)
    preview = control.account_delete_preview(conn, int(account_id))
    if not preview.get("ok", True):
        return preview
    row = conn.execute("""
        SELECT (SELECT COALESCE(SUM(amount),0) FROM cash_flow
                 WHERE account_id=? AND kind='payout') AS payout,
               (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow
                 WHERE account_id=? AND kind='eval_fee') AS fee,
               (SELECT COUNT(*) FROM hedge_position WHERE account_id=?) AS pairs,
               (SELECT firm_id FROM prop_account WHERE account_id=?) AS firm_id
    """, (account_id, account_id, account_id, account_id)).fetchone()
    preview["payout"] = float(row["payout"])
    # WHAT THIS WOULD HAND BACK. `control.account_delete` destroys the
    # account's `cash_flow` rows, the fee among them -- so the bankroll's
    # `available` RISES by it, and whether that is right is a question only the
    # operator can answer. See `delete_lineage`'s `keep_fee`.
    preview["fee"] = float(row["fee"])
    preview["firm_id"] = row["firm_id"]
    preview["hedge_pairs"] = int(row["pairs"])
    preview["net_result"] = _lineage_net(conn, int(account_id))

    # **WHAT THE DELETE LEAVES AT THE BROKER, which is the thing nobody was
    # told.** The pairs are detached rather than destroyed, so the money they
    # made or lost stays on the books and the float goes on reconciling --
    # deleting a record cannot move a balance at Exness. An operator who
    # thinks it can will then move money by hand to "tidy up" and not record
    # it, which is exactly how two unexplained movements got onto this
    # account on 22 Oct and cancelled each other so well that nothing noticed.
    settled = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(realised_pnl - exec_cost), 0) net "
        "  FROM hedge_position WHERE account_id=? AND state='closed'",
        (account_id,)).fetchone()
    preview["hedge_pairs_settled"] = int(settled["n"] or 0)
    preview["hedge_net"] = round(float(settled["net"] or 0.0), 2)
    preview["leaves_behind"] = (
        "" if not settled["n"] else
        f"This attempt's hedge settled {int(settled['n'])} trade(s) for "
        f"{float(settled['net']):+,.2f} at the float. That money is AT THE "
        f"BROKER and stays there -- deleting the attempt detaches those "
        f"trades, it does not move a balance. If you also move money at the "
        f"broker, record it on the Hedge tab or the books will drift.")
    return preview


def delete_lineage(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Erase a lineage that should never have existed.

    **This is not `advance outcome=blown`, and the difference matters more here
    than anywhere else on the page.** Settling as blown is a RESULT: it says a
    challenge was bought and lost, and it is counted in the pass rate, in the
    friction estimate and in the net that the whole model is judged by. A
    lineage opened against the wrong firm, at the wrong fee, or as a rehearsal
    is not a loss, and recording it as one poisons precisely the numbers the
    factory exists to measure.

    Guarded twice: the account id must be typed back (`control.account_delete`'s
    own rule, kept rather than re-invented), and a lineage that has received a
    PAYOUT is refused outright -- at that point real money moved, and the record
    of it is worth more than the tidiness.

    **AND THE FEE SURVIVES BY DEFAULT.** `control.account_delete` destroys the
    account's `cash_flow` rows, and until now the `eval_fee` went with them --
    so erasing an attempt handed its fee back to the bankroll. 16 Oct 2026:
    attempt 17 was bought and deleted minutes later, and `available` rose by
    600 for money that had genuinely left. Deleting the RECORD of a purchase
    does not un-pay a prop firm.

    So the fee is detached rather than destroyed: `account_id -> NULL` with a
    note naming the attempt it belonged to. `fleet.bankroll` sums `eval_fee` by
    kind, so the expense still counts; what is lost is the attribution to an
    account that no longer exists, which is exactly what deleting it means.

    `keep_fee=False` is the other answer, and it is a real one -- a lineage
    opened against the wrong firm, as a rehearsal, or at a fee that was never
    actually charged. Only the operator knows whether money moved, so the
    dashboard asks, and the default is the one that cannot invent money.

    **AND THE HEDGE PAIRS SURVIVE, FOR THE SAME REASON THE FEE DOES.**
    `hedge_position` is in `ACCOUNT_TABLES`, so the delete took every pair the
    lineage ever opened -- and those pairs are REAL POSITIONS THAT REALLY
    TRADED at a real broker. Account 24's two pairs had earned 453.92 net,
    which is sitting in the Exness float right now: destroying the record of
    them left the float's book at 3,000.00 against a broker balance of
    3,453.92, a 453.92 drift and a `hedge_ledger_drift` critical, for money
    that had not gone anywhere.

    `control.account_delete`'s own docstring claimed this door "refuses while
    the hedge still holds pairs against it". It did not; nothing checked.

    So, exactly as with the fee: `account_id -> NULL`, keeping
    `hedge_account_id` so the float still reconciles and `fleet.bankroll`
    still counts the money, with a note naming the attempt they belonged to.
    What is lost is the attribution to an account that no longer exists, which
    is what deleting it means.

    A pair that is still OPEN is refused outright. That is a live position at
    a broker, paired with a prop leg this is about to erase all knowledge of,
    and no record change can close it.
    """
    account_id, why = _which_lineage(conn, body.get("account_id"))
    if not account_id:
        return _refuse(why)
    preview = delete_lineage_preview(conn, int(account_id))
    if not preview.get("ok", True):
        return preview

    if preview["payout"] > 0 and not body.get("force"):
        return _refuse(
            "account {} has received {:,.2f} in payouts. That is real money and "
            "the record of it is worth keeping -- retire it with graduate, or "
            "pass force to delete it anyway.".format(account_id, preview["payout"]),
            account_id=int(account_id), payout=preview["payout"])

    # A LIVE HEDGE IS NOT A RECORD, IT IS A POSITION. Erasing the lineage
    # erases every trace of the prop leg it is paired with, and nothing here
    # can close either one. Settle or close it first.
    live = conn.execute(
        "SELECT prop_ticket, hedge_ticket, state FROM hedge_position "
        " WHERE account_id=? AND state IN ('open','pending') "
        "   AND hedge_ticket IS NOT NULL", (account_id,)).fetchall()
    if live and not body.get("force"):
        return _refuse(
            "account {} still has {} hedge position(s) open at the broker "
            "({}). Deleting the lineage cannot close them and would erase the "
            "prop legs they are paired with. Close them first.".format(
                account_id, len(live),
                ", ".join(str(r["hedge_ticket"]) for r in live)),
            account_id=int(account_id),
            open_pairs=[dict(r) for r in live])

    # BEFORE the delete, because the delete is what would take it. A detached
    # fee is no longer selected by `account_id=?`, so it simply survives.
    kept = 0.0
    if body.get("keep_fee", True) and preview["fee"] > 0:
        kept = preview["fee"]
        conn.execute(
            """UPDATE cash_flow
                   SET account_id = NULL,
                       note = COALESCE(NULLIF(note,'') || ' — ', '')
                              || 'fee for attempt #' || ? || ' ('
                              || COALESCE(?, 'unknown firm')
                              || '), erased ' || ?
                 WHERE account_id = ? AND kind = 'eval_fee'""",
            (int(account_id), preview.get("firm_id"), now()[:10], int(account_id)))

    # ...and the same for the pairs, and before the same delete. They are the
    # record of real positions at a real broker, and the money they made is
    # in the float whatever happens to this account row. `stage_id` goes with
    # the stage rows that are about to be deleted; `stage` keeps the name, so
    # a detached pair still says which phase it was opened in.
    detached = conn.execute(
        """UPDATE hedge_position
              SET account_id = NULL, stage_id = NULL,
                  note = COALESCE(NULLIF(note,'') || ' | ', '')
                         || 'attempt #' || ? || ' erased ' || ?
            WHERE account_id = ?""",
        (int(account_id), now()[:10], int(account_id))).rowcount

    result = control.account_delete(conn, int(account_id),
                                    confirm=body.get("confirm"), actor=actor,
                                    allow_factory=True)
    if not result.get("ok", True):
        return result
    safety.audit(conn, actor, "factory.delete_lineage", "prop_account", account_id,
                 before={"hedge_pairs": preview["hedge_pairs"],
                         "net_result": preview["net_result"],
                         "stage": preview.get("phase"),
                         "fee": preview["fee"]},
                 after={"deleted": result.get("deleted"), "fee_kept": kept,
                        "hedge_pairs_detached": detached})
    result["hedge_pairs"] = preview["hedge_pairs"]
    result["hedge_pairs_detached"] = detached
    result["fee_kept"] = kept
    return result


def advance(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Settle a stage and start the next, or end the lineage.

    `passed` books the stage's REALISED hedge cost into sunk and freezes a new K.
    `blown` ends the lineage -- and the whole point of the model is that it should
    settle at ~$0 net.
    """
    account_id, why = _which_lineage(conn, body.get("account_id"))
    if not account_id:
        return _refuse(why)
    outcome = str(body.get("outcome") or "").lower()
    if outcome not in ("passed", "blown"):
        return _refuse("outcome must be 'passed' or 'blown'")

    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        return _refuse(f"no such account {account_id}")
    stage = account["phase"]

    if outcome == "passed" and body.get("login"):
        if (bad := _login_problem(conn, str(body["login"]).strip(),
                                  int(account_id))):
            return _refuse(bad)
        _release_login(conn, str(body["login"]).strip(),
                       str(body.get("server") or account["broker_server"]))

    # Settle the ledger FIRST: close_stage reads stage_hedge_pnl, which the next
    # start_stage resets.
    settled = hedger.close_stage(conn, int(account_id), outcome=outcome)

    if outcome == "blown":
        closed = control.account_close(conn, int(account_id), "blown", actor=actor,
                                       at_seq=body.get("at_seq"),
                                       allow_factory=True)
        if not closed.get("ok", True):
            return closed
        hedger.revoke(conn, int(account_id), "lineage blown")
        # **AND BRING THE COVER HOME.** The hedge is what repays the sunk
        # cost; leaving it open on a dead lineage turns it from a hedge
        # into a naked position, and books the attempt at the full fee
        # while the money that would have offset it is still floating.
        blown_cover = settle_open_mirrors(
            conn, int(account_id),
            reason="the lineage blew - closing the cover it was holding",
            actor=actor)
        if blown_cover:
            safety.raise_alert(
                conn, "lineage_cover_settling", "warn",
                f"account {account_id} blew with {len(blown_cover)} mirror(s) "
                f"still live; a close was requested for each. The stage's "
                f"hedge result is not final until the agent reports them.",
                f"lineage_cover_settling:{account_id}",
                account_id=int(account_id))
        # Retired as well as closed, so the two readings agree: a blown
        # account is finished in both senses, and `FACTORY_OWNED_IDS` would
        # otherwise go on claiming it against a `closed_at` that already
        # says it is over.
        conn.execute("UPDATE hedge_ledger SET retired_at=?, updated_at=? "
                     "WHERE account_id=? AND retired_at IS NULL",
                     (now(), now(), account_id))
        _clear_ended_account_alerts(conn, int(account_id))
        net = _lineage_net(conn, int(account_id))
        # **A FROZEN K DOES NOT RETURN THE WHOLE SUNK, AND THIS USED TO DROP
        # THE REMAINDER ON THE FLOOR.** K is struck on the sunk cost at the
        # START of a stage and never re-derived mid-stage -- that rule is the
        # -$76,717 lesson in `hedger.py`'s own header and it is not negotiable.
        # The consequence nobody had followed through: an account that CLIMBED
        # before it died bled the hedge on the way up, so the sunk it owes is
        # larger than the one K was sized against, and the blow-up returns the
        # smaller figure. The difference is real money and it is gone.
        #
        # Measured here, on this box. Account 1, 17 Nov: sunk 600.00, the hedge
        # returned 562.18 net, and this very function recorded
        # `net_result: -37.82`. Ninety-four seconds later account 2 was opened
        # with `carried_in: 0.0`. The system MEASURED the shortfall, wrote it
        # to the audit log, and then opened the successor as though it had
        # never happened -- so every K on account 2 since has been struck
        # against a sunk cost that is $37.82 short of the truth.
        #
        # **It is raised, not applied.** `carried_in` is what the next lineage
        # walks in owing and `_resolve_stake` already takes it; what was
        # missing was anyone being told the number. Defaulting it silently
        # would be this function deciding on the operator's behalf -- the
        # mistake `keep_cash` and `reseat` were both fixed for, where a caller
        # that said nothing was taken to have asked. So the figure is named,
        # alerted and left for the hand that types the next purchase.
        shortfall = round(max(0.0, -float(net or 0.0)), 2)
        if shortfall > 0.005:
            safety.raise_alert(
                conn, "lineage_shortfall", "warn",
                f"account {account_id} blew owing {shortfall:,.2f} the hedge "
                f"did not return — carry it into the next lineage",
                dedupe_key=f"lineage_shortfall:{account_id}",
                # **NOT FILED UNDER THE DEAD ACCOUNT.** Settling a lineage
                # closes every condition that belonged to it, which is right:
                # a breach or a refusal on a corpse is nothing to act on. This
                # one is the opposite -- it is money the NEXT lineage must walk
                # in owing, so it has to outlive the one that lost it. The
                # account is named in the summary and in the key instead.
                account_id=None,
                detail={"unrecovered": shortfall, "stage": stage,
                        "sunk_cost": settled.get("sunk_cost"),
                        "net_result": net,
                        "note": "K is frozen for a stage, so a challenge that "
                                "climbed before it died returns only what K "
                                "was struck on. Open the next lineage with "
                                f"carried_in = {shortfall:,.2f} or this is a "
                                "real loss recorded nowhere."},
                once=True)
        safety.audit(conn, actor, "factory.blown", "prop_account", account_id,
                     after={"stage": stage, "net_result": net,
                            "unrecovered": shortfall, **settled})
        return {"ok": True, "account_id": account_id, "outcome": "blown",
                "stage": stage, "net_result": net,
                "unrecovered": shortfall,
                "carry_into_next": shortfall, **settled}

    # **THE FIRM DECIDES HOW MANY STEPS IT HAS.** A one-step firm leaves
    # `eval_p2_target_pct` empty and goes eval1 -> funded; everything else
    # keeps the default chain. `STAGE_NEXT` remains the vocabulary's
    # default and is what a caller with no firm row still gets.
    firm_row = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (account["firm_id"],)).fetchone()
    nxt = (hedger.firm_phase_next(firm_row, stage) if firm_row is not None
           else STAGE_NEXT.get(stage))
    if nxt is None:
        return _refuse(f"{stage} has no next stage - a funded account takes a "
                       f"payout instead; use /factory/graduate")

    # NOT control.promote, deliberately. That function moves a SEATED account up
    # a level and re-seats it through the router, refusing the promotion outright
    # if no seat is free -- correct for the ladder, wrong here. A factory lineage
    # is unseated by design: it is one account running on its own, and seating
    # only begins after graduation. Calling promote would also make the factory
    # require a fleet policy it has no use for.
    #
    # What a factory promotion is: new phase, books reset to the stage's starting
    # balance, a transition row, and fresh broker credentials if the firm has
    # issued them.
    stamp = now()
    start = float(account["starting_balance"] or 0)
    # **A FUNDED ACCOUNT OPENS AT THE FUNDED START, if the firm says they
    # differ.** `open_lineage` already picks `funded_start_balance` when a
    # lineage is bought straight into funded, so without this the same firm
    # could open a funded stage at two different balances depending on which
    # door the account came through. A no-op on all five firms on this box --
    # every one of them has the two set equal -- which is exactly why it would
    # have sat here unnoticed until the first firm that does not.
    #
    # Guarded on > 0: an unset column must not reset a live account to zero.
    if nxt == "funded":
        frm = conn.execute("SELECT funded_start_balance FROM firm WHERE firm_id=?",
                           (account["firm_id"],)).fetchone()
        funded_start = float((frm["funded_start_balance"] if frm else 0) or 0)
        if funded_start > 0:
            start = funded_start
            conn.execute("UPDATE prop_account SET starting_balance=? "
                         "WHERE account_id=?", (start, account_id))
    # EVERY FIGURE THE OLD STAGE LEFT BEHIND. `equity` and `max_drawdown_pct`
    # were missing: the first read eval1's floating P&L on an account whose
    # books had just been zeroed, and the second is a MAX accumulator, so the
    # drawdown eval1 ran up was carried into eval2 as a fact about eval2.
    conn.execute("""UPDATE prop_account SET phase=?, status=?, balance=?,
                        equity=?, peak_balance=?, trough_balance=?,
                        max_drawdown_pct=0, activated_at=?, updated_at=?
                    WHERE account_id=?""",
                 (nxt, nxt, start, start, start, start, stamp, stamp, account_id))
    # And the daily window starts again HERE, at the stage's own opening
    # balance, rather than wherever the next tick happens to land. See
    # `fleet.open_a_fresh_day`: the next tick is the OLD account's.
    fleet.open_a_fresh_day(conn, int(account_id), start, stamp=stamp)
    if body.get("login") or body.get("server"):
        conn.execute("UPDATE prop_account SET broker_login=COALESCE(?,broker_login), "
                     "broker_server=COALESCE(?,broker_server), updated_at=? "
                     "WHERE account_id=?",
                     (body.get("login"), body.get("server"), stamp, account_id))
    conn.execute("""INSERT INTO phase_transition (account_id, from_phase, to_phase,
                        reason, at_seq, at_ts, balance_at, confirmed_by)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (account_id, stage, nxt, "passed", body.get("at_seq"), stamp,
                  float(account["balance"] or start), actor))

    started = hedger.start_stage(conn, int(account_id), nxt)

    # The payout target follows from the new stage's ledger, so it is brought
    # up to date here as well as on every snapshot -- the transition is the
    # single largest move it ever makes, and waiting five seconds to show it
    # would be five seconds of the old stage's answer on screen.
    payout_target = refresh_payout_target(conn, int(account_id))

    # **THE PASS IS EXACTLY WHAT THE TARGET LOCK WAS WAITING FOR, AND THIS
    # FUNCTION USED TO LEAVE IT ON.** `safety.check_limits` locks an account
    # the moment it makes its stage target -- routing stops so the pass cannot
    # be traded away -- and `control.promote` lifts that lock at the end,
    # because recording the pass IS the thing it was holding out for. This is
    # the factory's own promotion path and it listed everything else a
    # promotion does (new phase, books reset, a transition row, fresh
    # credentials) while omitting that one line.
    #
    # Measured: account 2 locked at its eval2 target on 18 Nov, advanced
    # eval2 -> funded on 29 Nov at 11:50, and the first order placed
    # afterwards -- a XAUUSD buy limit at 23:24 -- was skipped
    # `account_locked`. It would have skipped every order after it, forever,
    # and here is why it cannot heal:
    #
    #   * `check_limits` gates the target lock on `phase != "funded"`, so a
    #     funded account is exempt and nothing re-evaluates the stale lock;
    #   * `router.evaluate` does not refuse a target lock outright, it asks
    #     whether a full loss could give the pass back -- `above_target =
    #     -room["target"]`. The books have been reset to the new stage, so
    #     that figure is the distance still TO the next target, negative.
    #     Negative clearance fails for any size, so no trade can ever pass.
    #
    # Any OTHER lock survives, exactly as in `control.promote`: a breached
    # fail line or an operator's own lock is about something else, and
    # clearing it here would be this function answering a question it was not
    # asked.
    unlocked = False
    held = conn.execute("SELECT routing_lock_reason FROM prop_account "
                        " WHERE account_id=?", (account_id,)).fetchone()
    if held is not None and held["routing_lock_reason"] == safety.TARGET_LOCK_REASON:
        unlocked = safety.unlock_account(conn, int(account_id), actor)
    # Keyed by the stage being LEFT. `check_limits` only ever tries the key
    # for the phase the account is on NOW, and it is never on this one again,
    # so an alert left here could not be taken down by anything. The
    # unsuffixed name goes too, for rows written before the suffix existed.
    safety.clear_alert(conn, f"{safety.TARGET_REACHED}:{account_id}")
    safety.clear_alert(conn, f"{safety.TARGET_REACHED}:{account_id}:{stage}")

    safety.audit(conn, actor, "factory.advance", "prop_account", account_id,
                 after={"from": stage, "to": nxt,
                        "sunk_cost": settled["sunk_cost"],
                        "booked_pass_cost": settled["booked_pass_cost"],
                        "k_per_percent": started["k_per_percent"],
                        "unlocked": unlocked})
    return {"ok": True, "account_id": account_id, "outcome": "passed",
            "from": stage, "to": nxt, "payout_target_pct": payout_target,
            "unlocked": unlocked, **settled, **started}


def refresh_payout_target(conn: sqlite3.Connection,
                          account_id: int) -> float | None:
    """Keep the payout target level with what the lineage now costs.

    **EVERYTHING IT IS DERIVED FROM KEEPS MOVING.** The sunk cost grows every
    time the hedge bleeds on the way up, friction is re-measured on every
    settled stage, and K is re-frozen with it -- so a target computed once is
    answering an old question. It tracks.

    Only while `payout_target_auto` is set. An operator who typed a number
    meant that number, and a background job quietly overwriting it would be
    the worst kind of surprise. `control.account_payout_target` clears the
    flag when a figure is given and restores it when the figure is cleared.

    Written only when it actually moves, because this runs on the five-second
    snapshot path and an UPDATE per tick is churn nobody asked for. Returns
    the target in force, or None when there is nothing to track.
    """
    row = conn.execute(
        "SELECT payout_target_pct, payout_target_auto FROM prop_account "
        " WHERE account_id=? AND closed_at IS NULL", (account_id,)).fetchone()
    if row is None:
        return None
    auto = row["payout_target_auto"] if "payout_target_auto" in row.keys() else 1
    if not (auto is None or int(auto)):
        return row["payout_target_pct"]          # fixed by hand; leave it
    plan = hedger.payout_plan(conn, account_id)
    if not plan or not plan.get("suggested"):
        return row["payout_target_pct"]
    want = float(plan["suggested"]["pct"])
    have = row["payout_target_pct"]
    if have is None or abs(float(have) - want) >= 0.0005:
        conn.execute("UPDATE prop_account SET payout_target_pct=? "
                     " WHERE account_id=?", (want, account_id))
    return want


def graduate(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Take the first payout. The account leaves the factory for the ladder.

    It has paid for itself, so hedging it is over: the ledger is retired, K goes
    to 0 and the mandate is revoked. The account row CHANGES HANDS rather than
    being recreated -- `close_reason='paid_out'` is what the ladder picks up.
    Seating is manual.
    """
    account_id, why = _which_lineage(conn, body.get("account_id"))
    if not account_id:
        return _refuse(why)
    account = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
    if account is None:
        return _refuse(f"no such account {account_id}")
    if account["phase"] != "funded":
        return _refuse(f"account {account_id} is at {account['phase']}; only a "
                       f"funded account can take a payout")

    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, "funded")
    start = float(account["starting_balance"] or 0)
    gross = float(body.get("gross") or start * p.target_pct)
    net = float(body.get("net") or gross * p.split_pct)

    booked = control.cash_add(conn, kind="payout", amount=abs(net),
                             account_id=int(account_id),
                             firm_id=account["firm_id"],
                             reference=body.get("reference"),
                             note=f"first payout, gross {gross:.2f}",
                             actor=actor)
    if not booked.get("ok", True):
        return booked

    # Credit at ACCRUAL, netted against the funded stage's own premium in the
    # same step. Booking the premium without the earnings it bought is what made
    # sunk cost, and therefore K, compound 1.3x per lock.
    # **THE PAYOUT REFILLS WHAT THIS LINEAGE DREW FIRST** (contract 4.7). An
    # offer, never a transfer: the money lands at the firm's bank, and moving
    # it to the hedge account is a person's act at two institutions.
    from tradesync.live.hedge import fleetroute
    split = fleetroute.refill(conn, int(account_id), abs(net))
    credited = hedger.credit_payout(conn, int(account_id), abs(net))
    # 'passed' to the LEDGER, because the funded premium books the same way;
    # 'paid_out' to the journey, because nothing follows this stage.
    settled = hedger.close_stage(conn, int(account_id), outcome="passed",
                                 record_as="paid_out")

    # **A PAYOUT THAT HAS NOT WON EVERYTHING BACK DOES NOT GRADUATE** (the
    # operator's rule, 7 Dec 2026). The account graduates once its losses,
    # its fees and the buffer are back; until then it stays a lineage, the
    # hedge stays on, and the next funded cycle is struck on what is still
    # owed. The payout target already aims `payout_buffer_pct` above break-
    # even, so on most products the first payout clears it and this branch
    # never runs; it is the product whose payout cap or consistency rule
    # stops one payout clearing the stake that needs it.
    #
    # A cycle boundary, so re-striking K here is allowed (I5): the ledger's
    # stage accumulators restart, the stage row the payout closed stays
    # closed, and a fresh funded stage opens on the remaining sunk cost.
    owed_left = float(settled.get("sunk_cost") or 0.0)
    so_far = _lineage_net(conn, int(account_id))
    if so_far < -0.005 and owed_left > 0.005:
        conn.execute(
            "UPDATE hedge_ledger SET stage_hedge_pnl=0, friction_accrued=0, "
            "       stage_trades=0, "
            "       payouts_taken=COALESCE(payouts_taken,0)+1, updated_at=? "
            " WHERE account_id=?", (now(), account_id))
        cycle = hedger.start_stage(conn, int(account_id), "funded",
                                   actor=actor, fresh=True)
        refresh_payout_target(conn, int(account_id))
        taken = int(conn.execute(
            "SELECT payouts_taken FROM hedge_ledger WHERE account_id=?",
            (account_id,)).fetchone()[0] or 0)
        safety.raise_alert(
            conn, "payout_not_graduated", "info",
            f"account {account_id} took payout {taken} ({abs(net):,.2f} net) "
            f"and still owes {-so_far:,.2f}: it keeps its hedge and climbs "
            f"to the next payout at K {cycle['k_per_percent']:,.2f}",
            dedupe_key=f"payout_not_graduated:{account_id}:{taken}",
            account_id=int(account_id))
        safety.audit(conn, actor, "factory.payout_cycle", "prop_account",
                     account_id, after={"gross": gross, "net": net,
                                        "net_result": so_far,
                                        "owed": owed_left, "payout": taken,
                                        "k": cycle["k_per_percent"]})
        return {"ok": True, "account_id": account_id, "gross": gross,
                "net": net, "graduated": False, "net_result": so_far,
                "refill": split,
                "still_owed": round(-so_far, 2), "payouts_taken": taken,
                "k_per_percent": cycle["k_per_percent"],
                **credited, **settled}

    hedger.revoke(conn, int(account_id), "graduated: first payout taken")
    # **GRADUATING RETIRES THE COVER TOO.** Same rule as a blow-up and
    # for a stronger reason: hedging is over by this function's own
    # docstring -- "it has paid for itself" -- so a mirror still in the
    # market is cover for an account the factory no longer hedges. It is
    # a naked position holding the allocator's reservation against the
    # float, keeping the next attempt out.
    graduated_cover = settle_open_mirrors(
        conn, int(account_id),
        reason="the lineage graduated - hedging is over, closing the cover",
        actor=actor)
    if graduated_cover:
        safety.raise_alert(
            conn, "lineage_cover_settling", "warn",
            f"account {account_id} graduated with {len(graduated_cover)} "
            f"mirror(s) still live; a close was requested for each.",
            f"lineage_cover_settling:{account_id}",
            account_id=int(account_id))

    # **HANDED OVER, NOT CLOSED.** This used to call `account_close`, which
    # sets `closed_at` -- and `router.evaluate` drops anything with a
    # `closed_at`, while `UNIQUE (firm_id, broker_login, broker_server)`
    # forbids a replacement row even after the account is shut. So
    # `awaiting_seating: True`, two lines below, named a state nothing could
    # reach: the account was retired from the factory and could not be
    # picked up by anything else.
    #
    # The row stays OPEN, at `funded`, with no seat. `close_reason` is still
    # stamped because that is what `effectiveness` and the float's own
    # next-step read to tell a payout from a blow-up, and it means "how its
    # factory life ended" rather than "this account is over".
    #
    # A BLOWN lineage still closes, in `advance`, and must: it is finished in
    # both senses.
    stamp = now()
    conn.execute("UPDATE prop_account SET close_reason='paid_out', "
                 "       updated_at=? WHERE account_id=?",
                 (stamp, account_id))
    conn.execute("UPDATE hedge_ledger SET retired_at=?, updated_at=? "
                 "WHERE account_id=? AND retired_at IS NULL",
                 (stamp, stamp, account_id))
    _clear_ended_account_alerts(conn, int(account_id))

    net_result = _lineage_net(conn, int(account_id))

    # **I11, AS A WARNING AND NEVER AS A REFUSAL.** `graduate` retires the
    # hedge at the FIRST payout on the reasoning that the lineage has paid
    # for itself -- and 69.1% of them have not: the measured sample owes a
    # mean 475 and a p90 1,163 at that moment, because K is frozen per
    # stage and a challenge that climbed before it passed bled the hedge on
    # the way up.
    #
    # It does not block. A payout is sometimes taken for reasons that have
    # nothing to do with this ledger -- an operational need for the cash,
    # a firm's own deadline -- and a system that refuses there is a system
    # worked around. What it must not do is take the payout SILENTLY: the
    # figure is named in the dialog before the press, in the result after
    # it, and in a standing alert that outlives the lineage.
    #
    # The alert is the same kind and the same key shape the blown path
    # raises, because it is the same money and `open_lineage` already
    # clears that key once the successor walks it in. `account_id=None`
    # for the same reason as there: settling a lineage closes every
    # condition filed under it, and this one has to survive precisely
    # that.
    shortfall = round(max(0.0, -float(net_result or 0.0)), 2)
    if shortfall > 0.005:
        safety.raise_alert(
            conn, "lineage_shortfall", "warn",
            f"account {account_id} took its payout still owing "
            f"{shortfall:,.2f} the hedge did not return -- carry it into "
            f"the next lineage",
            dedupe_key=f"lineage_shortfall:{account_id}",
            account_id=None,
            detail={"unrecovered": shortfall, "stage": "funded",
                    "payout_net": net, "net_result": net_result,
                    "note": "the first payout retires the hedge whatever is "
                            "outstanding. Open the next lineage with "
                            f"carried_in = {shortfall:,.2f} -- it is "
                            "offered as the default -- or this is a real "
                            "loss recorded nowhere."},
            once=True)

    safety.audit(conn, actor, "factory.graduate", "prop_account", account_id,
                 after={"gross": gross, "net": net, "net_result": net_result,
                        "unrecovered": shortfall, "awaiting_seating": True})
    return {"ok": True, "account_id": account_id, "gross": gross, "net": net,
            "graduated": True, "refill": split,
            "net_result": net_result, "awaiting_seating": True,
            "unrecovered": shortfall, "carry_into_next": shortfall,
            **credited, **settled}


def confirm(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Release a hedge held for operator confirmation (Phase 1).

    Flips the stored state; the agent picks it up on its next poll and sends. The
    control host never places an order -- it holds no terminal connection.
    """
    ticket = body.get("prop_ticket")
    if not ticket:
        return _refuse("prop_ticket is required")
    # The ticket is what the operator pressed and what the bus is keyed
    # on, so the lineage is resolved before anything is read or written --
    # the key is `(account_id, prop_ticket)` since v47 and `_pair_account`
    # is the one path allowed to turn one into the other.
    account_id = body.get("account_id") or _pair_account(conn, ticket)
    if account_id is None:
        return _refuse(f"no hedge_position for prop ticket {ticket}")
    row = conn.execute("SELECT state FROM hedge_position "
                       " WHERE prop_ticket=? AND account_id IS ?",
                       (ticket, account_id)).fetchone()
    if row is None:
        return _refuse(f"no hedge_position for prop ticket {ticket}")
    if row["state"] not in ("held", "pending", "refused"):
        return _refuse(f"prop ticket {ticket} is {row['state']}, "
                       f"nothing to confirm")
    conn.execute("UPDATE hedge_position SET state='confirmed', note=? "
                 "WHERE prop_ticket=? AND account_id IS ?",
                 (f"released by {actor}", ticket, account_id))

    # The agent learns about this over the SAME bus as everything else. A second
    # polling endpoint would be a second place for "is this pair live?" to be
    # answered, and the two would eventually disagree. `outbound` serves it to
    # the hedge role on its next poll; `key` makes the delivery idempotent.
    conn.execute("""INSERT OR IGNORE INTO factory_event (key, kind, prop_ticket,
                        payload, source_node, at_ts, received_at)
                    VALUES (?,?,?,?,?,?,?)""",
                 (f"HEDGE_CONFIRMED:{account_id}:{ticket}", "HEDGE_CONFIRMED", ticket,
                  json.dumps({"kind": "HEDGE_CONFIRMED",
                              "at": now(), "source_role": "server",
                              "prop_ticket": int(ticket),
                              # `extra`, not `lineage_id`: an agent from before this
                              # drops an instruction for a lineage that ended.
                              "extra": {"account_id": str(account_id)},
                              "reason": f"released by {actor}"}),
                  "server", now(), now()))
    safety.audit(conn, actor, "factory.confirm", "hedge_position", ticket)
    return {"ok": True, "prop_ticket": ticket}


#: The pair states that still have a position in the market to settle.
#: `pending` is a resting mirror -- cancelling it is as much a settlement
#: as closing a filled one, and leaving it armed on a dead lineage is how
#: a hedge fills for an account that no longer exists.
_UNSETTLED = ("pending", "open", "closing", "held")


def _late_cover_landed(conn: sqlite3.Connection, account_id: int,
                       pnl: float, cost: float) -> None:
    """A mirror of a lineage that has already ENDED has just closed.

    `blow` and `graduate` ask for every open mirror to be closed and raise
    `lineage_cover_settling` -- "the result is not final until the agent
    reports them". The money arrives here, after the stage was settled, and
    three things have to follow it or they keep the blow-time figures:

    * the settled stage row's hedge result (`bump_stage` only folds into an
      OPEN stage, so it was skipped and the Journey's stage line stayed low);
    * `lineage_cover_settling`, cleared once nothing of this lineage is still
      in the market -- it was raised and never cleared, an alert outliving
      its condition;
    * `lineage_shortfall`, re-stated (or cleared) from the lineage's net now
      the cover is home. The carry itself is derived live
      (`hedger.outstanding_carry`), so only the alert's words were stale.
    """
    last = conn.execute(
        "SELECT stage_id FROM hedge_stage WHERE account_id=? "
        " ORDER BY seq DESC, stage_id DESC LIMIT 1", (account_id,)).fetchone()
    if last is not None:
        conn.execute("UPDATE hedge_stage SET pairs = pairs + 1, "
                     "       hedge_pnl = hedge_pnl + ?, exec_cost = exec_cost + ? "
                     " WHERE stage_id=?",
                     (float(pnl or 0.0), float(cost or 0.0), last["stage_id"]))
    left = conn.execute(
        f"SELECT COUNT(*) FROM hedge_position WHERE account_id=? AND state IN "
        f"({','.join('?' * len(_UNSETTLED))})",
        (account_id, *_UNSETTLED)).fetchone()[0]
    if not left:
        safety.clear_alert(conn, f"lineage_cover_settling:{account_id}")
    key = f"lineage_shortfall:{account_id}"
    standing = conn.execute("SELECT 1 FROM alert WHERE dedupe_key=? "
                            "   AND cleared_at IS NULL", (key,)).fetchone()
    net = _lineage_net(conn, account_id)
    shortfall = round(max(0.0, -float(net or 0.0)), 2)
    if shortfall <= 0.005:
        safety.clear_alert(conn, key)
    elif standing is not None:
        safety.raise_alert(
            conn, "lineage_shortfall", "warn",
            f"account {account_id} ended owing {shortfall:,.2f} the hedge "
            f"did not return — carry it into the next lineage",
            dedupe_key=key, account_id=None,
            detail={"unrecovered": shortfall, "net_result": net,
                    "note": "re-stated after the lineage's last cover closed"})


def settle_open_mirrors(conn: sqlite3.Connection, account_id: int, *,
                        reason: str, actor: str = "factory") -> list[int]:
    """Close every mirror still live on a lineage that has ended.

    **THE HEDGE IS THE MONEY THAT REPAYS THE SUNK COST, AND IT WAS BEING
    LEFT IN THE MARKET.** `blow` settled the ledger, retired it and
    closed the account, and said nothing to the terminal -- so the
    mirrors stayed open. Measured on the rehearsal fleet: account 2 blew
    at 98,624.40 with its mirror `2922284698` still sitting there, the
    stage booked `hedge_pnl 0.00`, and the journey read the full -600.00
    fee as the result of an attempt whose cover was still floating.

    That is not a reporting gap. An open hedge on a dead lineage is live
    risk with nobody watching it: the prop account it was offsetting is
    gone, so it is no longer a hedge at all, it is a naked position that
    will run until something closes it. It also holds the allocator's
    reservation against the float, starving the next attempt.

    Two things it deliberately is NOT:

    * **it does not wait for the stage boundary to be `passed`.** A pass
      is handled by `graduate`, which retires the cover on its own terms;
      this is the path where the attempt DIED and there is nothing left
      to protect.
    * **it does not touch the prop leg.** The factory cannot close a prop
      position -- that is the compliance boundary and it is structural,
      not a promise.

    Returns the tickets it asked to close. The request is a command to
    the agent, not a result: the control host holds no terminal, so the
    money is settled when the agent reports back, and the pair row keeps
    its state until then.
    """
    rows = conn.execute(
        f"""SELECT prop_ticket, hedge_ticket, state FROM hedge_position
             WHERE account_id = ? AND state IN
                   ({','.join('?' * len(_UNSETTLED))})""",
        (int(account_id), *_UNSETTLED)).fetchall()
    asked: list[int] = []
    for r in rows:
        ticket = int(r["prop_ticket"])
        # **A RECALL MUST BE RE-ISSUABLE.** The key is
        # `HEDGE_CLOSE_REQUESTED:{ticket}`, so `INSERT OR IGNORE` makes
        # the second request a silent no-op -- and the first one can be
        # missed: an agent that is down, or a cursor already past the
        # row, never sees it, and the pair sits open for ever while the
        # record says a close was asked for. Exactly that happened here,
        # because the event was not served to the hedge role at all.
        #
        # So each request is its own event, here and at the agent. The pair's
        # own state is the guard against closing twice: a settled pair is not
        # in `_UNSETTLED` and is never asked again.
        conn.execute(
            """INSERT OR IGNORE INTO factory_event (key, kind, prop_ticket,
                   payload, source_node, at_ts, received_at)
               VALUES (?,?,?,?,?,?,?)""",
            (f"HEDGE_CLOSE_REQUESTED:{account_id}:{ticket}:{now()}",
             "HEDGE_CLOSE_REQUESTED", ticket,
             json.dumps({"kind": "HEDGE_CLOSE_REQUESTED", "at": now(),
                         "source_role": "server", "prop_ticket": ticket,
                         # `extra`, not `lineage_id`: an agent from before this
                              # drops an instruction for a lineage that ended.
                              "extra": {"account_id": str(account_id)},
                         "reason": reason}),
             "server", now(), now()))
        asked.append(ticket)
    if asked:
        safety.audit(conn, actor, "factory.settle_open_mirrors",
                     "prop_account", str(account_id),
                     before={"tickets": asked, "reason": reason})
    return asked


def close_hedge(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Ask the hedge agent to close one mirror now.

    **THE ONE CONTROL THE OPERATOR DID NOT HAVE.** Until now a hedge could be
    closed by its brackets, by the dead man, or by somebody opening a VNC
    session to MT5-2 and clicking on the terminal -- and that last one is the
    procedure this whole control plane exists to replace.

    It became urgent with `hedge_closes_with_prop` off: a mirror now OUTLIVES
    its prop leg by design, so there is routinely a position open that nothing
    on the page could act on.

    THE PROP LEG IS NOT THE SAME QUESTION and has no button here. The prop side
    is read-only -- the factory never sends an order to a prop account, which
    is the compliance argument and is structural rather than a promise. Close
    the trade on the MASTER and the copier closes the prop copy with it.

    Same bus as `confirm`, for the same reason: a second channel would be a
    second place for "is this pair live?" to be answered, and the two would
    eventually disagree.
    """
    ticket = body.get("prop_ticket")
    if not ticket:
        return _refuse("prop_ticket is required")
    account_id = body.get("account_id") or _pair_account(conn, ticket)
    row = None if account_id is None else conn.execute(
        "SELECT state, hedge_ticket, symbol, lots FROM hedge_position "
        " WHERE prop_ticket=? AND account_id IS ?",
        (ticket, account_id)).fetchone()
    if row is None:
        return _refuse(f"no hedge_position for prop ticket {ticket}")
    if row["hedge_ticket"] is None:
        return _refuse(f"prop ticket {ticket} has no hedge leg to close "
                       f"(state {row['state']})")
    if str(row["state"]) in ("closed", "refused", "token"):
        return _refuse(f"prop ticket {ticket} is {row['state']}, "
                       f"there is nothing open to close")

    conn.execute("""INSERT OR IGNORE INTO factory_event (key, kind, prop_ticket,
                        payload, source_node, at_ts, received_at)
                    VALUES (?,?,?,?,?,?,?)""",
                 (f"HEDGE_CLOSE_REQUESTED:{account_id}:{ticket}:{now()}",
                  "HEDGE_CLOSE_REQUESTED", ticket,
                  json.dumps({"kind": "HEDGE_CLOSE_REQUESTED",
                              "at": now(), "source_role": "server",
                              "prop_ticket": int(ticket),
                              # `extra`, not `lineage_id`: an agent from before this
                              # drops an instruction for a lineage that ended.
                              "extra": {"account_id": str(account_id)},
                              "reason": f"closed by {actor}"}),
                  "server", now(), now()))
    safety.audit(conn, actor, "factory.close_hedge", "hedge_position",
                 str(ticket), before={"state": row["state"],
                                      "hedge_ticket": row["hedge_ticket"]})
    # Deliberately not reported as done. The control host holds no terminal:
    # all it can say is that the instruction is on the wire, and the pair's
    # state on the page is what says whether the broker took it.
    return {"ok": True, "prop_ticket": ticket,
            "hedge_ticket": row["hedge_ticket"],
            "note": "asked the hedge agent to close it; the pair's state "
                    "updates when the broker confirms"}


def set_policy(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Append a policy version. Never an in-place update: the superseded row is
    the record of what the fleet was actually running at the time."""
    cur = dict(hedger.policy(conn))
    cur.pop("version", None)
    unknown = [k for k in body
               if k not in hedger.POLICY_DEFAULTS and k != "note"]
    if unknown:
        return _refuse(f"unknown policy keys: {', '.join(sorted(unknown))}")
    cur.update({k: v for k, v in body.items() if k in hedger.POLICY_DEFAULTS})

    if float(cur["max_friction_share"]) > 0.50:
        return _refuse("max_friction_share above 0.50 removes the fence around "
                       "the runaway-K failure mode; K could more than double")
    if float(cur["mandate_ttl_seconds"]) < float(cur["mandate_refresh_seconds"]):
        return _refuse("mandate_ttl_seconds must exceed mandate_refresh_seconds, "
                       "or the mandate expires before it is ever refreshed")
    if float(cur["hedge_ratio"]) < 0:
        return _refuse("hedge_ratio cannot be negative")
    from tradesync.live.hedge import fleetrules
    if str(cur["routing"]) not in fleetrules.ORDERS:
        return _refuse(f"routing must be one of {', '.join(fleetrules.ORDERS)}")
    if str(cur["factory_route_mode"]) not in ("on", "shadow", "off"):
        return _refuse("factory_route_mode is on, shadow or off")
    if str(cur["restrike_mode"]) == "on":
        cur["restrike_mode"] = "auto"
    if str(cur["restrike_mode"]) not in ("auto", "shadow", "off"):
        return _refuse("restrike_mode is auto, shadow or off")
    if float(cur["tight_at"]) < 0 or int(cur["route_fanout"]) < 1:
        return _refuse("tight_at cannot be negative and fanout is at least 1")

    cols = list(hedger.POLICY_DEFAULTS)
    vals = [int(bool(cur[c])) if isinstance(hedger.POLICY_DEFAULTS[c], bool)
            else cur[c] for c in cols]
    conn.execute(
        f"INSERT INTO factory_policy ({','.join(cols)}, note, created_by, "
        f"created_at) VALUES ({','.join('?' * len(cols))},?,?,?)",
        (*vals, body.get("note"), actor, now()))
    version = conn.execute(
        "SELECT MAX(version) v FROM factory_policy").fetchone()["v"]
    safety.audit(conn, actor, "factory.policy", "factory_policy", version,
                 after={k: cur[k] for k in
                        ("hedge_ratio", "execute", "require_confirm")})
    return {"ok": True, "version": version, "policy": cur}


# ---------------------------------------------------------------------------
# Event ingestion
# ---------------------------------------------------------------------------

# How long a delivered snapshot is worth keeping. It exists only so the hedge
# role can collect it on its next poll; an agent that is more than an hour
# behind has bigger problems than a missing ticket list, and the dead-man will
# already have fired.
SNAPSHOT_KEEP_HOURS = 2


def _prune_snapshots(conn: sqlite3.Connection) -> int:
    """Keep the event log from being mostly snapshots.

    A snapshot is STATE, so it cannot dedupe on a ticket the way a transition
    does -- every one is a new row. At four a second that was ~350k rows a day
    in a database the whole fleet reads. The agent now sends one on change plus
    a keepalive, and this bounds what reaches disk regardless of what any future
    agent decides to send.
    """
    return conn.execute(
        "DELETE FROM factory_event WHERE kind='PROP_SNAPSHOT' "
        "AND received_at < datetime('now', ?)",
        (f"-{SNAPSHOT_KEEP_HOURS} hours",)).rowcount


def ingest(conn: sqlite3.Connection, events: list[dict], *,
           node_id: str) -> dict:
    """Record agent events. Idempotent, and the ONLY writer of hedge_position.

    At-least-once delivery is the contract -- agents buffer locally and replay on
    reconnect, so the same fill WILL arrive twice. Deduplication happens here
    rather than being trusted to the network.
    """
    applied = skipped = failed = 0
    _prune_snapshots(conn)
    for raw in events:
        kind = str(raw.get("kind") or "")
        key = str(raw.get("key") or "")
        if not key:
            ticket = raw.get("prop_ticket")
            key = f"{kind}:{ticket}" if ticket is not None else f"{kind}:{now()}"
        # Transitions dedupe; snapshots are STATE and always apply, which is why
        # the agent gives them a unique key rather than a ticket.
        if kind != "PROP_SNAPSHOT":
            key = _event_key(conn, key, raw.get("lineage_id"))
            if conn.execute("SELECT 1 FROM factory_event WHERE key=?",
                            (key,)).fetchone():
                skipped += 1
                continue
        try:
            conn.execute("""INSERT INTO factory_event (key, kind, prop_ticket,
                                payload, source_node, at_ts, received_at)
                            VALUES (?,?,?,?,?,?,?)""",
                         (key, kind, raw.get("prop_ticket"), json.dumps(raw),
                          node_id, raw.get("at") or now(), now()))
        except sqlite3.IntegrityError:
            skipped += 1
            continue
        # ONE BAD EVENT MUST NOT WEDGE THE PIPELINE. This call used to sit
        # outside any handler: anything it raised came out of the POST, the
        # agent's drain retried the same batch for ever, and nothing behind it
        # was ever applied. The ledger would simply stop, with a 500 in a log
        # nobody reads as the only sign.
        #
        # The event row is already committed above, so the payload survives on
        # disk for a replay. Losing one event's EFFECT is recoverable; losing
        # the pipeline is not.
        try:
            _apply_event(conn, raw, node_id=node_id)
            applied += 1
        except Exception as exc:
            failed += 1
            print(f"[factory] event {key} ({kind}) failed to apply: "
                  f"{type(exc).__name__}: {exc}", flush=True)
            try:
                safety.raise_alert(
                    conn, "factory_event_failed", "critical",
                    f"event {key} could not be applied: {type(exc).__name__}",
                    f"factory_event_failed:{key}",
                    detail={"kind": kind, "error": str(exc)[:400],
                            "note": "the payload is in factory_event and can be "
                                    "replayed once the cause is fixed"})
            except Exception:          # an alert must never mask the original
                pass
    return {"ok": True, "applied": applied, "skipped": skipped, "failed": failed}


def _event_key(conn: sqlite3.Connection, key: str, lineage) -> str:
    """The key an event is stored under, when two accounts share a ticket.

    The agent's key is kind and ticket. A second account with the same ticket
    had its fill dropped as a replay -- never recorded, never hedged. Only a
    real clash gets the suffix, so every key already stored still matches its
    own replays.
    """
    lid = str(lineage or "")
    r = conn.execute("SELECT payload FROM factory_event WHERE key=?",
                     (key,)).fetchone() if lid else None
    if r is None:
        return key
    try:
        theirs = str((json.loads(r["payload"]) or {}).get("lineage_id") or "")
    except (ValueError, TypeError, AttributeError):
        theirs = ""
    return key if theirs in ("", lid) else f"{key}@{lid}"


def _akey(conn: sqlite3.Connection, base: str, account_id) -> str:
    """An alert key for one account's ticket.

    Two accounts can share a ticket, and then one alert hid the other and
    clearing either cleared both. The suffix is used only while the plain key
    is another account's, so every alert that exists keeps its name.
    """
    if account_id is None:
        return base
    mine = f"{base}@{account_id}"
    live = {r["dedupe_key"]: r["account_id"] for r in conn.execute(
        "SELECT dedupe_key, account_id FROM alert WHERE cleared_at IS NULL "
        "   AND dedupe_key IN (?,?)", (base, mine))}
    if mine in live:
        return mine
    return mine if live.get(base) not in (None, account_id) else base


# What a prop account's alerts say about its LIVE state -- a day lost, the
# fail line crossed, a refused or run-on hedge. All of it ends with the
# account. Deliberately not here: anything about mirrors still open after it
# ended (`lineage_cover_settling`, `hedge_naked`), which outlives it.
ENDED_ACCOUNT_ALERTS = ("hedge_daily_breach", "factory_breach",
                        "hedge_refused", "hedge_ran_on")


def _clear_ended_account_alerts(conn: sqlite3.Connection,
                                account_id: int) -> int:
    """**AN ALERT DOES NOT OUTLIVE ITS CONDITION.** Account 5 was settled on
    9 Dec and its daily-breach alert stayed open, critical, about a day on an
    account that no longer trades."""
    q = ",".join("?" * len(ENDED_ACCOUNT_ALERTS))
    return conn.execute(
        f"UPDATE alert SET cleared_at=? WHERE account_id=? "
        f"AND cleared_at IS NULL AND kind IN ({q})",
        (now(), account_id, *ENDED_ACCOUNT_ALERTS)).rowcount


def _split_runon(row, pnl: float, ev: dict) -> tuple[float, float]:
    """`(mirror_pnl, runon_pnl)` for a closing hedge.

    **MONEY COMES FROM THE BROKER, NEVER FROM A CONTRACT SIZE WE GUESSED.**
    This used to be `(mirror_exit - entry) x lots x 100` -- gold's contract
    size, in the quote currency. On GBPJPY that booked a 736 USD mirror as
    119.04 and the other 617 as "run-on", which fed K's arithmetic a hedge
    that had barely paid. In order of preference:

    1. `mirror_pnl`, the open position's own profit when the prop leg
       closed, reported by the agent -- any symbol, any currency.
    2. The realised result scaled by price: the broker's own money per unit
       of price on THIS position, from its close price. Needs the close.
    3. Neither: the whole result is the mirror (runon 0), which is the
       accounting from before run-on existed and is never off by a currency.
    """
    if row is None or row["mirror_exit"] is None:
        return pnl, 0.0
    if row["mirror_pnl"] is not None:
        mirror = float(row["mirror_pnl"])
        return mirror, pnl - mirror
    entry, close = row["hedge_entry"], ev.get("close_price")
    if entry and close:
        moved = float(close) - float(entry)
        if abs(moved) > 1e-9:
            mirror = pnl * (float(row["mirror_exit"]) - float(entry)) / moved
            return mirror, pnl - mirror
    return pnl, 0.0


def _pair_account(conn: sqlite3.Connection, ticket) -> int | None:
    """Which lineage a prop ticket belongs to. **The only path allowed to
    look a pair up by ticket alone** (multi-hedge Phase 0, plan 3.1).

    `hedge_position` is keyed `(account_id, prop_ticket)` since v47, because
    two firms' brokers number their tickets from their own counters and the
    day a second lineage is hedged the two can meet. Every other query in
    this module therefore carries `AND account_id=?`, and the check suite
    greps for one that does not.

    Some paths genuinely have only a ticket -- the agent's bus is keyed on
    it, and a heartbeat listing open prop tickets knows nothing about
    lineages. Those come here, and the answer is a lookup rather than an
    assumption. **Ambiguity is a fault, not a tie to be broken**: if two
    accounts hold the same ticket there is no honest answer, so it raises
    and returns None, which every caller already treats as "no such pair".
    Picking the newest would be the silent overwrite this key exists to
    prevent, moved one layer up.
    """
    if ticket in (None, ""):
        return None
    rows = conn.execute(
        "SELECT account_id FROM hedge_position WHERE prop_ticket=?",
        (int(ticket),)).fetchall()
    if not rows:
        return None
    owners = [r["account_id"] for r in rows if r["account_id"] is not None]
    if not owners:
        # A DETACHED pair: real, counted in the float, owned by nothing.
        # `delete_lineage` put it in that state deliberately.
        return None
    rows = [{"account_id": o} for o in owners]
    if len(rows) > 1:
        safety.raise_alert(
            conn, "pair_ticket_collision", "critical",
            f"prop ticket {ticket} is held by "
            f"{len(owners)} lineages ({', '.join(str(o) for o in owners)})"
            f" -- a pair cannot be resolved from the ticket alone and this "
            f"host has refused to guess. One of these hedges is not being "
            f"tracked against the position it covers.",
            dedupe_key=f"pair_ticket_collision:{ticket}",
            account_id=None,
            detail={"prop_ticket": int(ticket),
                    "accounts": [int(o) for o in owners]})
        return None
    return int(owners[0])


def _resolve_lineage(conn: sqlite3.Connection, claimed) -> int | None:
    """Which attempt this event belongs to.

    It used to be `_active_id(conn)` alone -- whatever lineage is open AT INGEST
    -- while every event already carries the `lineage_id` the agent believed it
    was trading. Delivery is at-least-once and replayed from the agent's outbox,
    so an event that lands after an advance, or after the next attempt is
    opened, was filed under the wrong one. Both shapes are on the live box: a
    refusal row with a NULL account, and twenty refusals stamped on attempt 12
    nine minutes after attempt 11 was deleted.

    The claim is UNTRUSTED -- it comes off the wire. It is honoured only if it
    names a lineage that is genuinely open; otherwise the active one is used and
    the substitution is recorded, because silently refiling history is worse
    than losing the distinction.
    """
    active = _active_id(conn)
    want = str(claimed or "").strip()
    if not want or not want.isdigit():
        # Nothing named. One open is an answer; two is a guess, and a refusal
        # filed on the wrong one locks an account that did nothing.
        return active if len(hedger.open_lineages(conn)) < 2 else None
    wanted = int(want)
    if wanted == active:
        return active
    # **A CLAIM THAT NAMES A REAL ACCOUNT IS FILED UNDER THAT ACCOUNT,
    # OPEN OR CLOSED**, and requiring `closed_at IS NULL` here was a
    # money bug rather than a tidiness one.
    #
    # The agent for a blown lineage keeps running -- the terminal is
    # still logged in and still reporting every few seconds. Its
    # snapshots claim their own lineage, that lineage is closed, the
    # lookup missed, and every one of them was refiled onto whichever
    # lineage happened to be ACTIVE. Measured on the rehearsal fleet:
    # account 2 blew at 98,624.40 and its agent went on reporting, so
    # `prop_account.balance` for account 1 -- a live, untouched
    # evaluation sitting at 99,001.00 -- was overwritten with 98,624.40
    # every five seconds. The card read ACCOUNT #1 above account 2's
    # equity, and `peak_balance` and `max_drawdown_pct` are MAX
    # accumulators, so the damage does not wash out on the next tick.
    #
    # "Closed" means the evaluation ended, not that the row is gone. The
    # events still belong to it; nothing downstream is harmed by a dead
    # account's own balance being correct, and everything is harmed by a
    # live one's being wrong. The fallback below is for a claim that
    # names NOTHING, which is the only case where there is nothing
    # better to do.
    row = conn.execute("SELECT account_id FROM prop_account WHERE account_id=?",
                       (wanted,)).fetchone()
    if row is not None:
        return int(row["account_id"])

    # **WITH MORE THAN ONE LINEAGE OPEN, FALLING BACK IS F3.** Plan 3.2 is
    # explicit: "the hedge role must be able to say which lineage a fill
    # belongs to before it sizes anything... a fill that cannot be
    # attributed is refused and alerted, never guessed. Guessing is how F3
    # produces a plausible, wrong K."
    #
    # With ONE lineage open the fallback is not a guess -- there is only
    # one answer and the substitution is recorded, which is the behaviour
    # every event on this box has been filed under. So the rule turns on
    # at exactly the moment it starts to matter, rather than changing how
    # a single-lineage system has always behaved.
    if len(hedger.open_lineages(conn)) > 1:
        safety.raise_alert(
            conn, "event_unattributable", "critical",
            f"an event claims lineage {wanted}, which is not open, and "
            f"{len(hedger.open_lineages(conn))} lineages are. It has NOT been "
            f"filed under another one: a fill attributed to the wrong lineage "
            f"is sized against the wrong sunk, which is a plausible and wrong "
            f"K for as long as nobody notices.",
            dedupe_key=f"event_unattributable:{wanted}", account_id=None,
            detail={"claimed": wanted, "open": hedger.open_lineages(conn)})
        return None

    print(f"[factory] event claims lineage {wanted}, which is not open; "
          f"filing it under {active}", flush=True)
    return active


def _account_for_node(conn: sqlite3.Connection, node_id) -> int | None:
    """Which prop account a reporting node is actually logged into.

    **A LOGIN IS IDENTITY; A LINEAGE CLAIM IS A GUESS**, and the guess
    overwrote a live account's books.

    A prop agent stamps its events with the lineage its mandate names.
    When its own lineage ends, `lineage_id: auto` means "follow whatever
    is open" -- which is one answer for one challenge and, for an agent
    sitting on a DIFFERENT broker account, a claim on somebody else's
    ledger. Measured on the rehearsal fleet: account 2 blew, its terminal
    kept reporting, `auto` resolved to the only lineage still open, and
    account 1 -- untouched, live, sitting at 99,001.00 -- had its balance
    and equity overwritten with 98,624.40 every five seconds. The card
    read ACCOUNT #1 above account 2's numbers, and `peak_balance` and
    `max_drawdown_pct` are MAX accumulators, so it does not wash out.

    The node's heartbeat carries the broker login the terminal is really
    on, and `prop_account.broker_login` says whose that is. That pairing
    cannot be guessed wrong: it is two facts, not an inference. When
    either is missing there is nothing to check and the caller falls back
    to the claim, which is the behaviour every single-agent box has had.
    """
    if not node_id:
        return None
    row = conn.execute(
        "SELECT role, facts FROM factory_heartbeat WHERE node_id=?",
        (str(node_id),)).fetchone()
    # The hedge terminal is on the personal account, so its login never
    # matches a prop account: its events are filed by lineage.
    if row is None or row["role"] != "prop":
        return None
    try:
        login = json.loads(row["facts"] or "{}").get("broker_login")
    except (ValueError, TypeError):
        return None
    if not login:
        return None
    hit = conn.execute(
        # The live one: a reused demo login is also on a finished account's row.
        "SELECT account_id FROM prop_account WHERE broker_login=? "
        " ORDER BY closed_at IS NOT NULL, account_id DESC",
        (str(login),)).fetchone()
    if hit is not None:
        return int(hit["account_id"])

    # **A NODE REPORTING A LOGIN NO ACCOUNT CLAIMS IS THE WHOLE FAULT,
    # ONE STEP EARLIER.** The accounts were added with placeholder
    # logins -- `pending-1`, `pending-2` -- so nothing tied a terminal to
    # an account, the resolver fell through to the lineage the agent
    # claimed, and a blown account's `auto` mandate pointed at the only
    # lineage still open. One account's balance then landed on another's
    # row every five seconds.
    #
    # The placeholder looked cosmetic on the fleet table. It was the
    # missing link that made the corruption possible, so it is said out
    # loud rather than left to be noticed.
    safety.raise_alert(
        conn, "node_login_unknown", "warn",
        f"{node_id} is reporting broker login {login}, which no prop "
        f"account claims. Until an account records it, this node's "
        f"events are filed by the lineage it claims rather than by who "
        f"it is -- and an agent whose own lineage has ended will claim "
        f"somebody else's. Set it with the pencil on the fleet row.",
        f"node_login_unknown:{node_id}")
    return None


def _apply_event(conn: sqlite3.Connection, ev: dict,
                 node_id: str | None = None) -> None:
    kind = ev.get("kind")
    ticket = ev.get("prop_ticket")
    # The login the node is on beats the lineage it believes it is
    # trading. See `_account_for_node`.
    account_id = (_account_for_node(conn, node_id)
                  or _resolve_lineage(conn, ev.get("lineage_id")))
    # **AND IF NO LINEAGE IS OPEN, THE PAIR'S OWN ROW STILL KNOWS.** Every
    # statement below is scoped by `account_id` since the key became
    # composite, so leaving it None would make a late event about a closed
    # lineage match no row at all -- silently, which is how the ledger and
    # the broker drift apart. `_resolve_lineage` answers "which attempt is
    # this event FOR"; this answers "whose pair is this", and for an event
    # arriving after an advance the second question is the one with an
    # answer.
    if account_id is None and ticket:
        account_id = _pair_account(conn, ticket)
    # The stage the pair is taken IN. A pair could always be traced to its
    # account and never to its stage, so after an advance every new pair joined
    # the previous stage's bucket and "the hedge result for eval1" was a guess.
    stage_row = hedger.open_stage(conn, account_id) if account_id else None
    stage = stage_row["stage"] if stage_row else None
    stage_id = stage_row["stage_id"] if stage_row else None

    if kind in ("PROP_ORDER_PLACED", "PROP_ORDER_FILLED") and ticket:
        conn.execute("""
            INSERT INTO hedge_position (prop_ticket, account_id, symbol,
                prop_side, order_type, entry_mode, prop_entry, prop_sl, prop_tp,
                state, opened_at)
            VALUES (?,?,?,?,?,?,?,?,?,'pending',?)
            -- The conflict target has to BE the uniqueness constraint, and
            -- since v47 that is the pair of columns, not the ticket.
            ON CONFLICT(account_id, prop_ticket) DO UPDATE SET
                prop_entry=COALESCE(excluded.prop_entry,
                                    hedge_position.prop_entry),
                prop_sl=excluded.prop_sl, prop_tp=excluded.prop_tp,
                prop_side=excluded.prop_side,
                -- **AND WHAT KIND OF ENTRY IT WAS.** The hedge agent is
                -- faster than the prop agent's next poll, so HEDGE_PLACED
                -- usually creates the row and this is the UPDATE arm -- which
                -- dropped `order_type` on the floor. Every pair on the board
                -- therefore had an empty entry mode, including the pending
                -- ones, and the one column that says "this pair is two
                -- resting orders, not two positions" was never written.
                -- NULLIF because a replayed event with nothing in it must not
                -- blank what the first copy established.
                order_type=COALESCE(NULLIF(excluded.order_type,''),
                                    hedge_position.order_type),
                entry_mode=COALESCE(NULLIF(excluded.entry_mode,''),
                                    hedge_position.entry_mode)
        """, (ticket, account_id, ev.get("symbol"), ev.get("side"),
              ev.get("order_type"), ev.get("order_type"), ev.get("price"),
              ev.get("sl"), ev.get("tp"), now()))
        if kind == "PROP_ORDER_FILLED":
            # THE RESTING PAIR BECAME A LIVE ONE. A pair opened from a pending
            # order sits in `pending` until something says the order was
            # reached, and nothing on this side ever did -- so a pair that had
            # been a real position for hours still read as an order waiting to
            # trigger. Only upwards: `closed` and `refused` are decisions, not
            # stages, and a replayed fill must not undo either.
            #
            # **AND ONLY IF THERE IS A MIRROR.** A fill also opens the row in
            # `pending` when no hedge exists yet, and promoting THAT would hand
            # `_check_naked` the one reading it must never trust -- a prop
            # position with no hedge ticket, sitting in a live state, looking
            # exactly like a covered one. The hedge ticket is the only column
            # that knows whether a position exists at the broker.
            conn.execute("UPDATE hedge_position SET state='open' "
                         " WHERE prop_ticket=? AND account_id IS ?"
                         "   AND state='pending'"
                         "   AND hedge_ticket IS NOT NULL",
                         (ticket, account_id))
        _recompute_basis(conn, int(ticket), reported=ev.get("basis_points"),
                         account_id=account_id)

    elif kind == "PROP_MODIFIED" and ticket:
        # **AND THE ENTRY, WHEN IT IS AN ORDER THAT MOVED.** A resting prop
        # order can be dragged to a new price, and the agent now reports that
        # -- it has to, because the mirror rests at the prop order's own price
        # and the two legs must stay reachable by the same move. Keeping only
        # the brackets here left `prop_entry` at the price the order was first
        # seen at, which is the number `_recompute_basis` measures against: a
        # pair that re-paired perfectly at the new price read as tens of points
        # of basis, and a real divergence would have been indistinguishable
        # from it. COALESCE because a position's modification carries no price.
        #
        # **AND THE MIRROR'S OWN BRACKETS, WHICH WERE NULL ON EVERY PAIR EVER
        # RECORDED.**
        #
        #     SELECT COUNT(*), SUM(hedge_sl IS NOT NULL),
        #            SUM(prop_sl IS NOT NULL) FROM hedge_position;
        #     -> 57 | 0 | 54
        #
        # `HEDGE_PLACED` writes only what the event carried, and on this
        # account that is nothing: the prop trade is opened at market with no
        # stop, so `mirrored_brackets(None, None)` is `(None, None)` and the
        # mirror goes on unbracketed. The stop appears on the prop leg ten
        # seconds later and the agent mirrors it -- but the branch that
        # recorded that modification wrote `prop_sl`/`prop_tp` and never the
        # mirrored pair. So the control host could not answer "is this hedge
        # bracketed?" for ANY pair, ever.
        #
        # That is the single question that decides whether the hedge survives
        # the agent dying. It also decides whether `PairGuard` branch 4 is
        # justified: it closes a hedge when the prop side stops reporting,
        # and reasons that "mirrored brackets mean the hedge will still exit
        # where the prop trade would have". With the brackets absent that
        # sentence is false and the branch is taking a real, irreversible
        # action on a premise that does not hold.
        #
        # The mirror is the prop trade's brackets SWAPPED -- hedge_sl =
        # prop_tp, hedge_tp = prop_sl, which is `sizing.mirrored_brackets` --
        # and it is what the agent has just sent to the broker. Recorded here
        # so the state is visible without waiting for the next HEDGE_PLACED,
        # and only for a pair that HAS a mirror: writing brackets against a
        # hedge that does not exist would be inventing cover.
        conn.execute("UPDATE hedge_position SET prop_sl=?, prop_tp=?, "
                     "       prop_entry=COALESCE(?, prop_entry), "
                     "       hedge_sl=CASE WHEN hedge_ticket IS NOT NULL "
                     "                     THEN ? ELSE hedge_sl END, "
                     "       hedge_tp=CASE WHEN hedge_ticket IS NOT NULL "
                     "                     THEN ? ELSE hedge_tp END "
                     "WHERE prop_ticket=? AND account_id IS ?",
                     (ev.get("sl"), ev.get("tp"), ev.get("price"),
                      ev.get("tp"), ev.get("sl"), ticket, account_id))
        _recompute_basis(conn, int(ticket), account_id=account_id)

    elif kind == "PROP_ORDER_CANCELLED" and ticket:
        # **A CANCELLED ORDER IS NOT A LIVE PAIR, AND NOTHING HERE WAS SAYING
        # SO.** `PROP_ORDER_CANCELLED` has been in the accepted-kinds list
        # since the beginning, so every one of them was received, stored and
        # then fell through every branch of this function untouched. The pair
        # row kept `state='open'` and its hedge ticket for ever.
        #
        # 26 October, two of them: prop 2122557999 (placed 14:27:01, cancelled
        # 14:29:21) and prop 2123169745 (placed 15:47:24, cancelled 15:48:35).
        # Both were still drawn in **Live pairs** as open positions a day
        # later, with no hedge entry and no basis, which is what a ghost looks
        # like from the dashboard: a row that can never acquire the numbers
        # that would make it look finished.
        #
        # It is not cosmetic. A row in a live state with a hedge ticket is
        # read as COVERED by `_check_naked`, it is counted against the
        # mandate's `max_lots` capacity, and `/factory/lineage/delete` refuses
        # to erase a lineage while one exists. Two cancelled orders were
        # holding 1.7 lots of the hedge budget against trades that never
        # happened.
        #
        # The prop leg is unambiguously gone -- that is the entire content of
        # this event -- so the pair closes here. If the mirror had already
        # TRIGGERED, the hedge agent closes it as a position and its
        # HEDGE_CLOSED writes the exit and the real P&L over this row
        # afterwards; that branch has no state guard, so arriving second costs
        # nothing. An orphaned mirror is left to `PairGuard`, which reads the
        # hedge terminal itself every sweep and is the only thing in the
        # system with ground truth about it.
        conn.execute(
            """UPDATE hedge_position
                  SET state='closed', closed_at=COALESCE(closed_at,?), note=?
                WHERE prop_ticket=? AND account_id IS ?
                  AND state NOT IN ('closed','refused')""",
            (now(), "the prop order was cancelled before it ever filled",
             ticket, account_id))
        # Both of these describe a prop leg that is now gone, so neither has
        # anything left to warn about. Same lesson as PROP_CLOSED below.
        safety.clear_alert(conn, _akey(conn, f"hedge_refused:{ticket}", account_id))
        safety.clear_alert(conn, _akey(conn, f"hedge_naked:{ticket}", account_id))

    elif kind == "HEDGE_RAN_ON" and ticket:
        # **WHERE THE MIRROR ENDED.** The prop leg has closed and the hedge was
        # left on its own brackets, so from here on it is a position with
        # nothing to mirror. This price is the dividing line: everything
        # before it is the mirror and belongs to the stage, everything after
        # it is `runon_pnl` and does not. See HEDGE_CLOSED for the split.
        #
        # A missing price leaves `mirror_exit` NULL, and NULL means "the whole
        # result was the mirror" -- the old behaviour, and the right answer
        # whenever nothing ran on. COALESCE so a replay cannot move the line.
        extra = ev.get("extra") or {}
        conn.execute("""UPDATE hedge_position
                           SET mirror_exit=COALESCE(mirror_exit, ?),
                               mirror_pnl=COALESCE(mirror_pnl, ?)
                         WHERE prop_ticket=? AND account_id IS ?""",
                     (extra.get("mirror_price"), extra.get("mirror_pnl"),
                      ticket, account_id))

    elif kind == "PROP_CLOSED" and ticket:
        conn.execute("UPDATE hedge_position "
                     "   SET prop_exit=COALESCE(?, prop_exit) "
                     " WHERE prop_ticket=? AND account_id IS ?",
                     (ev.get("close_price"), ticket, account_id))
        # AND THE REFUSAL IS OVER. `hedge_refused` is critical because a prop
        # trade is running UNHEDGED -- that is the whole exposure it describes,
        # and it ends when the prop trade ends. Nothing cleared it: a refused
        # pair never receives a HEDGE_CLOSED, because there is no hedge to
        # close, so the alert stayed open for ever. 16 Oct 2026: the hedge
        # terminal dropped its IPC link at 12:16, the operator closed the prop
        # position at 12:19, and the critical was still ringing four hours
        # later -- which makes `/health` read `degraded` permanently and gives
        # `notify.enqueue(escalate=True)` something to re-push on a schedule.
        # Same lesson as `_check_daily`, one table over.
        #
        # The pair's STATE is deliberately left at 'refused'. The refusal
        # happened, `hedge_stage.refused` counts these rows, and rewriting the
        # state to make an alarm shut up would destroy the record of why the
        # alarm was right.
        safety.clear_alert(conn, _akey(conn, f"hedge_refused:{ticket}", account_id))

    elif kind == "PROP_SETTLED" and ticket:
        # The closing deal has filed, so this is the trade's real exit. The
        # money is read off the event itself -- see `trades.py`.
        conn.execute("UPDATE hedge_position "
                     "   SET prop_exit=COALESCE(?, prop_exit) "
                     " WHERE prop_ticket=? AND account_id IS ?",
                     (ev.get("close_price"), ticket, account_id))

    elif kind == "PROP_ACCOUNT_DISABLED" and account_id:
        safety.raise_alert(
            conn, "factory_breach", "critical",
            f"prop account {account_id} reports a max-loss breach",
            f"factory_breach:{account_id}", account_id=account_id,
            detail={"reason": ev.get("reason"), "equity": ev.get("equity")})

    elif kind == "HEDGE_PLACED" and ticket:
        conn.execute("""
            INSERT INTO hedge_position (prop_ticket, account_id, hedge_ticket,
                symbol, hedge_side, lots, hedge_entry, hedge_sl, hedge_tp,
                detect_latency_ms, fill_latency_ms,
                state, opened_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id, prop_ticket) DO UPDATE SET
                hedge_ticket=excluded.hedge_ticket,
                hedge_side=excluded.hedge_side, lots=excluded.lots,
                hedge_entry=excluded.hedge_entry, hedge_sl=excluded.hedge_sl,
                hedge_tp=excluded.hedge_tp,
                -- COALESCE, so a retried post cannot blank a measurement that
                -- already arrived: the agent drains its queue and resends,
                -- and the second copy carries the same numbers or nothing.
                detect_latency_ms=COALESCE(excluded.detect_latency_ms,
                                           hedge_position.detect_latency_ms),
                fill_latency_ms=COALESCE(excluded.fill_latency_ms,
                                         hedge_position.fill_latency_ms),
                -- NOT an unconditional 'open'. Delivery is at-least-once and
                -- out of order: a HEDGE_PLACED whose first post failed is
                -- retried by the agent's drain, and one arrived NINE MINUTES
                -- after the HEDGE_CLOSED for the same ticket -- resurrecting a
                -- settled pair, which then showed as live on the dashboard and
                -- would have been swept again by the guard. A pair that has
                -- closed does not reopen.
                --
                -- NOR A DEMOTION. The state only ever moves up: a retried
                -- HEDGE_PLACED for a mirror that was resting when it was sent
                -- must not put an already-filled pair back into `pending`.
                state=CASE WHEN hedge_position.state IN ('closed','open')
                           THEN hedge_position.state ELSE excluded.state END,
                opened_at=COALESCE(hedge_position.opened_at, excluded.opened_at)
        """, (ticket, account_id, ev.get("hedge_ticket"), ev.get("symbol"),
              ev.get("side"), ev.get("volume"), ev.get("price"), ev.get("sl"),
              ev.get("tp"), ev.get("detect_latency_ms"),
              ev.get("fill_latency_ms"), _placed_state(ev), now()))
        if account_id:
            led = hedger.read_ledger(conn, account_id)
            if led:
                conn.execute("UPDATE hedge_position SET k_at_open=? "
                             "WHERE prop_ticket=? AND account_id IS ?",
                             (float(led["k_per_percent"]), ticket,
                              account_id))
        # WHICH PERSONAL ACCOUNT CARRIED THIS. The pair knows its prop lineage
        # and never knew the account the money was actually at, so working out
        # that the +244.20 of 14 Oct belonged to an account attempt 14 had
        # never traded took a comparison of timestamps by hand. COALESCE: a
        # pair keeps the account it was opened on even if the agent relogs.
        home = active_hedge_account(conn)
        if home is not None:
            conn.execute("UPDATE hedge_position "
                         "SET hedge_account_id=COALESCE(hedge_account_id, ?) "
                         "WHERE prop_ticket=? AND account_id IS ?",
                         (int(home["hedge_account_id"]), ticket, account_id))
        # **`reported`, WHICH THIS CALL WAS THE ONLY ONE THAT COULD USE AND
        # THE ONLY ONE THAT DID NOT PASS.**
        #
        # `_recompute_basis` prefers the agent's own figure, measured in the
        # hedge broker's published points, and its docstring is emphatic
        # about why: the first live fill was 316 points to the agent and 31.6
        # here. Three calls reach it. The PROP_ORDER_FILLED one passes
        # `reported` and returns immediately, because on a market entry the
        # prop fill arrives FIRST and `hedge_entry` is still NULL. This one
        # -- the only call that ever has both prices -- did not pass it, and
        # fell through to the hardcoded x100 guess the docstring calls wrong.
        #
        # Measured on the live box, prop ticket 2129870098:
        #
        #     agent's HEDGE_PLACED payload : basis_points = 159.99999999985
        #     hedge_position row           : basis_points =  15.99999999998
        #
        # Exactly 10x. **AND THE BLAST RADIUS IS NARROWER THAN THE AUDIT
        # SAID, WHICH IS WORTH STATING BECAUSE THE WRONG VERSION IS SCARIER
        # AND WAS REPEATED THREE TIMES IN THIS FILE.**
        #
        # The audit said this column feeds `lambda_basis`, the friction
        # estimate, the cost-aware denominator that sizes K, and the Phase 0
        # gate -- "all four running on a number an order of magnitude wrong".
        # Three of those four are untrue. `lambda_basis` is a RATIO and
        # `observe_trade` is handed PRICE UNITS on both sides, derived from
        # `prop_entry`/`hedge_entry`/`prop_sl` at the HEDGE_CLOSED call site
        # below -- it never reads `basis_points` at all, precisely so the two
        # halves cannot drift apart. So K, the friction allowance and the
        # cost-aware denominator were never touched by this.
        #
        # What WAS wrong: this column, every threshold compared against it,
        # and the Phase 0 exit gate -- which would have been passed on
        # evidence that did not mean what it said. That is quite bad enough.
        _recompute_basis(conn, int(ticket),
                         reported=ev.get("basis_points"),
                         account_id=account_id)
        # A hedge that arrived late is a refusal that is over. The agent drains
        # its queue and retries, so a `send failed` followed by a successful
        # HEDGE_PLACED on the same ticket is an ordinary sequence -- and the
        # pair is hedged now, whatever it was three seconds ago.
        safety.clear_alert(conn, _akey(conn, f"hedge_refused:{ticket}", account_id))

    elif kind == "HEDGE_CLOSED" and ticket:
        pnl = float(ev.get("profit") or 0.0)
        cost = float(ev.get("exec_cost") or 0.0)
        # A HEDGE THAT NOBODY MANAGED TO MEASURE IS NOT A HEDGE THAT MADE ZERO,
        # and this line used to turn the first into the second: `or 0.0` reads
        # None and 0.0 identically. On lineage 13 a pair the broker credited
        # 378.14 was booked as 0.00, the ledger came out 390 short, and the
        # lineage would have settled at -362 instead of +28 -- permanently,
        # because a settled lineage is what the pass rate is measured on.
        #
        # `pnl_source` is the agent saying where its figure came from: 'deal'
        # (the settled deal, authoritative), 'position' (read before the close,
        # so stale by whatever the market did since) or 'none' (the read found
        # nothing). Older agents send none of this, so an absent source is not
        # treated as a failure -- an absent PROFIT is.
        source = str((ev.get("extra") or {}).get("pnl_source") or "")
        # **ANYTHING THAT IS NOT THE SETTLED DEAL IS A GUESS, AND GUESSES ADD
        # UP.** This accepted three answers silently and only questioned one of
        # them. `deal` is the broker's own figure for the round turn and is the
        # only one worth booking without comment. `position` was read off
        # `positions()` in the moments BEFORE the close, so it is stale by
        # whatever the market did in between -- small, signed, and accumulating
        # in one direction as often as not. An EMPTY source is an agent old
        # enough to predate the field, which means the same thing with less
        # information.
        #
        # 27 Oct 2026: the float's books stood 7.00 above the broker, and 28 of
        # 82 closes on it carried no source at all. Seven dollars is nothing;
        # seven dollars that nobody can attribute is a measurement system that
        # cannot be trusted at the scale where it matters, and the whole model
        # is calibrated on numbers this ledger produces. A residue that is
        # merely small gets written off each time it is noticed, and written
        # off is how it never gets fixed.
        unmeasured = ev.get("profit") is None or source in ("none", "")
        guessed = source == "position"
        note = ev.get("reason")
        if unmeasured:
            note = f"{note or 'closed'} - P&L NOT MEASURED"
        elif guessed:
            note = f"{note or 'closed'} - P&L read before the close, not from "\
                   f"the deal"

        # WHOSE MONEY IS THIS? Read the owner BEFORE the update, because the
        # answer decides whether anything may be accrued.
        #
        # A close only moves a lineage's books if the pair belongs to that
        # lineage. The ledger used to accrue to whatever was open at ingest: on
        # 14 Oct a hedge abandoned since 9 Oct on attempt 11 -- deleted long
        # since -- was closed by the dead-man for +244.20 on the OLD personal
        # account, and the server booked it to attempt 14, which was running on
        # a different account entirely. Attempt 14 then read +827.70 against a
        # true +583.50, and would have settled at +227.70 instead of -26.02.
        #
        # `owner is None` is the one case where accruing is still right: a
        # HEDGE_CLOSED can legitimately arrive before the HEDGE_PLACED that
        # created the pair (one arrived nine minutes early). That is only safe
        # when the agent's own lineage claim agreed with the lineage we
        # resolved -- the event said which attempt it belonged to, and nothing
        # had to be guessed.
        # Through the one resolver, which refuses a ticket two lineages
        # claim rather than picking one -- which is the exact question
        # being asked three lines down.
        owner_id = _pair_account(conn, ticket)
        # **THE ROW BELONGS TO THE PAIR'S LINEAGE, NOT THE EVENT'S.** The two
        # differ on exactly the case this branch exists for: a hedge
        # abandoned on a settled attempt and closed by the dead-man today,
        # where `_resolve_lineage` answers with whatever is open now. Scoping
        # the UPDATE by that would leave the pair sitting `open` for ever --
        # it did, for one commit, after the key became composite. Accruing
        # is still decided by `mine` below; CLOSING is not a question of
        # whose money it is.
        pair_owner = owner_id if owner_id is not None else account_id
        claimed = str(ev.get("lineage_id") or "").strip()
        claim_held = claimed.isdigit() and int(claimed) == account_id
        mine = (owner_id == account_id if owner_id is not None
                else bool(account_id) and claim_held)

        # **WHAT MIRRORED SOMETHING, AND WHAT RAN ON AFTER IT.**
        #
        # With `hedge_closes_with_prop` off the mirror is left on its own
        # brackets when the prop leg closes, so the position can go on winning
        # or losing with nothing to mirror. K's arithmetic describes the mirror
        # ONLY -- `promised = -moved% x K` compares the hedge against the prop
        # account's movement -- so booking the whole result into the stage
        # would feed `Friction.observe_stage_result` a number with no
        # counterpart in its denominator and teach it nonsense.
        #
        # `mirror_exit` is the hedge's price at the moment the prop leg closed,
        # reported by the agent. Everything before it is the mirror and goes to
        # the ledger; everything after it is a position nobody was hedging, and
        # is booked beside it where it can be read on its own.
        mirror_pnl, runon = pnl, 0.0
        split_row = conn.execute(
            "SELECT hedge_entry, mirror_exit, mirror_pnl, lots, hedge_side "
            "  FROM hedge_position WHERE prop_ticket=? AND account_id IS ?",
            (ticket, pair_owner)).fetchone()
        mirror_pnl, runon = _split_runon(split_row, pnl, ev)
        conn.execute("""UPDATE hedge_position SET state='closed', closed_at=?,
                            hedge_exit=?, realised_pnl=?, exec_cost=?, note=?,
                            runon_pnl=?
                        WHERE prop_ticket=? AND account_id IS ?""",
                     (now(), ev.get("close_price"), pnl, cost, note, runon,
                      ticket, pair_owner))
        if guessed and not unmeasured:
            safety.raise_alert(
                conn, "hedge_unmeasured", "warn",
                f"hedge {ev.get('hedge_ticket') or ''} booked {pnl:+,.2f} from "
                f"a reading taken BEFORE the close, not from the settled deal "
                f"(prop {ticket})",
                _akey(conn, f"hedge_unmeasured:{ticket}", account_id), account_id=account_id,
                detail={"pnl_source": source, "booked": pnl,
                        "note": "`_round_turn` waits for the closing deal and "
                                "normally gets it in milliseconds, so this is "
                                "the exception. The figure is stale by whatever "
                                "the market did between the read and the fill - "
                                "compare it with the reconciliation on the "
                                "Journey tab."})
        if unmeasured:
            safety.raise_alert(
                conn, "hedge_unmeasured", "warn",
                f"hedge {ev.get('hedge_ticket') or ''} closed without a P&L "
                f"figure (prop {ticket})",
                _akey(conn, f"hedge_unmeasured:{ticket}", account_id), account_id=account_id,
                detail={"pnl_source": source or "not reported",
                        "booked": pnl,
                        "note": "the ledger has booked 0.00 for this pair. The "
                                "broker's own balance is the truth; compare it "
                                "with the reconciliation on the Journey tab."})
        if account_id and not mine:
            safety.raise_alert(
                conn, "hedge_foreign_close", "warn",
                f"hedge {ev.get('hedge_ticket') or ''} closed for prop "
                f"{ticket}, which lineage {account_id} does not own "
                f"({'owned by ' + str(owner_id) if owner_id else 'no pair on record'}"
                f"; the agent said lineage {claimed or 'nothing'}) - "
                f"{float(ev.get('profit') or 0.0):+,.2f} NOT booked",
                _akey(conn, f"hedge_foreign_close:{ticket}", account_id), account_id=account_id,
                detail={"claimed_lineage": claimed or None, "owner": owner_id,
                        "profit": ev.get("profit"),
                        "exec_cost": ev.get("exec_cost"),
                        "note": "real money moved on the hedge account, but it "
                                "belongs to another attempt, so it is not in "
                                "this one's result. Expect the reconciliation "
                                "to show it as drift."})
        if account_id and mine:
            # Realised P&L into the stage accumulator, the friction RATE into the
            # estimator. Neither touches sunk_cost or K -- that was the -$76,717
            # bug; see hedger.observe_trade.
            row = conn.execute("""SELECT prop_entry, prop_sl, hedge_entry
                                   FROM hedge_position
                                  WHERE prop_ticket=? AND account_id IS ?""",
                               (ticket, account_id)).fetchone()
            # lambda_basis is a RATIO -- basis over stop distance -- so the only
            # thing that matters is that both sides are in the SAME unit. They
            # were not: `basis_points` is the agent's figure in the hedge
            # broker's points (3-decimal gold, x1000) while the stop was being
            # converted at a hardcoded x100, so the ratio came out 10x high and
            # fed an inflated friction allowance straight into K's denominator.
            # Price units need no conversion at all and cannot drift apart.
            basis_price = stop_price = None
            if row and row["prop_entry"]:
                if row["hedge_entry"]:
                    basis_price = abs(row["prop_entry"] - row["hedge_entry"])
                if row["prop_sl"]:
                    stop_price = abs(row["prop_entry"] - row["prop_sl"])
            # The MIRROR's P&L, not the position's. They are the same number
            # unless the pair ran on past the prop leg; see the split above.
            # Whether the stage was still open BEFORE this close is booked:
            # `observe_trade` folds into the open stage and is silent if none.
            ended = hedger.open_stage(conn, account_id) is None
            hedger.observe_trade(
                conn, account_id, hedge_pnl=mirror_pnl, exec_cost=cost,
                basis_points=basis_price, stop_distance_points=stop_price)
            if ended:
                _late_cover_landed(conn, int(account_id), mirror_pnl, cost)
            if abs(runon) > 0.005:
                # Real money, in the float, with no counterpart in the prop
                # account. Said once per pair rather than folded silently into
                # a stage total that is supposed to describe a mirror.
                safety.raise_alert(
                    conn, "hedge_ran_on", "info",
                    f"hedge for prop {ticket} ran on past the prop leg and "
                    f"booked {runon:+,.2f} on its own",
                    _akey(conn, f"hedge_ran_on:{ticket}", account_id), account_id=account_id,
                    detail={"mirror_pnl": round(mirror_pnl, 2),
                            "runon_pnl": round(runon, 2),
                            "total": round(pnl, 2),
                            "note": "hedge_closes_with_prop is off, so the "
                                    "mirror was left on its own brackets. "
                                    "Only the mirror part is in the stage."})
            # The ledger has moved. The BALANCE has not yet -- it arrives on the
            # hedge agent's next heartbeat, seconds behind -- so the comparison
            # is made there instead. Asking here raised a drift of exactly this
            # trade on every trade.

    elif kind == "HEDGE_HELD" and ticket:
        # A hold is a normal Phase 1 state, not a fault. It gets a LIVE state so
        # the dashboard draws it -- the operator cannot release a pair that is
        # not on screen -- and no alert, because a critical for every held trade
        # is how a person learns to ignore criticals.
        conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                            symbol, hedge_side, order_type, lots, hedge_sl,
                            hedge_tp, state, note, opened_at)
                        VALUES (?,?,?,?,?,?,?,?,'held',?,?)
                        ON CONFLICT(account_id, prop_ticket) DO UPDATE SET
                            hedge_side=excluded.hedge_side, lots=excluded.lots,
                            hedge_sl=excluded.hedge_sl, hedge_tp=excluded.hedge_tp,
                            state='held', note=excluded.note""",
                     (ticket, account_id, ev.get("symbol"), ev.get("side"),
                      ev.get("order_type"), ev.get("volume"), ev.get("sl"),
                      ev.get("tp"), ev.get("reason"), now()))

    elif kind == "HEDGE_CONFIRMED" and ticket:
        pass            # the hedge role acts on it; nothing more to record here

    elif kind == "HEDGE_TOKEN" and ticket:
        # **A DAY-COUNT TRADE: RECORDED, TAGGED, NEVER ALERTED.**
        #
        # Firms require a minimum number of trading days, so a stage that has
        # already made its target still has to show up and trade. A 0.01-lot
        # prop trade asks for 0.0006 hedge lots against a 0.01 broker minimum,
        # so nothing can be placed -- and nothing should be: one ounce of gold
        # against a 10% max loss cannot move the drawdown the hedge is sized
        # against.
        #
        # It used to arrive as HEDGE_REFUSED, which is a critical and which
        # makes the whole stage inadmissible as a friction sample. Four
        # trading days would have cost four criticals and the measurement.
        conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                            symbol, prop_side, lots, state, note, opened_at)
                        VALUES (?,?,?,?,?,'token',?,?)
                        ON CONFLICT(account_id, prop_ticket) DO UPDATE SET
                            state='token', note=excluded.note""",
                     (ticket, account_id, ev.get("symbol"), ev.get("side"),
                      ev.get("volume"), ev.get("reason")
                      or "day-count trade, too small to hedge", now()))
        hedger.bump_stage(conn, account_id, token_trades=1)

    elif kind == "HEDGE_REFUSED" and ticket:
        conn.execute("""INSERT INTO hedge_position (prop_ticket, account_id,
                            state, note, opened_at)
                        VALUES (?,?,'refused',?,?)
                        ON CONFLICT(account_id, prop_ticket) DO UPDATE SET
                            state='refused', note=excluded.note""",
                     (ticket, account_id, ev.get("reason"), now()))
        # **AND THE ACCOUNT IS HELD BACK**, which is this system acting on
        # the prop side for the first time. The multi-hedge plan left it
        # open -- "it would make a refusal safe instead of merely loud, but
        # it means this system acting on the prop side, which it has never
        # done. Needs a decision, not a default." The decision is taken.
        #
        # The argument for it: a refusal is not about one trade. Whatever
        # refused the mirror -- margin, the gate, a dead terminal, a basis
        # blowout -- is still true for the next one, so announcing it and
        # doing nothing means the second naked position arrives by the same
        # path as the first, and the third. A critical alert is a sentence
        # written to an empty room if nobody is in front of the screen.
        #
        # **It is an ENTRY gate and never an exit.** The position already
        # open stays open: the factory cannot close a prop position, which
        # is the compliance boundary and is structural rather than a
        # promise. This stops the account being offered anything NEW.
        #
        # `lock_account` returns early on an already-locked account, so a
        # fail-line breach keeps its own reason on the row rather than
        # being relabelled by whatever happened next.
        #
        # Lifting it is deliberate and has three doors already -- the 🔓 on
        # the fleet row, `POST /control/accounts/{id}/unlock`, and
        # `fleetctl unlock`. Nothing lifts it automatically: the condition
        # is "the hedge side is broken", and that is a human's call to say
        # is over, not a timer's.
        if account_id:
            # A refusal outranks a short float: the allocator lifts its own
            # hold, and it must not be able to lift this one.
            conn.execute(
                "UPDATE prop_account SET routing_lock_reason=? "
                " WHERE account_id=? AND routing_lock_reason=?",
                (safety.REFUSAL_LOCK_REASON, int(account_id),
                 safety.FLOAT_SHORT_LOCK_REASON))
            safety.lock_account(conn, int(account_id),
                                safety.REFUSAL_LOCK_REASON, actor="factory")
        safety.raise_alert(
            conn, "hedge_refused", "critical",
            f"hedge refused for prop ticket {ticket} -- account "
            f"{account_id} held back, so nothing new is routed to it until "
            f"you release it. The position already open is unaffected and "
            f"is yours to deal with.",
            _akey(conn, f"hedge_refused:{ticket}", account_id), account_id=account_id,
            detail={"reason": ev.get("reason"),
                    "held_back": bool(account_id),
                    "lock_reason": safety.REFUSAL_LOCK_REASON})

    elif kind == "PROP_SNAPSHOT" and account_id:
        bal, eq = ev.get("balance"), ev.get("equity")
        if bal is not None:
            fleet.touch_account(conn, account_id, float(bal),
                                float(eq if eq is not None else bal), now())
            # The snapshot that rolls the day is also the one that can breach
            # it, so the question gets asked here -- on a write, five seconds
            # apart -- and not in a read path where it would depend on somebody
            # having the page open.
            _check_daily(conn, account_id)
        # ...and the same snapshot carries the prop account's OPEN TICKETS,
        # which is the other half of the pairing invariant. See `_check_naked`.
        _check_naked(conn, account_id, ev.get("open_tickets") or [])
        _check_gate(conn, account_id, ev.get("open_tickets") or [])
        # Asked on the same five-second write, for the same reason: a read
        # path would only answer while somebody had the page open.
        _check_unbracketed(conn, account_id)
        # The target is derived from the ledger, and the ledger moves. Asked
        # on the same five-second write as everything else here, for the same
        # reason: a read path would only answer while somebody had the page
        # open. A no-op unless it has actually drifted.
        refresh_payout_target(conn, account_id)
        _check_float(conn, account_id)
        _check_the_firms_clock(conn)
        # **THE ALLOCATOR, ON THE SAME FIVE-SECOND WRITE.** Rule 2 of
        # plan 3.3: the reservation decays and is recomputed on every
        # heartbeat, never pinned at stage entry -- a lineage 1% from a
        # 3% target needs K x 1, and pinning over-reserves by 3x and
        # starves the queue, which is F7. Asked here rather than in a
        # read path for the reason every other check in this function is:
        # a read path only answers while somebody has the page open.
        _check_alloc(conn)
        # **A TRAILING LINE MOVES ON THE BROKER'S BALANCE** (v54, contract
        # 4.2.1), so this is asked on the snapshot that carries it. Flat is
        # the broker's own answer -- no open ticket and no resting order --
        # plus nothing routed to it that has not reached the terminal yet.
        try:
            from tradesync.live.hedge import fleetroute
            flat = (not (ev.get("open_tickets") or [])
                    and not (ev.get("pending_tickets") or [])
                    and not fleetroute.in_flight(conn, account_id))
            hedger.restrike_check(conn, account_id, flat=flat)
        except Exception as exc:              # noqa: BLE001
            print(f"[factory] restrike check failed for {account_id}: {exc}")

    # Stamp the stage ONCE, here, rather than in each of the four inserts above:
    # COALESCE means a pair keeps the stage it was opened in, so a HEDGE_CLOSED
    # that arrives after an advance cannot drag the pair into the next stage.
    if ticket and stage_id:
        conn.execute("""UPDATE hedge_position
                           SET stage = COALESCE(stage, ?),
                               stage_id = COALESCE(stage_id, ?)
                         WHERE prop_ticket = ? AND account_id IS ?""",
                     (stage, stage_id, ticket, account_id))
        # And the stage inherits the pair's account, so "which personal account
        # earned eval1 of attempt 14" is a column rather than a reconstruction.
        conn.execute("""UPDATE hedge_stage SET hedge_account_id = COALESCE(
                            hedge_account_id,
                            (SELECT hedge_account_id FROM hedge_position
                              WHERE prop_ticket = ? AND account_id IS ?))
                         WHERE stage_id = ?""",
                     (ticket, account_id, stage_id))
    if kind == "HEDGE_REFUSED" and account_id:
        hedger.bump_stage(conn, account_id, refusals=1)


#: How long a flat allocation may go unwritten before a row is kept anyway.
#: The heartbeat is seconds apart and a row per heartbeat is the 86,400-a-day
#: mistake `reconciliation` already cost this repository once; but a table
#: that only records CHANGE cannot distinguish "nothing moved" from "nothing
#: ran", and those are opposite answers to the only question Phase 1 asks.
ALLOC_HEARTBEAT_SECONDS = 900.0

#: **`tight` MEANS THE NEXT LINEAGE WOULD NOT FIT** -- which its own
#: description always claimed and the code did not measure: it compared
#: headroom against a flat 15% of usable equity, a figure with no
#: relationship to the size of a lineage. On a float carrying three at
#: $1,200 each, $400 of headroom is not "nearly full"; it is a third of
#: what one more would need, and saying THAT is more use than a percent.
#:
#: The band is now the largest reservation currently held. With nothing
#: open there is nothing to compare against, and this share is the
#: fallback.
ALLOC_TIGHT_SHARE = 0.15


#: How far past the float the reservations must go before it is called short.
#: Free margin moves with the price: on 3 Dec it crossed the line seven times
#: in ten minutes by a few dollars, and each crossing held an account.
FLOAT_SHORT_DEADBAND = 0.02


def _where_it_stands(conn: sqlite3.Connection, acct, firm) -> dict:
    """How far this account is from each of its two lines, and if it is over.

    **TWO MARKS, BECAUSE THERE ARE TWO QUESTIONS.** The fail line is judged on
    the WORSE of balance and equity, which is how firms word it. What is left
    to CLIMB is judged on equity: the float it is compared with is the
    broker's free margin, which has already paid for an open trade's
    progress, so measuring the climb from the balance charged it twice.
    """
    start = float(acct["starting_balance"] or 0.0)
    bal = float(acct["balance"] or start)
    eq = float(acct["equity"] or 0.0)
    eq = eq if eq > 0 else bal
    out = {"bal_pct": 0.0, "eq_pct": 0.0, "climb_left": 0.0,
           "line_left": 0.0, "ended": None, "target": 0.0}
    if not start:
        return out
    try:
        p = hedger.stage_params(conn, firm, acct["phase"])
    except Exception:
        return out
    target = float(p.target_points)
    if acct["phase"] == "funded":
        # A funded account climbs to ITS payout target, not the firm's lock.
        target = float(_col_or(acct, "payout_target_pct") or target)
    out["target"] = target
    worst = (fleet.the_mark(bal, eq) - start) / start * 100.0
    out["bal_pct"] = (bal - start) / start * 100.0
    out["eq_pct"] = (eq - start) / start * 100.0
    # **THE SAME FAIL LINE FLEET SHOWS** (`fleet.fail_line`): the one the
    # hedge ledger tracks, which trails as the firm's does. This used to be
    # the static start-less-the-max-loss line whatever the firm's drawdown,
    # so on a trailing firm the card and Fleet's "to fail" disagreed.
    row = conn.execute(fleet.ACCOUNT_WITH_LINE + " WHERE a.account_id=?",
                       (acct["account_id"],)).fetchone() or acct
    price, _ = fleet.fail_line(row, firm, acct["phase"], float(p.mll_points))
    line = (fleet.the_mark(bal, eq) - price) / start * 100.0
    out["line_left"] = max(0.0, line)
    out["climb_left"] = max(0.0, target - out["eq_pct"])
    if line <= 1e-9:
        # **A DEAD ACCOUNT RESERVES NOTHING**, though it is still open here
        # until BLOWN is pressed. It used to reserve MORE than a fresh one,
        # the climb being measured from the bottom, and blocked live ones.
        out["ended"], out["climb_left"] = "lost", 0.0
    elif worst >= target - 1e-9:
        out["ended"], out["climb_left"] = "won", 0.0
    return out


def float_plan(conn: sqlite3.Connection, body: dict) -> dict:
    """What one trade would ask of the float. Writes nothing."""
    try:
        account_id = int(body.get("account_id"))
        risk = abs(float(body.get("risk_pct") or 0.0))
        rr = abs(float(body.get("rr") or 0.0))
        reward = abs(float(body.get("reward_pct") or 0.0))
        lots = abs(float(body.get("lots") or 0.0))
    except (TypeError, ValueError):
        return {"ok": False, "error": "a number is missing or not a number"}
    if not all(math.isfinite(x) for x in (risk, rr, reward, lots)):
        return {"ok": False, "error": "a number is missing or not a number"}
    al = allocation(conn)
    row = next((x for x in al["lineages"]
                if x["account_id"] == account_id), None)
    if row is None:
        return {"ok": False, "error": f"account {account_id} is not open"}
    if row["ended"]:
        return {"ok": False, "error":
                f"account {account_id} is finished: settle it first"}
    if body.get("full"):
        reward = row["climb_left"]
    elif rr > 0:
        if risk <= 0:
            return {"ok": False, "error": "type the risk to use a ratio"}
        reward = risk * rr
    if reward <= 0:
        return {"ok": False, "error": "type a target"}

    # The same cap the router's own "needs" uses: an evaluation's take profit
    # is trimmed at its target, a funded one runs to the master's.
    from tradesync.live.hedge import fleetroute
    cap = fleetroute.reward_cap(str(row["stage"]), row["climb_left"],
                                fleetroute.trim_buffer(conn))
    charged = reward if cap is None else min(reward, cap)
    per_point = (row["k_per_percent"] * al["excursion"]
                 * (1.0 + row["friction"]))
    cost = per_point * charged
    gain = row["k_per_percent"] * risk
    start = float(conn.execute(
        "SELECT starting_balance FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()[0] or 0.0)
    ratio = row["k_per_percent"] * 100.0 / start if start else 0.0
    margin = None
    if lots > 0:
        # The agent prices ONE prop lot at the ratio it last held, which need
        # not be this account's; scale it. Unknown stays unknown, never 0.
        each = _hedge_fact(conn, "margin_per_prop_lot")
        held = _hedge_fact(conn, "lots_per_prop_lot")
        if each and held and ratio:
            margin = float(each) * ratio / float(held) * lots
    others = al["committed"] - row["reservation"]
    room = al["usable_equity"] - others
    need = cost + (margin or 0.0)
    notes = []
    if not al["known"]:
        notes.append("no_float")
    if reward > row["climb_left"] + 1e-9:
        notes.append("past_target" if cap is not None else "past_payout")
    if risk > row["line_left"] + 1e-9:
        notes.append("past_line")
    if row["open_pairs"]:
        notes.append("trade_open")
    if lots > 0 and margin is None:
        notes.append("margin_unknown")
    r2 = lambda v: None if v is None else round(v, 2)      # noqa: E731
    return {
        "ok": True, "account_id": account_id, "stage": row["stage"],
        "k_per_percent": row["k_per_percent"],
        "risk_pct": round(risk, 4), "reward_pct": round(reward, 4),
        "charged_pct": round(charged, 4),
        "rr": round(reward / risk, 3) if risk else None,
        "risk_money": r2(start * risk / 100), "reward_money": r2(start * reward / 100),
        "hedge_cost": r2(cost), "hedge_gain": r2(gain),
        "hedge_lots": r2(lots * ratio) if lots else None,
        "margin": r2(margin), "need": r2(need),
        "usable": al["usable_equity"], "others": r2(others), "room": r2(room),
        "after": r2(room - need),
        "fits": bool(al["known"] and room - need >= 0),
        "known": al["known"],
        "max_reward_pct": (r2(max(0.0, room - (margin or 0.0)) / per_point)
                           if per_point > 0 else None),
        "max_rr": (r2(max(0.0, room - (margin or 0.0)) / per_point / risk)
                   if per_point > 0 and risk > 0 else None),
        "notes": notes,
    }


def float_reserve(conn: sqlite3.Connection, body: dict, *,
                  actor: str = "dashboard") -> dict:
    """Set what one account keeps reserved: the full climb, or one trade."""
    if body.get("mode") == "full":
        try:
            account_id = int(body.get("account_id"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "account_id is required"}
        new = ("full", None, None, None)
    else:
        plan = float_plan(conn, body)
        if not plan["ok"]:
            return plan
        account_id = plan["account_id"]
        if plan["risk_pct"] and plan["rr"]:
            # A risk and an R: that IS the account's next trade, so it is
            # saved where the card saves it -- the account's one risk and
            # its R -- not as a second copy only the reservation reads.
            from tradesync.live.hedge import fleetroute
            out = fleetroute.set_plan(conn, {"account_id": account_id,
                                             "risk_pct": plan["risk_pct"],
                                             "rr": plan["rr"]}, actor=actor)
            if not out.get("ok"):
                return out
            _check_alloc(conn)
            return {"ok": True, "account_id": account_id, "mode": "trade",
                    "reserve_pct": round(plan["risk_pct"] * plan["rr"], 6)}
        new = ("trade", plan["reward_pct"], None, None)
    if account_id not in hedger.open_lineages(conn):
        return {"ok": False, "error": f"account {account_id} is not open"}
    conn.execute(
        "UPDATE hedge_ledger SET reserve_mode=?, reserve_pct=?, "
        "       reserve_risk_pct=?, reserve_rr=?, updated_at=? "
        " WHERE account_id=?", (*new, now(), account_id))
    safety.audit(conn, actor, "factory.reserve", "hedge_ledger", account_id,
                 after=dict(zip(("mode", "pct", "risk_pct", "rr"), new)))
    _check_alloc(conn)
    return {"ok": True, "account_id": account_id, "mode": new[0],
            "reserve_pct": new[1]}


def allocation(conn: sqlite3.Connection, pol: dict | None = None) -> dict:
    """**THE FLOAT IS A SHARED RESOURCE WITH A QUEUE** (plan 3.3).

        reservation(a) = K_a x span_a x excursion x (1 + friction_a)
        committed      = sum of those over every open lineage
        headroom       = usable_equity - committed

    Four rules, each of which is a way to get this wrong, and the plan
    states all four:

    1. **Against the PATH, not the endpoint.** Margin binds on floating
       P&L: an account mid-climb already has an open hedge whose
       unrealised loss is against equity, and the prop can overshoot its
       target intra-trade before the payout is taken. So the span is
       multiplied by `reservation_excursion`.

       **IT SHIPS AT 1.0 AND THE REASONING THAT PUT IT AT 1.5 IS STILL
       SOUND -- they answer different questions.** 1.5 comes from this
       operator's own measured daily adverse excursion: 1.45% mean
       against a 3.47% worst day, so reserving the path rather than the
       endpoint means reserving about half as much again. That is the
       right number for a float sized to carry the worst case.

       It is not the right number for THIS float. Sized for the measured
       case, 1.5 reserves capacity that is never used and refuses the
       second lineage the allocator exists to admit -- a refusal is an
       UNHEDGED outcome, not a safe one (F7), so over-reserving buys
       nothing and costs the thing being built. Lowered to 1.0 in live
       schema v50, deliberately, with the trade stated: a lineage that
       takes a deep intra-trade excursion can now press the float harder
       than the reservation predicted. Raise it as the float grows.

       This paragraph said 1.5 for a release after the default became
       1.0. A comment that disagrees with the code is worse than no
       comment: it is the number a reader will quote back.
    2. **It decays, and is recomputed every heartbeat.** An account 1%
       from a 3% target needs `K x 1`, not `K x 3`. Pinning the figure at
       stage entry over-reserves by up to 3x and starves the queue, which
       is F7 -- and a starved lineage is not a safe one, it is an
       UNHEDGED one.
    3. **`usable_equity` is not equity.** It is equity less what the
       broker is already holding for what is open. `capacity_lots`
       already derives the float's carrying capacity from its own
       reported equity and free margin, which is the measured figure --
       never `order_calc_margin`, which is blind to this broker's news
       cap. See `prop-hedge-exness-margin-quote`.
    4. **One writer.** The figures are computed here, on the control
       host, inside whatever transaction the caller holds. Two agents
       asking at once is F5; the defence is that nothing else computes
       this and the check and the write are one statement.

    **And I10: the bleed is charged GROSS.** `K x span` is what the cover
    returns; `K x span x (1 + friction)` is what carrying it costs, and
    charging net moved the simulator's p99 float by +26% on FN Stellar
    1-Step and +43% on FTMO 1-Step on its own. The friction is each
    lineage's OWN measured shortfall, not a fleet constant.

    Pure computation. It decides nothing and writes nothing -- see
    `record_allocation` for the Phase 1 shadow record and `_check_alloc`
    for the alert.
    """
    pol = pol or hedger.policy(conn)
    excursion = float(pol.get("reservation_excursion") or 1.0)

    cap = hedger.capacity_lots(conn, pol)
    equity = float(cap.get("equity") or 0.0)
    # **`usable_equity` IS NOT EQUITY** -- plan 3.3 rule 3. It is equity
    # less what the broker is already holding against the open book, and
    # the broker reports that directly as FREE MARGIN. That figure is the
    # measured one and is the only one this host may use:
    # `order_calc_margin` is blind to this broker's news cap and quotes a
    # requirement that does not apply when it matters most. See
    # `prop-hedge-exness-margin-quote`.
    #
    # Falling back to equity when free margin has not been reported is
    # deliberately the OPTIMISTIC direction, and it is safe only because
    # an unreported EQUITY is treated as unknown below and refuses
    # outright. A float that reports equity but not free margin is an
    # older agent, not a missing one.
    hrow = active_hedge_account(conn)
    acct = _hedge_account_row(conn, hrow) if hrow is not None else {}
    free = acct.get("margin_free") if isinstance(acct, dict) else None
    usable = max(0.0, float(free)) if free is not None else max(0.0, equity)
    margin_used = round(max(0.0, equity - usable), 2)

    rows = []
    committed = 0.0
    from tradesync.live.hedge import fleetroute as _fr
    trim_buf = _fr.trim_buffer(conn)
    for account_id in hedger.open_lineages(conn):
        led = hedger.read_ledger(conn, account_id)
        if led is None:
            continue
        acct = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                            (account_id,)).fetchone()
        if acct is None:
            continue
        firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (acct["firm_id"],)).fetchone()
        k = float(led["k_per_percent"] or 0.0)

        # The span is what is LEFT to climb, not the whole target -- rule
        # 2 -- and an account that is finished has nothing left to climb.
        w = _where_it_stands(conn, acct, firm)
        span = w["climb_left"]
        full_span = span
        mode = str(_col_or(led, "reserve_mode", "full") or "full")
        planned = _col_or(led, "reserve_pct")
        # One trade at the account's one risk x its R: read live, so changing
        # the risk anywhere (the card, Fleet) moves the reservation with it.
        rr_typed = _col_or(led, "reserve_rr")
        if mode == "trade" and rr_typed is not None:
            planned = float(acct["risk_pct"] or 0.0) * float(rr_typed)
        if mode == "trade" and planned is not None and not w["ended"]:
            # Measured from the last CLOSED balance, so an open trade's own
            # progress comes off it and the next trade starts it again.
            span = max(0.0, float(planned) - (w["eq_pct"] - w["bal_pct"]))
            # An evaluation's take profit is trimmed at its target, so one
            # trade cannot win past it; a funded one is not, so it can.
            # The same rule as the routing "needs" (`fleetroute.reward_cap`).
            from tradesync.live.hedge import fleetroute
            win_cap = fleetroute.reward_cap(str(acct["phase"]), w["climb_left"], trim_buf)
            if win_cap is not None:
                span = min(span, win_cap)

        # **I10: THE BLEED IS CHARGED GROSS.** `K x span` is what the
        # cover returns; `K x span x (1 + friction)` is what carrying it
        # costs, and `payout_plan` has said so in words for months while
        # nothing else repeated it. Charging net moved the simulator's p99
        # float by +26% on FN Stellar 1-Step and +43% on FTMO 1-Step on
        # its own. The figure is each lineage's OWN measured allowance,
        # never a fleet constant.
        #
        # **A SHARE, NOT POINTS.** `friction_allowance` is stored in % POINTS
        # -- it is subtracted from the cover in K's denominator -- and this
        # used it as the fraction: 0.9955 points (20% of a 5-point cover)
        # became a 99.55% surcharge and nearly doubled the reservation. The
        # share is the allowance over the cover it was taken from, which is
        # the measured shortfall `payout_plan` already uses.
        allowance = float(led["friction_allowance"] or 0.0)
        cover = float(_col_or(led, "cover_points", 0.0) or 0.0)
        friction = allowance / cover if cover > 0 else 0.0
        reservation = k * span * excursion * (1.0 + friction)
        committed += reservation
        rows.append({
            "account_id": account_id, "stage": led["stage"],
            "k_per_percent": round(k, 2),
            "span_pct": round(span, 4),
            "excursion": excursion,
            "friction": round(friction, 4),
            "reservation": round(reservation, 2),
            "full_reservation": round(
                k * full_span * excursion * (1.0 + friction), 2),
            "ended": w["ended"],
            "login": ("" if _login_is_unset(acct["broker_login"])
                      else str(acct["broker_login"])),
            "climb_left": round(full_span, 4),
            "line_left": round(w["line_left"], 4),
            "mode": mode,
            "reserve_pct": planned,
            "reserve_risk_pct": (float(acct["risk_pct"] or 0.0)
                                 if rr_typed is not None else None),
            "reserve_rr": _col_or(led, "reserve_rr"),
            "open_pairs": conn.execute(
                "SELECT COUNT(*) FROM hedge_position WHERE account_id=? "
                "   AND state IN ('open','closing')", (account_id,)).fetchone()[0],
            "short": bool(_col_or(led, "blocked_at")),
        })

    headroom = usable - committed
    # **"UNKNOWN" MEANS NEITHER FIGURE IS KNOWN.** `capacity_lots` reads
    # equity off the hedge AGENT's heartbeat; free margin comes from the
    # hedge ACCOUNT row, which a snapshot fills in. Either one answers the
    # question "how much can this float carry", so requiring the first
    # reported `over` on a float whose free margin was sitting right there
    # -- a refusal, under enforcement, on data the system had.
    known = bool(cap.get("equity")) or free is not None
    # The alert is what remembers, as in `_float_is_thin`: going short takes
    # crossing the deadband, and coming back takes actually fitting.
    standing = conn.execute(
        "SELECT 1 FROM alert WHERE dedupe_key='hedge_overcommitted' "
        "  AND cleared_at IS NULL").fetchone() is not None
    if not known:
        # **NO HEARTBEAT, NO ANSWER.** Rule 3's other half, and the one
        # that decides how this fails: silence is not safety. An unknown
        # float reads as `over`, which under Phase 2 refuses -- refusing
        # on missing data is the direction that cannot liquidate anything.
        verdict = "over"
        note = "no float heartbeat: equity unknown, so nothing is authorised"
    elif headroom < -(0.0 if standing else usable * FLOAT_SHORT_DEADBAND):
        verdict = "over"
        note = (f"committed {committed:,.2f} against {usable:,.2f} usable")
    else:
        biggest = max((float(r["reservation"]) for r in rows), default=0.0)
        need = biggest if biggest > 0 else usable * ALLOC_TIGHT_SHARE
        if usable > 0 and headroom < need:
            verdict = "tight"
            note = (f"{headroom:,.2f} free -- another lineage would need "
                    f"about {need:,.2f}")
        else:
            verdict = "ok"
            note = ""

    return {"lineages": rows, "committed": round(committed, 2),
            "usable_equity": round(usable, 2),
            "known": known,
            "equity": round(equity, 2), "margin_used": round(margin_used, 2),
            "headroom": round(headroom, 2), "verdict": verdict, "note": note,
            "excursion": excursion,
            "enforcing": bool(pol.get("allocator_enforce")),
            "max_lineages": int(pol.get("max_lineages") or 1)}


def record_allocation(conn: sqlite3.Connection, pol: dict | None = None) -> dict:
    """Phase 1: compute the allocation on a heartbeat and write it down.

    **NOTHING ACTS ON IT HERE**, which is the whole of Phase 1 -- the
    numbers are recorded so they can be compared against what the system
    actually did, and a shadow allocator that disagrees with reality must
    be fixed before it is ever allowed to refuse. That comparison is the
    gate in front of Phase 2.

    Change-gated. A row when a figure moves by a cent, and one every
    `ALLOC_HEARTBEAT_SECONDS` regardless, because a table that records
    only change cannot tell "nothing moved" from "nothing ran".
    """
    out = allocation(conn, pol)
    last = conn.execute(
        "SELECT at_ts, committed, usable_equity, verdict FROM hedge_allocation "
        " ORDER BY id DESC LIMIT 1").fetchone()
    moved = (
        last is None
        or last["verdict"] != out["verdict"]
        or abs(float(last["committed"] or 0) - out["committed"]) > 0.005
        or abs(float(last["usable_equity"] or 0) - out["usable_equity"]) > 0.005
    )
    if not moved:
        age = _alloc_age_seconds(last["at_ts"])
        if age is not None and age < ALLOC_HEARTBEAT_SECONDS:
            return out

    stamp = now()
    if out["lineages"]:
        for r in out["lineages"]:
            conn.execute(
                """INSERT INTO hedge_allocation (at_ts, account_id, stage,
                       k_per_percent, span_pct, friction, reservation,
                       committed, usable_equity, headroom, verdict, note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (stamp, r["account_id"], r["stage"], r["k_per_percent"],
                 r["span_pct"], r["friction"], r["reservation"],
                 out["committed"], out["usable_equity"], out["headroom"],
                 out["verdict"], out["note"]))
    else:
        # A row with no lineage still says the allocator ran, which is the
        # distinction the heartbeat interval exists to preserve.
        conn.execute(
            """INSERT INTO hedge_allocation (at_ts, account_id, committed,
                   usable_equity, headroom, verdict, note)
               VALUES (?,NULL,?,?,?,?,?)""",
            (stamp, out["committed"], out["usable_equity"], out["headroom"],
             out["verdict"], out["note"]))
    return out


def _alloc_age_seconds(stamp) -> float | None:
    """How long ago, in seconds, or None if it cannot be read.

    **NOT `_age_seconds`, WHICH ALREADY EXISTS** with a second required
    argument and is defined further down this file -- so the later `def`
    won the name, every call here passed one argument, and `_apply_event`
    raised `missing 1 required positional argument` on EVERY prop
    snapshot. That is the whole heartbeat: the daily check, the naked
    check, the gate and the allocator all ride on it.
    """
    if not stamp:
        return None
    try:
        return (datetime.fromisoformat(now())
                - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


def _release_blocks(conn: sqlite3.Connection, keep=()) -> None:
    """The float fits again, so the mark and the allocator's OWN hold come off.

    **ONLY ITS OWN.** A hold after a hedge that was really refused is a
    person's to lift, and so is every other lock. The allocator's hold used
    to carry the refusal's words, so one it wrote before they were split is
    recognised by who wrote it -- unless a refusal is standing as well.
    """
    for r in conn.execute(
            "SELECT l.account_id, l.blocked_at, a.routing_lock_reason AS why "
            "  FROM hedge_ledger l JOIN prop_account a USING (account_id) "
            " WHERE l.blocked_at IS NOT NULL OR (a.routing_locked=1 "
            "   AND a.routing_lock_reason IN (?,?))",
            (safety.FLOAT_SHORT_LOCK_REASON,
             safety.REFUSAL_LOCK_REASON)).fetchall():
        account_id = int(r["account_id"])
        if account_id in keep:
            continue
        if r["blocked_at"]:
            conn.execute(
                "UPDATE hedge_ledger SET blocked_at=NULL, blocked_reason=NULL, "
                "updated_at=? WHERE account_id=?", (now(), account_id))
        ours = r["why"] == safety.FLOAT_SHORT_LOCK_REASON
        if r["why"] == safety.REFUSAL_LOCK_REASON:
            wrote = conn.execute(
                "SELECT actor FROM audit_log WHERE action='lock_account' "
                "   AND subject_id=? ORDER BY audit_id DESC LIMIT 1",
                (str(account_id),)).fetchone()
            refused = conn.execute(
                "SELECT 1 FROM alert WHERE kind='hedge_refused' "
                "   AND account_id=? AND cleared_at IS NULL",
                (account_id,)).fetchone()
            ours = (wrote is not None and wrote["actor"] == "allocator"
                    and refused is None)
        if ours:
            safety.unlock_account(conn, account_id, "allocator")


def _check_alloc(conn: sqlite3.Connection, pol: dict | None = None) -> dict:
    """**I2, ON EVERY HEARTBEAT**: the reservations must fit in the float.

    The alert is `critical` and not a warning, for the F7 reason that runs
    through this whole design: an over-committed float does not mean the
    prop accounts stop trading, it means the next one trades UNHEDGED.
    Being short of float is indistinguishable, from the prop side, from
    having no hedge at all.

    Cleared the moment it fits again -- an alert does not outlive its
    condition -- and raised only while there is something to cover. A
    float short of a reservation for a lineage holding nothing is
    arithmetic, not an emergency.
    """
    out = record_allocation(conn, pol)
    key = "hedge_overcommitted"
    if out["verdict"] != "over" or not out["lineages"]:
        safety.clear_alert(conn, key)
        _release_blocks(conn)
        return out
    pol = pol or hedger.policy(conn)
    routed = str(pol.get("factory_route_mode") or "off") == "on"
    # **THE RESERVATION MONITORS; IT NEVER HOLDS AN ACCOUNT** (operator's
    # decision, 9 Dec 2026). It used to hold the newest lineage when short
    # (`allocator_enforce` with routing off). A heartbeat judges the whole
    # CLIMB, not the next trade -- the per-trade gate in `fleetroute` asks
    # the right question -- so this is the alarm and nothing more, and any
    # hold an older build wrote is lifted.
    _release_blocks(conn)
    # Critical only where a trade could go out unhedged: with routing on,
    # a trade the float cannot carry is SKIPPED, so a short float is a
    # warning about missed signals, not about naked positions.
    safety.raise_alert(
        conn, "hedge_overcommitted", "warn" if routed else "critical",
        f"the float cannot cover what is open: {out['committed']:,.2f} "
        f"reserved against {out['usable_equity']:,.2f} usable. {out['note']}. "
        + ("Trades that do not fit the free float are skipped. "
           if routed else "Hedges are still placed. ")
        + "Settle finished accounts, reserve less, or add money to the "
          "hedge account.",
        dedupe_key=key, account_id=None,
        detail={"committed": out["committed"],
                "usable_equity": out["usable_equity"],
                "headroom": out["headroom"],
                "enforcing": out["enforcing"],
                "lineages": out["lineages"]})
    return out


def ledger_reconciliation(conn: sqlite3.Connection) -> dict:
    """**RECOMPUTE THE LEDGER FROM THE PAIR ROWS AND SEE IF IT AGREES.**

    Multi-hedge Phase 0, item 4. Everything in `hedge_stage` is an
    accumulator written as events arrive; everything in `hedge_position` is
    one row per real pair. They are two records of the same money, and
    until now nothing had ever subtracted one from the other.

    It is the LATE catch -- invariant I8's own job description, "catches
    everything above late but catches it". I1, I5 and I6 are each meant to
    stop a specific fault at the moment it happens; this asks, once a day,
    whether any of them failed silently.

    Four checks, every one recomputed from the pairs:

    * **I1** -- no prop ticket is held by two lineages. Structural since
      the key became composite (v47), and asserted anyway: a structural
      guarantee that nothing ever tests is a guarantee nobody notices
      losing.
    * **I5** -- every pair inside one stage carries the same `k_at_open`.
      That IS "K is frozen within a stage": pairs opened either side of a
      mid-stage re-strike would disagree with each other, which is the
      -$76,717 bug seen from the pair rows. It deliberately does NOT
      compare against the ledger's current K -- `edit_lineage` re-strikes
      it legitimately when a fee is corrected, and account 2 carries
      exactly that today (pairs at 94.38, ledger at 98.29 after the carry
      was added). That is an operator correction, not a drift.
    * **I6** -- every pair's `account_id` matches the lineage its
      `stage_id` belongs to. F3, wrong-lineage attribution: a plausible K,
      slightly wrong, and systematic mis-sizing in whichever direction the
      wrong sunk points.
    * **I8** -- each stage's `hedge_pnl` and `exec_cost` equal the sum of
      its own pairs'. **Net of run-on**, which is the whole subtlety:
      `hedge_position.realised_pnl` is the position's total while the
      stage books only the MIRROR, so a hedge left on its own brackets
      past the prop leg shows up as a difference that is correct. Account
      2's funded stage reads -244.76 against pairs totalling -247.22, and
      the -2.46 between them is exactly `runon_pnl`.

    And the float's own reconciliation rides along, since `reconcile()`
    already asks the one question these do not: whether the book agrees
    with what the broker says.

    Reports; never corrects. Which of two records is wrong is not
    something arithmetic can know.
    """
    checks: list[dict] = []

    def record(name, invariant, ok, found, detail=""):
        checks.append({"check": name, "invariant": invariant,
                       "ok": bool(ok), "found": found, "detail": detail})

    # ---- I1 --------------------------------------------------------------
    dupes = conn.execute(
        """SELECT prop_ticket, COUNT(*) n FROM hedge_position
            WHERE account_id IS NOT NULL
            GROUP BY prop_ticket HAVING n > 1""").fetchall()
    record("one ticket, one lineage", "I1", not dupes, len(dupes),
           "; ".join(f"ticket {r['prop_ticket']} on {r['n']} lineages"
                     for r in dupes))

    # ---- I5 --------------------------------------------------------------
    # **A TRAILING LINE RE-STRIKES K INSIDE A STAGE, ON PURPOSE** (v54,
    # contract 4.2). Each applied re-strike is one more K the stage may
    # legitimately carry, and it is recorded in `hedge_restrike`; anything
    # beyond that count is still the drift this check exists for.
    split_k = conn.execute(
        """SELECT p.stage_id, COUNT(DISTINCT p.k_at_open) n,
                  MIN(p.k_at_open) lo, MAX(p.k_at_open) hi
             FROM hedge_position p
             JOIN hedge_stage hs ON hs.stage_id = p.stage_id
            WHERE p.stage_id IS NOT NULL AND p.k_at_open IS NOT NULL
              AND p.k_at_open > 0
            GROUP BY p.stage_id
           HAVING n > 1 + (SELECT COUNT(*) FROM hedge_restrike r
                            WHERE r.account_id = hs.account_id
                              AND r.applied = 1
                              AND r.at_ts >= hs.opened_at
                              AND (hs.closed_at IS NULL
                                   OR r.at_ts <= hs.closed_at))""").fetchall()
    record("K is one number inside a stage", "I5", not split_k, len(split_k),
           "; ".join(f"stage {r['stage_id']}: {r['lo']} .. {r['hi']}"
                     for r in split_k))

    # ---- I6 --------------------------------------------------------------
    wrong = conn.execute(
        """SELECT p.prop_ticket, p.account_id AS pair_acct,
                  s.account_id AS stage_acct
             FROM hedge_position p JOIN hedge_stage s
               ON s.stage_id = p.stage_id
            WHERE p.account_id IS NOT s.account_id""").fetchall()
    record("a pair belongs to its stage's lineage", "I6", not wrong,
           len(wrong),
           "; ".join(f"ticket {r['prop_ticket']}: pair {r['pair_acct']} "
                     f"vs stage {r['stage_acct']}" for r in wrong))

    # ---- I8 --------------------------------------------------------------
    worst = 0.0
    off = []
    for r in conn.execute(
        """SELECT s.stage_id, s.account_id, s.stage, s.hedge_pnl, s.exec_cost,
                  COALESCE(SUM(p.realised_pnl - COALESCE(p.runon_pnl, 0)), 0)
                      AS pair_pnl,
                  COALESCE(SUM(p.exec_cost), 0) AS pair_cost
             FROM hedge_stage s
             LEFT JOIN hedge_position p
                    ON p.stage_id = s.stage_id AND p.state = 'closed'
                   AND p.hedge_ticket IS NOT NULL
            GROUP BY s.stage_id""").fetchall():
        d_pnl = float(r["hedge_pnl"] or 0) - float(r["pair_pnl"] or 0)
        d_cost = float(r["exec_cost"] or 0) - float(r["pair_cost"] or 0)
        worst = max(worst, abs(d_pnl), abs(d_cost))
        # A cent, not an epsilon. Both sides are records rather than two
        # readings of a moving number, so anything above rounding is real.
        if abs(d_pnl) > 0.005 or abs(d_cost) > 0.005:
            off.append(f"stage {r['stage_id']} ({r['stage']} of "
                       f"{r['account_id']}): P&L off by {d_pnl:+.2f}, "
                       f"cost off by {d_cost:+.2f}")
    record("a stage's totals are its pairs' totals", "I8", not off, len(off),
           "; ".join(off))

    # ---- the float, which asks the one question the others do not --------
    try:
        f = reconcile(conn)
    except Exception as exc:                  # a monitor must not break
        f = {"checked": False, "why": f"{type(exc).__name__}: {exc}"}
    if f.get("checked"):
        ok = abs(float(f.get("drift") or 0)) <= float(f.get("tolerance") or 0)
        worst = max(worst, abs(float(f.get("drift") or 0)))
        record("the float's book is the broker's balance", "I8",
               ok, round(float(f.get("drift") or 0), 2),
               "" if ok else f"drift {f.get('drift')} against a tolerance "
                             f"of {f.get('tolerance')}")
    else:
        record("the float's book is the broker's balance", "I8", True, None,
               f.get("why") or "not checked")

    failures = [c for c in checks if not c["ok"]]
    return {"verdict": "drift" if failures else "clean",
            "checks": len(checks), "failures": len(failures),
            "worst": round(worst, 4), "detail": checks}


def record_reconciliation(conn: sqlite3.Connection, *,
                          actor: str = "timer") -> dict:
    """Run `ledger_reconciliation` and write the day's verdict down.

    **ONE ROW PER DAY, REPLACED, NOT APPENDED.** The gate in front of
    Phase 1 is "clean for fourteen consecutive days", so the unit has to
    be the day; a timer that fires twice must not make a fortnight arrive
    sooner. The LAST run of a day wins, which is the one that saw the most.

    The day is the FIRM's day (`fleet.trading_day`), like every other
    boundary here, so a verdict and the stage it is about agree on which
    day they happened on.
    """
    out = ledger_reconciliation(conn)
    firm = conn.execute(
        "SELECT daily_reset_hour_utc FROM firm ORDER BY firm_id LIMIT 1"
    ).fetchone()
    hour = (firm["daily_reset_hour_utc"] if firm else 0) or 0
    day = fleet.trading_day(now(), hour)
    conn.execute(
        """INSERT INTO factory_recon (day, at_ts, verdict, checks, failures,
                                      worst, detail)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(day) DO UPDATE SET
               at_ts=excluded.at_ts, verdict=excluded.verdict,
               checks=excluded.checks, failures=excluded.failures,
               worst=excluded.worst, detail=excluded.detail""",
        (day, now(), out["verdict"], out["checks"], out["failures"],
         out["worst"], json.dumps(out["detail"])))

    # **THE ALERT IS THE DAY'S, NOT THE CHECK'S.** Keyed per day so a
    # fortnight of drift is a fortnight of rows rather than one that
    # flickers -- and so a day that went bad stays readable after the
    # condition clears, which is how the gate below gets audited.
    if out["failures"]:
        safety.raise_alert(
            conn, "factory_recon", "critical",
            f"the ledger and the pair rows disagree: "
            f"{out['failures']} of {out['checks']} checks failed, worst "
            f"{out['worst']:,.2f}. " + "; ".join(
                c["detail"] or c["check"] for c in out["detail"]
                if not c["ok"]),
            dedupe_key=f"factory_recon:{day}", account_id=None,
            detail={"day": day, **{k: out[k] for k in
                                   ("verdict", "checks", "failures", "worst")},
                    "note": "multi-hedge Phase 0 item 4. Phase 1 may not "
                            "begin until this has run clean for fourteen "
                            "consecutive days."})
    else:
        safety.clear_alert(conn, f"factory_recon:{day}")

    out["day"] = day
    out["streak"] = clean_streak(conn)
    safety.audit(conn, actor, "factory.reconciliation", "factory_recon", None,
                 after={"day": day, "verdict": out["verdict"],
                        "failures": out["failures"],
                        "streak": out["streak"]})
    return out


def clean_streak(conn: sqlite3.Connection) -> int:
    """Consecutive clean days, most recent first, stopping at the first that
    was not. **A missing day breaks it too**, which is the point: the gate
    says fourteen days of a job RUNNING clean, and a day the timer never
    fired is a day nothing was checked.
    """
    rows = conn.execute(
        "SELECT day, verdict FROM factory_recon ORDER BY day DESC LIMIT 40"
    ).fetchall()
    if not rows:
        return 0
    streak = 0
    expect = None
    for r in rows:
        if r["verdict"] != "clean":
            break
        day = date.fromisoformat(r["day"])
        if expect is not None and day != expect:
            break                       # a gap: nothing checked that day
        streak += 1
        expect = day - timedelta(days=1)
    return streak


def reconcile(conn: sqlite3.Connection,
              hedge_account_id: int | None = None) -> dict:
    """Does the ledger agree with the hedge account's own balance?

    THE CHECK THAT WOULD HAVE CAUGHT LINEAGE 13 THE MINUTE IT HAPPENED. Every
    figure in the ledger is something an agent said over a wire; the hedge
    account's balance is what a broker did. When a pair's P&L goes unmeasured,
    is read stale, or is lost entirely, those two stop agreeing -- and nothing
    compared them.

    THE WHOLE LIFE OF ONE ACCOUNT (v25), not a delta since an attempt opened.
    The old shape could only subtract two balance readings, which meant:

      * it spanned whatever accounts `role='hedge'` had ever reported, so a new
        $3,000 account was measured against the previous one's closing 3,627.89
        and reported a drift of -627.89 -- the previous attempt's profit,
        arriving as a warning about the attempt after it;
      * its baseline was a READING, so one taken mid-trade was 32.83 out;
      * and a deposit or a withdrawal had to be reported as drift, because
        there was nowhere to record one. Taking the profit off a hedge account
        is a normal Tuesday, and it looked identical to the ledger losing a
        pair.

    Now both sides are built from records:

        book  = funding - withdrawals - fees paid out of it + realised P&L
        truth = what the broker says the balance is

    Anything left over is drift with no innocent explanation, and the one
    remaining assumption is named in the alert: that nothing but hedging, the
    recorded movements and the recorded fees moves this account.

    Still REPORTS rather than corrects. The broker is the authority on the
    balance; which of our rows is wrong is not something this can know.
    """
    row = None
    if hedge_account_id:
        row = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                           (hedge_account_id,)).fetchone()
        if row is None:
            return {"checked": False, "why": f"no hedge account {hedge_account_id}"}
    else:
        row = active_hedge_account(conn)
    if row is None:
        return {"checked": False,
                "why": "no hedge account has reported yet"}

    acct = _hedge_account_row(conn, row)
    if acct["balance"] is None:
        return {"checked": False, "hedge_account_id": acct["hedge_account_id"],
                "why": f"account {acct['broker_login']} has not reported a "
                       f"balance yet"}
    if acct["funding_implied"] and not acct["opening"]:
        return {"checked": False, "hedge_account_id": acct["hedge_account_id"],
                "why": f"nothing says what {acct['label']} was funded with"}

    drift = acct["drift"]
    # A cent of rounding is not a drift. 0.2% of the book, or a dollar: tighter
    # than the old 2%-of-a-delta, because both sides are now records rather
    # than two readings of a moving number.
    tolerance = max(1.0, abs(acct["book"]) * 0.002)
    return {
        "checked": True,
        "hedge_account_id": acct["hedge_account_id"],
        "label": acct["label"], "broker_login": acct["broker_login"],
        "funded": acct["funded"], "funding_implied": acct["funding_implied"],
        "opening": acct["opening"],
        "withdrawn": acct["withdrawn"], "fees_paid": acct["fees_paid"],
        "hedge_pnl": acct["hedge_pnl"], "exec_cost": acct["exec_cost"],
        "pairs_closed": acct["pairs"],
        # A closed pair recorded at exactly zero is the shape the bug took.
        "pairs_at_zero": acct["pairs_at_zero"],
        "book": acct["book"], "broker_balance": acct["balance"],
        # So a reader can tell a book that has been adjusted from one that
        # never needed it. Nothing else reports this.
        "open_cost_charged": acct["open_cost_charged"],
        "drift": drift, "tolerance": round(tolerance, 2),
        "agrees": abs(drift) <= tolerance,
        "as_of": acct["last_seen"],
    }


def _check_reconciliation(conn: sqlite3.Connection,
                          hedge_account_id: int | None = None, *,
                          may_raise: bool = True) -> None:
    """Raise when the ledger and the account have parted company. Clear when
    they come back together.

    RAISED FROM THE HEARTBEAT, NOT FROM THE CLOSE. Both numbers move on a
    settled trade, but they do not move at the same instant: the ledger moves
    when the HEDGE_CLOSED is ingested and the balance moves when the hedge
    agent next reports it, a few seconds behind. Checking on the close
    therefore compared a ledger that included the trade against a balance that
    did not, and raised a drift of exactly that trade -- every single time a
    pair settled. Lineage 14 collected four of them, each spurious.

    An alert that fires on every trade is an alert that gets ignored, so the
    arrival of the broker's own number is the moment to ask the question.

    **BUT CLEARING IS NOT THE SAME QUESTION.** It used to live behind the same
    trigger, which made "the books agree" sayable only on a settled trade --
    and the drift this exists to catch is most often resolved by the LEDGER
    catching up, not by the balance moving again. Alert 173 on the live box
    was raised 16 Oct 16:47 in exactly the race described above, resolved
    within seconds, and was still open two days later announcing a book of
    3,262.38 against an account that agreed to the cent: the fleet had simply
    not settled another trade.

    So `may_raise=False` asks only whether an open drift can be retired. The
    race cannot produce a false CLEAR -- it makes the two sides disagree while
    the ledger is ahead, never agree -- so this direction is safe on every
    heartbeat. It costs nothing when there is no alert, which is almost
    always: the lookup below returns first.
    """
    if not may_raise and conn.execute(
            "SELECT 1 FROM alert WHERE kind IN ('hedge_ledger_drift', "
            "'hedge_account_new') AND cleared_at IS NULL LIMIT 1").fetchone() is None:
        return                      # nothing to retire; do not go looking
    r = reconcile(conn, hedge_account_id)
    if not r.get("checked"):
        return
    hid = r["hedge_account_id"]
    if r.get("agrees"):
        safety.clear_alert(conn, f"hedge_ledger_drift:{hid}")
        # "Say where its money came from" is answered once the funding is
        # stated and the books agree with the broker. It asked and never
        # cleared.
        if not r.get("funding_implied") and r.get("broker_login"):
            safety.clear_alert(conn, f"hedge_account_new:{r['broker_login']}")
        return
    if not may_raise:
        return
    safety.raise_alert(
        conn, "hedge_ledger_drift", "warn",
        f"{r['label']} holds {r['broker_balance']:,.2f}, the books say "
        f"{r['book']:,.2f} - {r['drift']:+,.2f}",
        f"hedge_ledger_drift:{hid}",
        detail={"hedge_account_id": hid, "book": r["book"],
                "broker_balance": r["broker_balance"],
                "funded": r["funded"], "funding_implied": r["funding_implied"],
                "withdrawn": r["withdrawn"], "fees_paid": r["fees_paid"],
                "hedge_pnl": r["hedge_pnl"],
                "pairs_at_zero": r["pairs_at_zero"],
                "note": "the broker's balance is the truth. A pair recorded at "
                        "0.00 is one cause; money moved on this account "
                        "without a record of it is the other -- record it on "
                        "the Hedge tab and this clears itself."})


#: How long a drift has to stand before it is offered as a transfer to
#: record. The ledger and the balance move at different instants -- see
#: `_check_reconciliation` -- so a drift seconds old is very often a race
#: that is about to resolve itself. One that has survived this long is not.
DRIFT_SETTLES_SECONDS = 45.0


def transfer_offer(conn: sqlite3.Connection,
                   hedge_account_id: int | None = None) -> dict | None:
    """**THE MOVEMENT THE BOOKS CAN SEE BUT NOBODY HAS WRITTEN DOWN.**

    Recording a transfer is two actions in two systems: move the money at the
    broker, then describe it here. Nothing binds the pair, so the record can
    exist without the movement or the movement without the record -- and the
    operator is the only thing holding the halves together.

    But the broker's balance arrives on every heartbeat, and `reconcile`
    already computes `book - balance` to the cent. **It has been working out
    the answer and phrasing it as an accusation**: `hedge_ledger_drift` says
    "the books are off by 571.14" where it could say "571.14 left the float
    and is not recorded -- shall I write it down?".

    That difference removes a whole class of error at once. The amount is
    MEASURED rather than typed; the direction comes from which way the
    balance moved rather than from which button was pressed; and a second,
    duplicate record cannot be offered because there is no second balance
    step behind it. On 4 Nov a funding of 571.14 was recorded that was never
    meant -- the right amount, through the wrong button -- and the books
    agreed afterwards because an operator undid it by hand.

    **IT OFFERS. IT NEVER BOOKS.** A swap, a broker correction, a bonus or a
    pair whose P&L went unmeasured all move the balance too, and the ledger
    must not invent a story for them. What this returns is a suggestion with
    its working shown; `hedge_movement` still does the writing, through the
    same path and the same audit row as a typed one.

    Returns None when the books agree, when the drift is too young to trust,
    or when there is nothing to compare.
    """
    r = reconcile(conn, hedge_account_id)
    if not r.get("checked") or r.get("agrees"):
        return None
    hid = int(r["hedge_account_id"])

    # **AGE, TAKEN FROM THE ALERT'S OWN ROW.** The race this has to survive is
    # already documented in `_check_reconciliation`: the ledger moves when
    # HEDGE_CLOSED is ingested and the balance when the agent next reports,
    # seconds apart. Rather than keep a second clock, this reads how long the
    # drift alert has been standing -- it is raised on the balance's arrival,
    # so if it is still open a minute later the ledger has had every chance to
    # catch up and has not.
    row = conn.execute(
        "SELECT raised_at FROM alert WHERE dedupe_key=? AND cleared_at IS NULL",
        (f"hedge_ledger_drift:{hid}",)).fetchone()
    if row is None:
        return None
    try:
        age = (datetime.fromisoformat(now())
               - datetime.fromisoformat(str(row["raised_at"]))).total_seconds()
    except (ValueError, TypeError):
        return None
    if age < DRIFT_SETTLES_SECONDS:
        return None

    # **WHICH WAY.** `drift` is `balance - book` -- the BROKER first; see
    # `_hedge_account_row`. So a NEGATIVE drift means the broker holds less
    # than this host thinks, which is money that LEFT without a record: a
    # withdrawal. Positive means money ARRIVED: a funding. Recording either
    # brings the book to the balance, which is the whole of the arithmetic
    # and is asserted below.
    #
    # Worth stating in full because getting it backwards costs nothing at
    # the time and produces a confidently-worded suggestion to book a
    # transfer in the wrong direction -- which is the exact fault this whole
    # function exists to remove. Suite 36b asserts both signs.
    drift = float(r["drift"])
    amount = round(abs(drift), 2)
    kind = "hedge_withdrawal" if drift < 0 else "hedge_funding"

    # **THE OTHER THING A DRIFT CAN MEAN, AND IT IS THE COMMON ONE HERE.**
    #
    # A difference between the book and the broker has TWO causes and they
    # produce identical arithmetic:
    #
    #   the money moved and nobody wrote it down     -> write it down
    #   it was written down and the money has not    -> go and move it
    #
    # 4 Nov: a withdrawal of 562.36 was recorded on the Hedge tab and the
    # transfer at Exness had not been made yet. The book went to 3,000.00,
    # the broker still held 3,562.36, and this function read the resulting
    # +562.36 as money ARRIVING and offered to record a funding -- which
    # would have booked a deposit that never happened on top of a withdrawal
    # that never happened, leaving the books agreeing with the broker by
    # accident and 562.36 of pure fiction in the ledger.
    #
    # The two are told apart by the LAST movement on the account. Recording
    # a withdrawal that has not landed moves the book DOWN and leaves the
    # balance, so the drift goes positive by exactly that amount; a funding
    # that has not landed does the mirror. So a most-recent row whose size
    # matches the drift and whose direction explains it is not a transfer to
    # record -- it is one to go and make.
    #
    # Only the most recent row, and only to the cent. An older movement of a
    # coincidentally equal size is not evidence, and this is the direction
    # in which a wrong guess invents money.
    last = conn.execute(
        "SELECT kind, amount, at_ts, note FROM cash_flow "
        " WHERE hedge_account_id=? AND kind IN ('hedge_funding',"
        "       'hedge_withdrawal') ORDER BY at_ts DESC, flow_id DESC LIMIT 1",
        (hid,)).fetchone()
    #
    # **AND THE BOOKS MUST NOT HAVE AGREED SINCE.** Size and direction alone
    # are not enough, because a movement that LANDED leaves exactly the same
    # evidence once a second, opposite one of the same size follows it:
    # withdraw 562.36 (it lands, the books agree), then 562.36 arrives from
    # somewhere else, and the last row is still a withdrawal of 562.36 against
    # a positive drift. Reading that as unlanded would tell the operator to go
    # and make a transfer that was made days ago, and would hide a real
    # deposit while it did so. Suite 36b builds exactly that sequence.
    #
    # What settles it is whether the books and the broker ever agreed after
    # that row was written: `hedge_ledger_drift` is cleared the moment they do
    # (see `_check_reconciliation`), so a clear stamped after the movement is
    # proof it landed, and the drift standing now is a different one.
    unlanded = None
    if last is not None and abs(abs(float(last["amount"])) - amount) < 0.005:
        agreed = conn.execute(
            "SELECT 1 FROM alert WHERE dedupe_key=? AND cleared_at IS NOT NULL"
            "   AND cleared_at >= ? LIMIT 1",
            (f"hedge_ledger_drift:{hid}", last["at_ts"])).fetchone()
        if agreed is None:
            if drift > 0 and last["kind"] == "hedge_withdrawal":
                unlanded = "hedge_withdrawal"
            elif drift < 0 and last["kind"] == "hedge_funding":
                unlanded = "hedge_funding"
    pol = hedger.policy(conn)
    target = float(pol.get("hedge_float_target") or 0.0)
    after = round(float(r["broker_balance"]), 2)
    if unlanded is not None:
        out_ = (unlanded == "hedge_withdrawal")
        return {
            "hedge_account_id": hid, "label": r["label"],
            # **NOT A THING TO RECORD. A thing to go and do.** The dashboard
            # must not offer a button for this: no button here moves money
            # at Exness, and one that looked as though it did would be the
            # worst control on the page.
            "action": "settle_at_broker",
            "kind": unlanded,
            "direction": "out of the float" if out_ else "into the float",
            "amount": amount,
            "book": r["book"], "broker_balance": r["broker_balance"],
            "drift": drift, "tolerance": r["tolerance"],
            "recorded_at": last["at_ts"],
            "note": last["note"],
            "standing_for_seconds": int(age),
            "as_of": r["as_of"],
        }

    return {
        "hedge_account_id": hid, "label": r["label"],
        "action": "record",
        "kind": kind,
        "direction": "out of the float" if drift < 0 else "into the float",
        "amount": amount,
        "book": r["book"], "broker_balance": r["broker_balance"],
        "drift": drift, "tolerance": r["tolerance"],
        "book_after": after,
        # So the card can say "and that puts it back on the float you keep",
        # which is the sentence that makes a wrong suggestion obvious.
        "float_target": target or None,
        "lands_on_target": bool(target) and abs(after - target) < 0.01,
        "standing_for_seconds": int(age),
        "as_of": r["as_of"],
        "note": "measured from the broker's own balance, not typed. Nothing "
                "is written until you say so.",
    }


def _learned_point_divisor(conn: sqlite3.Connection, symbol: str | None,
                           hedge_account_id: int | None) -> float | None:
    """How many points the hedge broker puts in one unit of price, MEASURED.

    **A DIVISOR LEARNED FROM THE AGENT'S OWN FIGURES IS NOT THE GUESS THIS
    FUNCTION THREW OUT.** The guess was a constant 100 written here because
    gold "usually" quotes to two decimals -- a bet on a broker pairing
    nobody had chosen, and wrong by 10x on the pairing that turned up. This
    is arithmetic on pairs where the agent reported BOTH entry prices and
    its own basis: `basis / |prop_entry - hedge_entry|` is the broker's
    points-per-price-unit, read off the symbol spec the broker published,
    just arriving here by division instead of by message.

    Measured on this box 1 Dec 2026: prop 293291957 gave 350.0 / 0.35 and
    prop 294839030 gave 564.0 / 0.564 -- both exactly 1000, i.e. the
    0.001 point of Exness's 3-decimal raw gold. Two independent fills,
    eleven days apart, agreeing to the digit.

    Three guards, because a divisor that is wrong is the 10x fault again:

    * **Per symbol AND per hedge account.** A point is a property of one
      broker's one symbol. Learning it across a float that later carries a
      second broker would average two different units into a third that is
      neither.
    * **Snapped to a power of ten, and every sample must land on the same
      one.** A point is 10^-n by construction, so a sample landing on 1000
      and another on 100 is not a noisy measurement to be averaged, it is
      two units in one place -- and the honest answer there is None.
    * **Zero-difference pairs are excluded**, since 0/0 says nothing. They
      need no divisor anyway; the branch above them already handles it.
    """
    if not symbol:
        return None
    rows = conn.execute(
        """SELECT basis_points, ABS(prop_entry - hedge_entry) AS diff
             FROM hedge_position
            WHERE symbol = ? AND basis_points IS NOT NULL
              AND prop_entry IS NOT NULL AND hedge_entry IS NOT NULL
              AND ABS(prop_entry - hedge_entry) > 1e-9
              AND (? IS NULL OR hedge_account_id = ?)""",
        (symbol, hedge_account_id, hedge_account_id)).fetchall()
    snapped = set()
    for r in rows:
        try:
            raw = float(r["basis_points"]) / float(r["diff"])
        except (TypeError, ZeroDivisionError):
            continue
        if raw <= 0:
            continue
        # The nearest power of ten, in log space, so 999.8 and 1000.2 are
        # the same reading rather than two.
        snapped.add(round(math.log10(raw)))
    if len(snapped) != 1:
        return None
    return float(10 ** snapped.pop())


def _recompute_basis(conn: sqlite3.Connection, ticket: int,
                     reported: float | None = None,
                     account_id: int | None = None) -> None:
    """Entry basis in points, once both legs have a price.

    The one number that says whether the hedge is working -- and the one that
    was being computed twice, in two different units.

    `reported` is the agent's own figure, in the hedge broker's points, taken
    from the symbol spec that broker actually published. **It wins.** This
    function used to multiply the price difference by a hardcoded 100 with the
    comment "Gold's point is 0.01", which is true of a 2-decimal quote and false
    of the 3-decimal raw symbol being traded: the first live fill was 316 points
    to the agent and 31.6 here.

    **WHAT READS THIS COLUMN, EXACTLY.** The alert threshold
    (`basis_alert_points`) and the Phase 0 exit gate (`basis_ready_points`) --
    and nothing else. `lambda_basis` does NOT, despite three comments in this
    file having said so: it is a ratio, and `observe_trade` is handed price
    units on both sides so the halves cannot drift apart. K and the friction
    allowance were never affected.

    The fallback stays for an older agent that sends no basis, but it is a
    guess and is only reached when there is nothing better.
    """
    # Scoped since v47, and resolved here only when the caller had nothing
    # to pass -- every call site inside `_apply_event` does.
    if account_id is None:
        account_id = _pair_account(conn, ticket)
    if account_id is None:
        return
    row = conn.execute("""SELECT prop_entry, hedge_entry, symbol, basis_points,
                                 hedge_account_id
                           FROM hedge_position
                          WHERE prop_ticket=? AND account_id IS ?""",
                       (ticket, account_id)).fetchone()
    if not row or not row["prop_entry"] or not row["hedge_entry"]:
        return
    if reported is not None:
        basis = abs(float(reported))
    elif abs(row["prop_entry"] - row["hedge_entry"]) < 1e-12:
        # **ZERO IS THE ONE BASIS THAT NEEDS NO UNIT.** Identical prices are
        # zero points apart whatever a point is, so this costs no assumption
        # -- and it is the DESIGNED happy path, not an edge case: a mirrored
        # pending rests at the prop order's own price, which is the whole
        # reason a pending is mirrored as a pending (plan 6.2). Entry basis is
        # zero there by construction rather than by luck.
        #
        # Without this branch the refusal below fired on exactly that case:
        # the column went NULL and `basis_unmeasured` was raised on a pair
        # that had paired perfectly. Caught by `factorycheck` 22i.
        basis = 0.0
    else:
        # **THE GUESS IS GONE. A NUMBER IN AN UNKNOWN UNIT IS WORSE THAN NO
        # NUMBER.**
        #
        # This was `abs(prop_entry - hedge_entry) * 100.0`, with the comment
        # "Gold's point is 0.01". That is true of a 2-decimal quote and false
        # of the 3-decimal symbol being hedged, and it put this column out by
        # 10x -- the column the alert threshold and the Phase 0 exit gate are
        # compared against, and nothing else. `lambda_basis` is a RATIO fed
        # price units on both sides at the HEDGE_CLOSED call site and never
        # reads this column, so K and the friction allowance were untouched.
        # Three comments in this file used to claim otherwise. The gate would
        # still have been passed on a figure that meant nothing, which is bad
        # enough without the embellishment.
        #
        # There is no constant that fixes it, because the right divisor is the
        # HEDGE broker's point and this host has no connection to that broker.
        # It is 0.001 on Exness raw today. The live prop account is an Exness
        # standard account -- a rehearsal -- and the real prop side will be a
        # firm quoting gold to two or three decimals depending on which firm.
        # Any constant here is a bet on a broker pairing nobody has chosen
        # yet.
        #
        # The agent measures it off the symbol spec that broker published and
        # sends it on HEDGE_PLACED. That is the only correct source, so the
        # absence of it is reported rather than papered over: the column stays
        # NULL, which every reader already treats as "not measured", and an
        # alert names the cause. An agent old enough not to send the figure is
        # old enough to be worth restarting.
        #
        # **UNLESS THE COLUMN ALREADY HOLDS ONE, which is the ordinary case and
        # raised a false alert on the live box within minutes of shipping.**
        # Three call sites reach this function and only HEDGE_PLACED carries a
        # measurement; `PROP_MODIFIED` has none to carry, by nature -- it is a
        # bracket change. So a pair measured perfectly well at placement got
        # the alert the moment its stop moved: prop 2153560067, basis 693.0
        # already stored and correct, |3917.79 - 3918.483| = 0.693.
        #
        # The question this alert asks is "we have both prices and NEVER got a
        # measurement", not "this particular call had nothing to add". Same
        # fault as the first `hedge_unbracketed`, which measured this host's
        # own column instead of asking whether there was anything to mirror.
        # **ASK WHAT THIS BROKER'S POINT HAS ALREADY BEEN MEASURED AS.**
        # The paragraphs above are right that this host cannot DERIVE the
        # divisor -- it holds no connection to the hedge broker. They are
        # wrong that it cannot KNOW it: every pair the agent did report
        # carries the answer, and the agent reporting it once is the same
        # evidence as the agent reporting it now.
        #
        # It matters more than it sounds. Measured on this box 1 Dec 2026,
        # seven pairs had ever filled and all seven carried both entry
        # prices -- and only TWO carried a basis, so the gate's sample was
        # 2 of 20. Worse, those two happened to be the loosest fills on
        # record (350 and 564 points against 4, 124, 174, 199, 263 for the
        # five it could not read), so the median the Phase 0 gate measured
        # was 564 when the true median of the same population is 199. The gate
        # was not reading a loose market, it was reading the two worst
        # fills because they were the only ones it could see.
        #
        # The alert below still stands when this fails, and -- as the zero
        # branch does -- a derived figure never CLEARS the standing alert:
        # only the agent's own measurement proves the agent is reporting.
        derived = _learned_point_divisor(conn, row["symbol"],
                                         row["hedge_account_id"])
        if derived and row["basis_points"] is None:
            conn.execute(
                "UPDATE hedge_position SET basis_points=? "
                " WHERE prop_ticket=? AND account_id IS ?",
                (round(abs(row["prop_entry"] - row["hedge_entry"]) * derived, 1),
                 ticket, account_id))
            # **AND IT FALLS THROUGH TO THE ALERT.** Deriving the number
            # answers "is this pair measurable"; the alert below asks a
            # different question -- "is the AGENT reporting" -- and the
            # answer to that is still no. Returning here would have filled
            # the column and silenced the one line telling the operator to
            # restart the agent, which is how a workaround becomes the
            # permanent state. The agent's own figure is still the only
            # thing that CLEARS it.

        if row["basis_points"] is not None:
            # **AND CLEAR IT, or it outlives its condition.** The guard above
            # stops a NEW raise, and that is not the same as taking down the
            # one already there: a pair whose basis was measured at placement
            # and whose stop then moved got the alert, and the pair is closed
            # now, so no further event will ever reach this function to clear
            # it. It would sit open for ever against a figure that is correct.
            # Observed on prop 2153560067 -- basis 693.0, right all along.
            safety.clear_alert(conn, _akey(conn, f"basis_unmeasured:{ticket}", account_id))
            return
        # **ONE ALERT, ABOUT THE AGENT -- NOT ONE PER TICKET.**
        #
        # The condition is "the hedge agent is not sending a basis", which is
        # a property of the AGENT and is the same fact however many pairs it
        # happens to. Keyed per ticket it had two faults, and the live box
        # showed both inside two days:
        #
        #   * **It could never clear.** The pair closes, no further event
        #     ever reaches this function, and the row sits open for ever
        #     against a measurement that is now impossible by definition.
        #     Six of them were standing on 4 Nov, every one about a closed
        #     pair nobody can do anything about. This repository's own rule
        #     is that an alert does not outlive its condition, and a
        #     condition that is permanently true is not an alert, it is
        #     history.
        #   * **It said the same thing six times.** The fix is one restart,
        #     whether it happened to one pair or fifty.
        #
        # Standing and self-clearing: the next pair that arrives WITH the
        # agent's own figure takes it down, which is exactly the event that
        # means the restart worked. The window on this box was 2 Nov 12:30
        # to 3 Nov 16:49 -- after the host stopped guessing the unit and
        # before the agent that reports it was restarted -- and it closed by
        # itself when the new agent's first fill landed.
        pair_sym = row["symbol"] or "?"
        gap = conn.execute(
            "SELECT COUNT(*) n, MIN(opened_at) since FROM hedge_position "
            " WHERE basis_points IS NULL AND prop_entry IS NOT NULL "
            "   AND hedge_entry IS NOT NULL").fetchone()
        n = int(gap["n"] or 0) or 1
        safety.raise_alert(
            conn, "basis_unmeasured", "warn",
            f"the hedge agent is not reporting an entry basis: "
            f"{n} pair(s) since {str(gap['since'] or '')[:16]} have both "
            f"entry prices and no measurement, the latest being prop ticket "
            f"{ticket} ({pair_sym}). This host cannot derive it -- the "
            f"divisor is the HEDGE broker's point and only the agent can "
            f"read it. Restart the hedge agent; the next measured fill "
            f"clears this.",
            "basis_unmeasured",
            detail={"latest_ticket": ticket, "unmeasured_pairs": n,
                    "since": gap["since"],
                    "prop_entry": row["prop_entry"],
                    "hedge_entry": row["hedge_entry"],
                    "price_difference": abs(row["prop_entry"]
                                            - row["hedge_entry"]),
                    "note": "a basis in an unknown unit is worse than no "
                            "basis: it was 10x wrong for the life of the "
                            "ledger and every threshold read it"})
        return
    conn.execute("UPDATE hedge_position SET basis_points=? "
                 " WHERE prop_ticket=? AND account_id IS ?",
                 (basis, ticket, account_id))
    safety.clear_alert(conn, _akey(conn, f"basis_unmeasured:{ticket}", account_id))   # pre-v35 keys
    if reported is not None:
        # **ONLY THE AGENT'S OWN FIGURE CLEARS THE STANDING ALERT.** The
        # zero-difference branch above also stores a basis, and it is
        # correct -- identical prices are zero points apart whatever a point
        # is -- but it is arithmetic done HERE and says nothing about
        # whether the agent is reporting. Clearing on it would take the
        # alert down on the strength of a mirrored pending while the agent
        # that cannot measure anything is still the one running.
        safety.clear_alert(conn, "basis_unmeasured")
    threshold = float(hedger.policy(conn)["basis_alert_points"])
    if basis > threshold:
        safety.raise_alert(
            # 'warn', not 'warning'. `alert.severity` carries
            # CHECK (severity IN ('info','warn','critical')), so this line
            # raised IntegrityError -- and because _apply_event was outside
            # ingest's try/except, that exception came out of the whole POST.
            # Every event behind it in the batch, and every batch after it,
            # would have been refused. It has never fired only because
            # `basis_alert_points` is 400 on this box while the observed basis
            # is 16: tightening the threshold to the 30 the dashboard calls
            # "the number that decides everything" would have wedged the
            # ledger on the first loose fill.
            conn, "hedge_basis", "warn",
            f"entry basis {basis:.0f} pts on prop ticket {ticket}",
            _akey(conn, f"hedge_basis:{ticket}", account_id),
            detail={"basis_points": basis, "threshold": threshold,
                    "note": "the hedge is loose and that cost is real"})


def outbound(conn: sqlite3.Connection, *, since: str, for_role: str) -> dict:
    """Events the asking role has not collected. Cursor is the factory_event id.

    The `http` bus's second hop: the prop role posts, the hedge role polls. With
    the `direct` bus the hedge role gets them in one hop and this is the catch-up
    path after an outage.
    """
    want = (["HEDGE_PLACED", "HEDGE_CLOSED", "HEDGE_REFUSED"]
            if for_role == "prop" else
            ["PROP_ORDER_PLACED", "PROP_ORDER_FILLED", "PROP_ORDER_CANCELLED",
             "PROP_MODIFIED", "PROP_CLOSED", "PROP_SNAPSHOT",
             "PROP_ACCOUNT_DISABLED",
             # Server -> hedge role. The operator's click on a held pair.
             "HEDGE_CONFIRMED",
             # **AND THE RECALL, which was written and never delivered.**
             # `close_hedge` has written `HEDGE_CLOSE_REQUESTED` since the
             # ✕ on Live pairs was built, and this list -- the only thing
             # that hands an event to the hedge role -- never carried it.
             # So the button wrote a row, audited it, reported success and
             # the mirror stayed in the market. `settle_open_mirrors` uses
             # the same event, so a blown lineage's cover would have been
             # recalled on paper only.
             #
             # It is the one case where "the control host holds no
             # terminal, so this is a request rather than a result" hid
             # the fault: a request that is never collected looks exactly
             # like one still in flight.
             "HEDGE_CLOSE_REQUESTED"])
    q = ",".join("?" * len(want))
    rows = conn.execute(
        f"SELECT event_id, payload FROM factory_event "
        f"WHERE event_id > ? AND kind IN ({q}) ORDER BY event_id LIMIT 500",
        (int(since or 0), *want)).fetchall()
    # **`latest` IS THIS HOST'S HIGH-WATER MARK, and `cursor` is not.**
    # With no rows the cursor echoes `since` straight back, so a caller
    # carrying a cursor from a DIFFERENT control host -- one state
    # directory serves every host an agent is pointed at -- cannot tell
    # "nothing new" from "I am asking about a ledger that is not yours".
    # Measured: a hedge asked this host for events after 265579 when its
    # newest was 3168, was served an empty list on every poll, and sat
    # there reporting online, linked and healthy while a prop order went
    # unhedged. The agent compares against this and restarts at 0.
    latest = conn.execute(
        "SELECT COALESCE(MAX(event_id), 0) FROM factory_event").fetchone()[0]
    return {"events": [json.loads(r["payload"]) for r in rows],
            "cursor": rows[-1]["event_id"] if rows else int(since or 0),
            "latest": int(latest)}


def heartbeat(conn: sqlite3.Connection, body: dict, *, node_id: str) -> dict:
    # **HOW FAR THIS AGENT'S CLOCK IS FROM THIS HOST'S.** Measured here, where
    # both stamps exist, and stored in the agent's own facts so the preflight
    # can compare the two agents with each other -- which is the comparison
    # that matters: `PairGuard._snapshot_covers` weighs a timestamp from the
    # PROP host against one from the HEDGE host, and neither of them against
    # this one. See `CLOCK_SKEW_WARN_MS`.
    #
    # It is recorded rather than acted on. A clock is not something a control
    # plane should be adjusting, and the guard's own reasoning is deliberately
    # conservative about missing information already.
    body = dict(body)
    try:
        said = body.get("at")
        if said:
            body["clock_skew_ms"] = round(
                (datetime.fromisoformat(now())
                 - datetime.fromisoformat(str(said).replace("Z", "+00:00")
                                          ).replace(tzinfo=None)
                 ).total_seconds() * 1000.0, 1)
    except (ValueError, TypeError):
        pass
    conn.execute("""
        INSERT INTO factory_heartbeat (node_id, role, lineage_id, session_alive,
            execute, poll_interval_ms, outbox_unsent, last_ping, facts)
        VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(node_id) DO UPDATE SET
            role=excluded.role, lineage_id=excluded.lineage_id,
            session_alive=excluded.session_alive, execute=excluded.execute,
            poll_interval_ms=excluded.poll_interval_ms,
            outbox_unsent=excluded.outbox_unsent, last_ping=excluded.last_ping,
            facts=excluded.facts
    """, (node_id, body.get("role") or "?", body.get("lineage_id"),
          int(bool(body.get("session_alive"))), int(bool(body.get("execute"))),
          body.get("poll_interval_ms"), body.get("outbox_unsent"), now(),
          json.dumps(body)))
    if (body.get("role") or "") == "hedge":
        _discover_hedge_account(conn, node_id, body)
    else:
        _adopt_prop_login(conn, node_id, body)
    _record_equity(conn, node_id, body)
    return {"ok": True}


#: What the add-account form writes when the login is not known yet.
#: Recognised rather than guessed at: a value that merely LOOKS unset is
#: not the same as one this system wrote to mean "unset".
_PLACEHOLDER_LOGIN = "pending-"


def _login_is_unset(value) -> bool:
    s = str(value or "").strip()
    return (not s) or s.lower().startswith(_PLACEHOLDER_LOGIN)


def match_lineage(conn: sqlite3.Connection, body: dict) -> dict:
    """Which open challenge the terminal logged into `login` belongs to.

    **THE QUESTION AN AGENT WAS ANSWERING FOR ITSELF, WITHOUT THE FACTS.**
    It knows its own login and nothing about the accounts; this host knows
    every account's. So the agent followed "whatever is open" or a number
    somebody typed -- and a number typed for a challenge that does not
    exist fell back to whichever one did.

    Read-only. The order is evidence first: a login on file beats the
    number the operator picked, which beats there being only one candidate.
    """
    login = str(body.get("login") or "").strip()
    node = str(body.get("node_id") or "").strip()
    want = str(body.get("lineage_id") or "").strip()
    want = want if want.isdigit() else ""
    rows = {int(r["account_id"]): r for r in conn.execute(
        "SELECT account_id, label, phase, broker_login, closed_at, close_reason "
        "  FROM prop_account").fetchall()}
    open_ids = hedger.open_lineages(conn)

    def opt(i):
        r = rows[i]
        return {"account_id": i, "label": r["label"], "phase": r["phase"],
                "login": "" if _login_is_unset(r["broker_login"])
                         else str(r["broker_login"])}

    options = [opt(i) for i in open_ids]

    def hit(i, how, state="ok", note=""):
        return {"account_id": i, "how": how, "state": state, "reason": note,
                "options": options}

    # `mute` tells an agent whether to go on REPORTING with no lineage. Its
    # events would be filed under whatever is open, which is another
    # account's ledger. "always": proof it is not ours. "new": only an agent
    # that has matched nothing yet -- one already running keeps reporting
    # under what it had, or its open pairs would go unwatched.
    def miss(reason, mute="new", ended=None):
        return {"account_id": None, "how": "", "state": "bad",
                "reason": reason, "options": options, "mute": mute,
                "ended_account": ended}

    mine = [o["account_id"] for o in options if login and o["login"] == login]
    if want and int(want) in mine:
        return hit(int(want), "login")
    if len(mine) == 1:
        return hit(mine[0], "login", "warn" if want else "ok",
                   f"lineage {want} is set here, but login {login} is on file "
                   f"as lineage {mine[0]}, so that one is used" if want else "")
    if len(mine) > 1:
        return miss(f"login {login} is on file for lineages "
                    f"{', '.join(map(str, mine))} -- pick one")

    # An account that is closed, or one the factory no longer hedges. Its
    # late closes are still its own, so the id goes back to stamp them.
    other = [i for i, r in rows.items() if i not in open_ids and login
             and str(r["broker_login"] or "") == login]
    if other and not (want and int(want) in open_ids
                      and not opt(int(want))["login"]):
        return miss(f"login {login} is account {max(other)}, which is no "
                    f"longer an open challenge", mute="", ended=max(other))
    if not open_ids:
        return miss("no challenge is open on this control host")

    def rivals():
        """Another prop terminal, live, whose login nobody claims either."""
        n = 0
        for h in conn.execute("SELECT node_id, facts, last_ping FROM "
                              "factory_heartbeat WHERE role='prop' AND "
                              "node_id<>?", (node,)).fetchall():
            age = _age(h["last_ping"])
            if age is None or age >= 120:
                continue
            try:
                said = str(json.loads(h["facts"] or "{}").get(
                    "broker_login") or "")
            except (ValueError, TypeError):
                continue
            if said != login and _reports_unclaimed_login(conn, h):
                n += 1
        return n

    def taken_live(i):
        """Is the login on file for `i` being reported by ANOTHER agent now?

        A login that differs from ours is not proof by itself: the firm
        issues a new one on a pass and the old one stays on file until it is
        edited. A second terminal reporting it this minute is proof.
        """
        theirs = str(rows[i]["broker_login"] or "")
        for h in conn.execute("SELECT node_id, facts, last_ping FROM "
                              "factory_heartbeat WHERE role='prop' AND "
                              "node_id<>?", (node,)).fetchall():
            try:
                said = str(json.loads(h["facts"] or "{}").get(
                    "broker_login") or "")
            except (ValueError, TypeError):
                continue
            age = _age(h["last_ping"])
            if said == theirs and age is not None and age < 120:
                return True
        return False

    def candidate(i, how):
        theirs = opt(i)["login"]
        if not theirs or not login:
            if how != "picked" and rivals():
                return miss(f"lineage {i} has no login on file and more than "
                            f"one terminal could be it -- pick this "
                            f"account's lineage, once")
            return hit(i, how)
        if taken_live(i):
            return miss(f"lineage {i} is login {theirs}, running on another "
                        f"terminal. Login {login} has no open challenge of "
                        f"its own", mute="always")
        return hit(i, how, "warn",
                   f"lineage {i} has login {theirs} on file and this terminal "
                   f"is on {login}. If the firm issued a new login, record it "
                   f"on the Factory page")

    if want and int(want) in open_ids:
        return candidate(int(want), "picked")
    if want and int(want) not in rows:
        return miss(f"lineage {want} does not exist on this control host -- "
                    f"open the challenge there, or set this to auto")
    # Auto, or a pick that has since ended.
    if len(open_ids) == 1:
        return candidate(open_ids[0], "only one open")
    return miss(f"{len(open_ids)} challenges are open and none has login "
                f"{login or '(unknown)'} on file -- pick this account's "
                f"lineage, once")


def _reports_unclaimed_login(conn: sqlite3.Connection, row) -> bool:
    """Is this heartbeat row a prop node whose login no account claims?

    Used only to count RIVALS for an unpinned adoption, so a row that
    will not parse counts as a rival: an unreadable candidate is still a
    reason not to be certain.
    """
    try:
        login = str(json.loads(row["facts"] or "{}").get("broker_login") or "")
    except (ValueError, TypeError):
        return True
    if not login.strip():
        return False
    return conn.execute("SELECT 1 FROM prop_account WHERE broker_login=?",
                        (login.strip(),)).fetchone() is None


def _adopt_prop_login(conn: sqlite3.Connection, node_id: str,
                      body: dict) -> None:
    """Record the broker login a prop terminal is actually on.

    **THE AGENT KNOWS IT, SO NOBODY SHOULD BE RETYPING IT.** Asking the
    operator to copy a login into the add-account form is a step that can
    be skipped, mistyped, or left as `pending-1` -- and that placeholder
    is exactly what let one account's balance be written onto another's
    row, because with no login on file the server had to fall back to the
    lineage an agent CLAIMED. The fix for that made the login
    load-bearing; this makes it arrive by itself.

    **THE SAFE RULE IS THE WHOLE POINT, because adopting the wrong one
    recreates the bug it exists to prevent.** Three conditions, all
    required:

    * **the agent is PINNED to a lineage.** The pin is the operator
      saying "this terminal is that account" -- the one statement of
      intent available here. `auto` means "follow whatever is open",
      which is precisely the guess that caused the corruption, so an
      unpinned agent adopts nothing.
    * **the account's login is unset or still the placeholder.** A real
      login already on file is never overwritten: a terminal relogged
      onto a different account must raise a conflict, not silently
      re-point the books.
    * **no other account already claims that login.** Two accounts on
      one login is the same collision from the other direction.

    Anything else is reported and left alone. Every adoption is audited
    with the value it wrote, because this is the field the money is
    attributed by.
    """
    login = str(body.get("broker_login") or "").strip()
    if not login:
        return                                   # nothing to adopt

    # Already on file somewhere? Then there is nothing to do, and saying
    # so here keeps the two rules below from re-deciding it.
    held = conn.execute(
        "SELECT account_id, broker_server FROM prop_account "
        " WHERE broker_login=? AND closed_at IS NULL", (login,)).fetchone()
    if held is not None:
        safety.clear_alert(conn, f"node_login_unknown:{node_id}")
        # The login now belongs to the account this terminal is pinned to
        # (or it is not pinned at all): whatever disagreed has been fixed.
        pin = str(body.get("lineage_id") or "").strip()
        if not pin.isdigit() or int(pin) == int(held["account_id"]):
            safety.clear_alert(conn, f"node_login_conflict:{node_id}")
        # The terminal knows how its server is spelt; nobody has to.
        told = str(body.get("broker_server") or "").strip()
        have = str(held["broker_server"] or "")
        # Only the spacing or the case: the typo that logged a live account
        # out twice, and never a genuinely different server.
        typo = have != told and ("".join(have.split()).casefold()
                                 == "".join(told.split()).casefold())
        if told and (have in ("", "pending") or typo):
            _release_login(conn, login, told)
            conn.execute("UPDATE prop_account SET broker_server=?, updated_at=?"
                         " WHERE account_id=?",
                         (told, now(), held["account_id"]))
        return
    # A finished account's terminal, still running: its own, and not a
    # candidate for whatever was bought next. Pinning it says otherwise.
    if not str(body.get("lineage_id") or "").strip().isdigit() and conn.execute(
            "SELECT 1 FROM prop_account WHERE broker_login=?",
            (login,)).fetchone():
        safety.clear_alert(conn, f"node_login_unknown:{node_id}")
        return

    want = str(body.get("lineage_id") or "").strip()

    # **AND WHEN THE AGENT IS NOT PINNED, UNIQUENESS CAN STAND IN FOR
    # INTENT -- but only when it is genuinely unique.** `auto` states
    # nothing, so there is no operator intent to read; what there can be
    # instead is an absence of alternatives. One prop node reporting a
    # login nobody claims, and exactly one account still on a
    # placeholder, is a pairing with no second candidate, so adopting it
    # is not a guess.
    #
    # Two of either makes it a coin toss, and a coin toss here is the
    # 2 Dec corruption with a friendlier name: it is refused, named, and
    # left for the operator, who can settle it in one click by pinning
    # the agent's lineage.
    if not want.isdigit():
        unclaimed = [r for r in conn.execute(
            "SELECT account_id, broker_login FROM prop_account "
            " WHERE closed_at IS NULL").fetchall()
            if _login_is_unset(r["broker_login"])]
        others = [r["node_id"] for r in conn.execute(
            "SELECT node_id, facts FROM factory_heartbeat "
            " WHERE role <> 'hedge' AND node_id <> ?", (node_id,)).fetchall()
            if _reports_unclaimed_login(conn, r)]
        if len(unclaimed) == 1 and not others:
            want = str(unclaimed[0]["account_id"])
        else:
            safety.raise_alert(
                conn, "node_login_unknown", "warn",
                f"{node_id} reports broker login {login}, which no account "
                f"claims, and the agent is not pinned to a lineage so this "
                f"host cannot tell which account it is "
                f"({len(unclaimed)} account(s) still on a placeholder, "
                f"{len(others)} other node(s) in the same position). Pin the "
                f"lineage in the Funding Factory window and it records "
                f"itself.",
                f"node_login_unknown:{node_id}")
            return

    acct = conn.execute(
        "SELECT account_id, broker_login FROM prop_account WHERE account_id=?",
        (int(want),)).fetchone()
    if acct is None:
        return

    if not _login_is_unset(acct["broker_login"]):
        if str(acct["broker_login"]).strip() == login:
            # The two agree now -- whoever was wrong has been corrected, so
            # the conflict is over. It used to stand until the account closed.
            safety.clear_alert(conn, f"node_login_conflict:{node_id}")
        if str(acct["broker_login"]).strip() != login:
            safety.raise_alert(
                conn, "node_login_conflict", "warn",
                f"{node_id} is pinned to account {want} and reports broker "
                f"login {login}, but that account is on file as "
                f"{acct['broker_login']}. One of the two is wrong and this "
                f"host will not guess: the login is what every trade is "
                f"attributed by. Fix it with the pencil on the fleet row.",
                f"node_login_conflict:{node_id}", account_id=int(want))
        return

    taken = conn.execute(
        "SELECT account_id FROM prop_account WHERE broker_login=? "
        "  AND account_id<>? AND closed_at IS NULL",
        (login, int(want))).fetchone()
    if taken is not None:
        safety.raise_alert(
            conn, "node_login_conflict", "warn",
            f"{node_id} is pinned to account {want} and reports broker login "
            f"{login}, which account {taken['account_id']} already claims. "
            f"Two accounts on one login is how one account's balance lands "
            f"on another's row.",
            f"node_login_conflict:{node_id}", account_id=int(want))
        return

    conn.execute("UPDATE prop_account SET broker_login=?, updated_at=? "
                 " WHERE account_id=?", (login, now(), int(want)))
    safety.audit(conn, node_id, "factory.adopt_prop_login", "prop_account",
                 str(want), before={"broker_login": acct["broker_login"]},
                 after={"broker_login": login})
    safety.clear_alert(conn, f"node_login_unknown:{node_id}")
    safety.clear_alert(conn, f"node_login_conflict:{node_id}")


def _discover_hedge_account(conn: sqlite3.Connection, node_id: str,
                            body: dict) -> int | None:
    """Register the account the hedge agent is reporting, if it is new.

    NOBODY TYPES AN ACCOUNT IN. The agent already reports the login, the
    balance, the equity, the free margin and the currency on every heartbeat;
    the only thing a human has to assert is where the money came from, which no
    API can know. So a login this registry has not seen becomes a row with
    status 'discovered', and the Hedge tab offers one action against it:
    "funded with $X", prefilled from the first balance read.

    This also turns the failure of 14 Oct into an event. The personal account
    was switched between attempts and nothing anywhere noticed: the chart's
    start line, the reconciliation baseline and the equity series all silently
    moved to a different account. A new login now announces itself.
    """
    login = body.get("broker_login")
    if login in (None, "", 0):
        return None                 # a heartbeat sent before the terminal linked
    login = str(login)
    stamp = now()
    row = conn.execute("SELECT hedge_account_id, status FROM hedge_account "
                       "WHERE broker_login=?", (login,)).fetchone()
    balance, equity = body.get("balance"), body.get("equity")
    if row is not None:
        conn.execute("""UPDATE hedge_account
                           SET balance=COALESCE(?, balance),
                               equity=COALESCE(?, equity),
                               margin_free=COALESCE(?, margin_free),
                               last_seen=?, node_id=?
                         WHERE hedge_account_id=?""",
                     (balance, equity, body.get("margin_free"), stamp, node_id,
                      row["hedge_account_id"]))
        return int(row["hedge_account_id"])

    conn.execute("""INSERT INTO hedge_account (broker_login, currency,
                        funded, balance, equity, margin_free, first_balance,
                        first_seen, last_seen, status, node_id, note)
                    VALUES (?,?,0,?,?,?,?,?,?,'discovered',?,?)""",
                 (login, body.get("currency") or "USD", balance, equity,
                  body.get("margin_free"), balance, stamp, stamp, node_id,
                  "discovered from the hedge agent's heartbeat"))
    new_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    # Only the FIRST one is adopted automatically. A second new login while one
    # is already active is the thing that went wrong in October, so it is
    # reported and left for the operator rather than silently taking over.
    others = conn.execute(
        "SELECT COUNT(*) n FROM hedge_account WHERE status='active'"
    ).fetchone()["n"]
    if not others:
        conn.execute("UPDATE hedge_account SET status='active' "
                     "WHERE hedge_account_id=?", (new_id,))
    safety.raise_alert(
        conn, "hedge_account_new", "info",
        f"new hedge account {login} seen holding "
        f"{float(balance or 0):,.2f}" + ("" if not others else
                                         " while another is still active"),
        f"hedge_account_new:{login}", node_id=node_id,
        detail={"hedge_account_id": new_id, "broker_login": login,
                "first_balance": balance, "adopted": not others,
                "note": "say where its money came from on the Hedge tab and "
                        "the reconciliation can check it against the broker."})
    return new_id


def active_hedge_account(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The account hedges are placed on: the active one, else the newest seen."""
    return conn.execute(
        "SELECT * FROM hedge_account "
        " ORDER BY status='active' DESC, last_seen DESC LIMIT 1").fetchone()


def hedge_accounts(conn: sqlite3.Connection) -> list[dict]:
    """Every account the hedges have ever been placed on, with its books.

    `book` is what this system believes the broker is holding:

        funding - withdrawals - fees paid out of it + realised hedge P&L

    and `balance` is what the broker says. They are the same question asked of
    two different authorities, which is the whole point of keeping the record.
    """
    out = []
    for row in conn.execute("SELECT * FROM hedge_account "
                            " ORDER BY status='active' DESC, first_seen DESC"):
        out.append(_hedge_account_row(conn, row))
    return out


def _hedge_account_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    hid = int(row["hedge_account_id"])
    cash = conn.execute("""
        SELECT COALESCE(SUM(CASE WHEN kind='hedge_funding' THEN -amount END),0) funded,
               COALESCE(SUM(CASE WHEN kind='hedge_withdrawal' THEN amount END),0) withdrawn,
               COALESCE(SUM(CASE WHEN kind IN ('eval_fee','chargeback')
                                 THEN -amount END),0) fees
          FROM cash_flow WHERE hedge_account_id=?""", (hid,)).fetchone()
    pnl = conn.execute("""
        SELECT COALESCE(SUM(realised_pnl - exec_cost),0) net,
               COALESCE(SUM(realised_pnl),0) gross,
               COALESCE(SUM(exec_cost),0) cost,
               COUNT(*) pairs,
               SUM(CASE WHEN state='closed' AND realised_pnl = 0 THEN 1 ELSE 0 END) zeros
          FROM hedge_position
         WHERE hedge_account_id=? AND state='closed'""", (hid,)).fetchone()

    funded = round(float(cash["funded"]), 2)
    withdrawn = round(float(cash["withdrawn"]), 2)
    fees = round(float(cash["fees"]), 2)
    # NO FUNDING ROW YET, so the first balance the agent ever read stands in for
    # the opening deposit. Said out loud rather than assumed: it is whatever the
    # account happened to be holding when the agent first looked, and on
    # 474724154 that reading landed mid-trade and was 32.83 out.
    implied = not funded and row["first_balance"] is not None
    opening = float(row["first_balance"] or 0.0) if implied else funded

    # **COMMISSION IS CHARGED AT THE OPEN AND BOOKED AT THE CLOSE**, and for
    # everything between those two moments the broker's balance is below this
    # ledger by exactly that difference.
    #
    # `pnl` above sums CLOSED pairs only, because a pair's cost is not known
    # until its deals settle. But the money is gone from the account the second
    # the position appears: on 27 Oct the hedge on prop 2129870098 was charged
    # 7.00 at 15:01:00 for a position opened at 15:01:01, and this function
    # reported a 7.00 drift for the three hours it stayed open -- and raised
    # `hedge_ledger_drift` over money that had never gone anywhere. It had been
    # doing this on every open position since the beginning; a 0.33-lot hedge
    # hides inside the tolerance and a 1.00-lot one walks through it.
    #
    # The agent reports what the broker has actually taken (`charged_cost`
    # reads the opening deal), so this is exact rather than an allowance. A
    # heartbeat that does not carry it -- an older agent -- contributes zero,
    # which is the behaviour this had before, so nothing gets worse.
    charged = 0.0
    hb = conn.execute("SELECT facts FROM factory_heartbeat WHERE role='hedge' "
                      "ORDER BY last_ping DESC LIMIT 1").fetchone()
    if hb is not None and hb["facts"]:
        try:
            charged = float(json.loads(hb["facts"]).get("open_cost_charged") or 0.0)
        except Exception:
            charged = 0.0

    book = round(opening - withdrawn - fees + float(pnl["net"]) - charged, 2)
    # A RETIRED ACCOUNT IS CHECKED AGAINST ITS CLOSING BALANCE. `balance` is
    # the last thing the heartbeat said, and an account is normally emptied
    # AFTER the agent has stopped watching it -- so the live reading is from
    # before the money left and the book would report a permanent phantom
    # drift of exactly the amount withdrawn. What the operator states on
    # retiring is the broker figure for a closed account.
    retired = row["closed_at"] is not None and row["closing_balance"] is not None
    balance = (float(row["closing_balance"]) if retired
               else (None if row["balance"] is None else float(row["balance"])))
    drift = None if balance is None else round(balance - book, 2)
    return {
        "hedge_account_id": hid,
        "label": row["label"] or f"login {row['broker_login']}",
        "broker": row["broker"], "broker_login": row["broker_login"],
        "broker_server": row["broker_server"],
        "currency": row["currency"], "status": row["status"],
        "node_id": row["node_id"],
        "funded": funded, "funding_implied": implied,
        "opening": round(opening, 2),
        "withdrawn": withdrawn, "fees_paid": fees,
        "hedge_pnl": round(float(pnl["net"]), 2),
        "hedge_gross": round(float(pnl["gross"]), 2),
        "exec_cost": round(float(pnl["cost"]), 2),
        "pairs": int(pnl["pairs"] or 0),
        "pairs_at_zero": int(pnl["zeros"] or 0),
        # Commission the broker has taken for positions that are still open,
        # so it is already out of `balance` and not yet in the closed-pair
        # sums. Subtracted from `book` above; reported so a reader can tell an
        # adjusted book from one that needed no adjustment.
        "open_cost_charged": round(charged, 2),
        "book": book, "balance": balance,
        "equity": None if row["equity"] is None else float(row["equity"]),
        "margin_free": (None if row["margin_free"] is None
                        else float(row["margin_free"])),
        "first_balance": (None if row["first_balance"] is None
                          else float(row["first_balance"])),
        "profit": (None if balance is None else round(balance - opening, 2)),
        "drift": drift,
        "agrees": (None if drift is None
                   else abs(drift) <= max(1.0, abs(book) * 0.002)),
        "first_seen": row["first_seen"], "last_seen": row["last_seen"],
        # UNCLAIMED: a row that exists because somebody typed it, and that no
        # agent has ever reported. It is a real distinction and not cosmetic --
        # an unclaimed account cannot be hedged on, so its `funded` is capital
        # the books believe in and nothing can trade. `node_id` is stamped by
        # the first heartbeat that names this login, so its absence IS the
        # answer; there is no flag column to get out of step with the fact.
        "unclaimed": row["node_id"] is None and row["last_seen"] is None,
        "closed_at": row["closed_at"],
        "closing_balance": (None if row["closing_balance"] is None
                            else float(row["closing_balance"])),
        # Which figure `balance` above actually is, so a reader is never left
        # guessing whether they are looking at a live reading or a statement.
        "balance_is": "closing" if retired else "heartbeat",
        "note": row["note"],
    }


def hedge_movements(conn: sqlite3.Connection, hedge_account_id: int,
                    limit: int = 100) -> list[dict]:
    """This account's money, newest first, with the book after each movement.

    THE BOOK AT THAT MOMENT, not a walk of the cash alone. The first version
    started from the current book and added each amount back, which ignores
    everything the account EARNED between one movement and the next -- so a
    3,000 funding followed by a 627.89 withdrawal and a later +573.98 of
    trading read as "funded, book 4,201.87", a figure the account never held.

    Each row is therefore priced from scratch: every movement up to and
    including it, plus every pair that had settled by then. For this account
    that is funded 3,000 -> book 3,000, and profit taken -> book 3,000 again,
    which is what taking the profit back to the funded figure means.
    """
    rows = conn.execute("""
        SELECT c.flow_id, c.kind, c.amount, c.at_ts, c.note, c.reference,
               c.entered_by, c.account_id, a.label AS account_label
          FROM cash_flow c
          LEFT JOIN prop_account a USING (account_id)
         WHERE c.hedge_account_id=?
         ORDER BY c.at_ts DESC, c.flow_id DESC LIMIT ?""",
        (hedge_account_id, limit)).fetchall()

    out = []
    for r in rows:
        # Funding is negative in the ledger -- it leaves the bankroll -- and
        # positive to this account, so every sign flips on the way in here.
        cash = conn.execute("""
            SELECT COALESCE(SUM(CASE WHEN kind='hedge_funding' THEN -amount
                                     WHEN kind='hedge_withdrawal' THEN -amount
                                     WHEN kind IN ('eval_fee','chargeback') THEN amount
                                     ELSE 0 END), 0) t
              FROM cash_flow
             WHERE hedge_account_id=? AND (at_ts < ? OR
                   (at_ts = ? AND flow_id <= ?))""",
            (hedge_account_id, r["at_ts"], r["at_ts"], r["flow_id"])).fetchone()["t"]
        earned = conn.execute("""
            SELECT COALESCE(SUM(realised_pnl - exec_cost), 0) t
              FROM hedge_position
             WHERE hedge_account_id=? AND state='closed' AND closed_at <= ?""",
            (hedge_account_id, r["at_ts"])).fetchone()["t"]
        entry = dict(r)
        entry["running"] = round(float(cash) + float(earned), 2)
        out.append(entry)
    return out


# A heartbeat every five seconds is 17,280 a day per role, and an account that
# is not trading reports the same number every time. Keep a point when it MOVED,
# or every five minutes so a flat stretch is still a line rather than a gap.
EQUITY_EVERY_SECONDS = 300.0
EQUITY_KEEP_DAYS = 180
# How far equity must move to be worth its own point: 0.25% of the account, so
# ~$7.50 on a $3,000 hedge account. Below that it is noise on an open position.
EQUITY_MIN_MOVE = 0.0025


def _record_equity(conn: sqlite3.Connection, node_id: str, body: dict) -> None:
    """The account, as the agent sees it, kept as a series.

    This is the factory's real bankroll: the personal account the hedges are
    placed on. It arrives on every heartbeat already -- the only thing missing
    was somewhere for it to go that the next ping does not overwrite.
    """
    balance, equity = body.get("balance"), body.get("equity")
    if balance is None and equity is None:
        return                      # a heartbeat sent before the terminal linked
    banked = True                   # nothing to compare against yet
    last = conn.execute(
        "SELECT balance, equity, at_ts, broker_login FROM agent_equity "
        "WHERE node_id=? ORDER BY id DESC LIMIT 1", (node_id,)).fetchone()
    # A DIFFERENT ACCOUNT IS ALWAYS KEPT, whatever it is holding. The thinning
    # below asks "has this number moved", and two accounts can hold the same
    # balance -- so a relogin to an account that happens to sit at the same
    # figure would be dropped, and nothing would record where the new one
    # STARTED. Every baseline is taken from that first row: the reconciliation's
    # opening balance, the chart's start line, the profit band.
    login = None if body.get("broker_login") is None else str(body["broker_login"])
    if last is not None and login != (last["broker_login"] or None):
        last = None
    if last is not None:
        # A BALANCE move is a settled trade and is always kept. An EQUITY move
        # is an open position breathing, and at a 5s heartbeat that is a row
        # every five seconds for as long as the hedge is open: two trades put
        # 1,576 points in this table in two days, which is a table growing for
        # no reason and a chart nobody can read. Equity is kept only once it
        # has moved far enough to be worth a pixel.
        banked = abs(float(last["balance"] or 0) - float(balance or 0)) >= 0.01
        step = max(1.0, abs(float(balance or 0)) * EQUITY_MIN_MOVE)
        drifted = abs(float(last["equity"] or 0) - float(equity or 0)) >= step
        age = _age(last["at_ts"])
        thin = (not banked and not drifted
                and (age is None or age < EQUITY_EVERY_SECONDS))
    else:
        thin = False

    # ASKED BEFORE THE THINNING, because the thinning is about what is worth
    # STORING and this is about what is worth SAYING. A fleet holding nothing
    # open reports the same balance every five seconds for hours, every one of
    # those heartbeats is dropped here -- and every one of them is also a
    # moment at which an open drift could be retired. That is why alert 173
    # sat open for two days on a float that agreed to the cent.
    if (body.get("role") or "") == "hedge":
        # The account that just spoke, BY ITS LOGIN -- not the active lineage,
        # and not "whatever account is active". The balance belongs to exactly
        # one broker account and that is the one to check.
        row = conn.execute("SELECT hedge_account_id FROM hedge_account "
                           "WHERE broker_login=?", (login,)).fetchone()
        if row is not None:
            # A drift is RAISED only when the balance moved -- see the race in
            # `_check_reconciliation`. Retiring one needs no such trigger, and
            # costs one indexed lookup when there is nothing to retire.
            _check_reconciliation(conn, int(row["hedge_account_id"]),
                                  may_raise=banked)
    if thin:
        return

    conn.execute("""INSERT INTO agent_equity (node_id, role, broker_login,
                        balance, equity, margin_free, currency, at_ts)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (node_id, body.get("role") or "?", body.get("broker_login"),
                  balance, equity, body.get("margin_free"),
                  body.get("currency"), now()))
    # Bounded without a timer to forget: ~600 rows a day at the floor above, so
    # this trims on roughly one write in five hundred.
    if conn.total_changes % 500 == 0:
        cutoff = datetime.utcnow() - timedelta(days=EQUITY_KEEP_DAYS)
        conn.execute("DELETE FROM agent_equity WHERE at_ts < ?",
                     (cutoff.isoformat(),))


# ---------------------------------------------------------------------------
# The day
# ---------------------------------------------------------------------------

#  Asia/Riyadh is UTC+03:00 all year round -- no daylight saving to track, which
#  is why this is a constant and not a timezone database lookup. It converts the
#  firm's rollover hour into the clock the operator actually reads, and nothing
#  else: every stored stamp stays naive UTC, as `db.now()` requires.
#  Owned by `db` now, beside `now()`: the module that defines the storage zone
#  is the one that should define the display zone, and `db.local_hhmm` lives
#  there for the sentences that have to bake a clock time into themselves.
RIYADH_UTC_OFFSET = db.RIYADH_UTC_OFFSET


def daily_room(conn: sqlite3.Connection, account, pol: dict | None = None,
               led=None) -> dict | None:
    """How much of today's loss allowance is left, and what it would cost.

    THE LINE NOBODY WAS WATCHING. An attempt has three ways to die and the page
    only ever drew one of them: the max loss (9%), the target, and the firm's
    DAILY limit -- which is closer than the other two, resets every night, and
    is measured from the day's own opening figure rather than from the starting
    balance. On 15 Oct 2026 attempt 15's equity reached 91,741 against a day
    that opened at 100,000, nearly twice through a 5% allowance, while the Now
    tab reported "2.98% to max loss" and said nothing else.

    It costs real money and not just the account. K is sized so that failing AT
    THE MAX LOSS returns the sunk cost -- `K = sunk / (MLL% - lambda)` -- so an
    account killed at a 5% drawdown has only recovered `K x 5`, and one killed
    while in profit has recovered nothing at all. `net_if_daily_kills_now` is
    that number, beside the one the design is actually about.

    Every figure comes from the firm's own row. `daily_loss_pct` is the rule,
    `daily_reset_hour_utc` is when the day turns over (21:00 UTC is midnight in
    Riyadh), and both are editable per firm -- nothing here is a constant except
    the Riyadh offset used to label the clock.

    ROOM IS MEASURED DOWN TO THE FLOOR, not out of the allowance. The firm
    fails the day when the account falls through `day_open - allowance`, and
    that price is fixed the moment the day opens. A day that has banked 4% on a
    5% rule therefore has 9% of room, not 5% -- see `left` and `limit` below.

    `None` means there is no attempt. `rule_pct: None` means the firm declares
    no daily rule, which is not the same as no room left and must not render as
    zero.
    """
    if account is None:
        return None
    pol = pol or hedger.policy(conn)
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    rule = None if firm is None else firm["daily_loss_pct"]
    hour = int(((firm["daily_reset_hour_utc"] if firm is not None else 0) or 0))

    # The window this moment falls in, from the firm's hour. `fleet.trading_day`
    # labels it by its STARTING date, which is the key on the account row; the
    # operator's calendar date is that start moved into Riyadh, and the two
    # differ for any firm whose day starts in the evening UTC. Printing the key
    # would have shown "14 Oct" all through the 15th.
    try:
        t_now = datetime.fromisoformat(now())
    except ValueError:                                  # pragma: no cover
        t_now = datetime.utcnow()
    start = t_now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if start > t_now:
        start -= timedelta(days=1)
    resets_at = start + timedelta(days=1)
    key = fleet.trading_day(now(), hour)
    beat = _hb(conn, "prop")

    out = {
        "rule_pct": None if rule is None else float(rule),
        "reset_hour_utc": hour,
        "reset_label": f"{(hour + RIYADH_UTC_OFFSET) % 24:02d}:00 Riyadh",
        "day": (start + timedelta(hours=RIYADH_UTC_OFFSET)).date().isoformat(),
        "day_key": key,
        "window_start": start.isoformat(),
        "resets_at": resets_at.isoformat(),
        "seconds_to_reset": max(0.0, (resets_at - t_now).total_seconds()),
        "warn_share": float(pol.get("daily_warn_share") or 0.0),
        "danger_share": float(pol.get("daily_danger_share") or 0.0),
        "anchor": None, "balance": None, "equity": None, "mark": None,
        "floor": None, "lost": None, "lost_pct": None,
        "banked": None, "banked_closed": None, "banked_floating": None,
        "banked_pct": None, "allowance": None,
        "limit": None, "limit_pct": None,
        "left": None, "left_pct": None, "used_share": None,
        "worst_mark": None, "worst_lost": None, "worst_pct": None,
        "breached": False, "net_if_daily_kills_now": None,
        "stale_seconds": _age(beat["last_ping"] if beat else None),
        # THE TERMINAL IS SHOWING SOMETHING ELSE. Set only while a reading
        # is actually being IGNORED -- `fleet.touch_account` writes the figure
        # it refused, because the books are freshly stated and nothing has
        # traded to move them, which means that reading is the previous
        # account's. A terminal already switched over agrees with the books and
        # nothing is flagged, which is the ordinary case.
        "unproven_reading": fleet.column(account, "unproven_reading"),
        "awaiting_broker":
            fleet.column(account, "unproven_reading") is not None,
        "status": "none",
        "why": "this firm declares no daily loss limit",
    }
    if rule is None or float(rule) <= 0:
        return out

    anchor = float(account["daily_start_balance"] or 0)
    balance = float(account["balance"] or 0)
    equity = account["equity"]
    equity = None if equity is None or float(equity) <= 0 else float(equity)

    # THE ANCHOR MUST BELONG TO TODAY. It is rolled by `fleet.touch_account` on
    # the next snapshot after the hour, so if the agent was down across the
    # boundary the row still carries YESTERDAY's opening figure -- and
    # subtracting from that would invent a loss, or hide one. Say so instead.
    if account["day_rollover_date"] != key or anchor <= 0:
        out["status"] = "stale"
        out["why"] = ("the day turned over at "
                      f"{out['reset_label']} and no snapshot has arrived since"
                      " — today's opening balance is not known yet")
        return out

    # **EQUITY, IN BOTH DIRECTIONS -- and this used to be the worse of the
    # two.**
    #
    # `fleet.touch_account` anchors the day at the HIGHER of balance and
    # equity because that is how the firms word it. `fleet.headroom` measures
    # the current point on equity for the same reason, after anchoring on the
    # max and measuring on the min manufactured a loss out of nothing on
    # 4 Nov at 22:00:02 -- four ladder accounts carrying open WINNERS across
    # the rollover, each reported down by exactly its floating profit, all
    # four locked.
    #
    # THIS FUNCTION WAS NOT CHANGED WITH IT, so for five days the fleet table
    # and the Factory card disagreed about the one line that can kill an
    # account inside a session: on a floating profit of 8,000 the table read
    # 13,000 of room and the card read 5,000. That is the exact split the
    # comment below the floor already warns about, re-opened.
    #
    # The floor is a FIXED PRICE and the firm fails the day when EQUITY falls
    # through it, so the distance to it is an equity reading. The
    # conservative half is unchanged and is the half that protects the
    # account: a floating LOSS still spends the allowance the moment it
    # exists, because `equity` is already below `balance` there.
    #
    # One mark for all of it, rather than one for the distance and another
    # for the shares, so `left == limit - lost` stays an identity instead of
    # becoming an approximation. What that costs is the WORD "banked": a gain
    # that is still floating is counted here, so `banked_closed` is reported
    # beside it and the card says which part is real.
    mark = balance if equity is None else equity
    # A PERCENT OF THE INITIAL BALANCE, not of the day's opening one. See
    # `fleet.daily_allowance`: the two agree only while a day opens exactly
    # where the account started, and this one reports room the firm grants.
    allowance = fleet.daily_allowance(
        fleet.column(account, "starting_balance"), rule) or 0.0

    # **THE LINE IS A PRICE, NOT A DISTANCE.** The firm fails the day when the
    # account falls through `anchor - allowance`, and that price is fixed the
    # moment the day opens -- nothing the day does afterwards moves it. So the
    # room left is measured DOWN TO THE FLOOR from wherever the account now
    # stands. `allowance - lost` was only ever the same number by accident: it
    # is, exactly while the account is at or below where it opened.
    #
    # Bank 4% today and the floor is still 5% below the opening, so 104,000 of
    # equity over a 95,000 floor is 9,000 of room -- the 5% the firm granted
    # plus the 4% the day earned. The card said 5,000 while the fleet table's
    # `to daily` said 9,000, because `fleet.headroom` has measured from the
    # floor all along. Two halves of one page disagreeing about the one line
    # that can kill an account inside a single session, and the half in front
    # of the operator was the wrong one.
    #
    # A FLOATING profit still buys nothing, because `mark` is already the worse
    # of balance and equity: only a CLOSED gain lifts both, and so only a
    # closed gain lifts the mark. That is the firms' own arithmetic and it is
    # also the conservative reading -- unrealised profit can evaporate before
    # it is ever room.
    floor = anchor - allowance
    lost = max(0.0, anchor - mark)
    banked = max(0.0, mark - anchor)        # what the day is up, floating too
    # ...and how much of that a CLOSE actually put there. A balance only
    # moves when a position closes, so this is the realised half by
    # definition, and it is what the card means when it says "banked".
    banked_closed = max(0.0, balance - anchor)
    limit = allowance + banked              # what today may lose in total
    left = mark - floor                     # == limit - lost, by construction

    # The worst the day ever got, which is what the firm actually judges. An
    # account can be 8% down at noon and square by the evening; it is still
    # failed. `fleet.touch_account` keeps these on every 5s snapshot.
    lows = [v for v in (account["day_low_balance"], account["day_low_equity"])
            if v is not None]
    worst_mark = min([mark] + [float(v) for v in lows])
    worst_lost = max(0.0, anchor - worst_mark)

    # What a kill right now would cost, as opposed to a kill at the max loss.
    # The hedge has earned about `K x drawdown`, and the fee is already spent.
    net_if = None
    if led is not None:
        start_bal = float(account["starting_balance"] or 0)
        here = balance if equity is None else equity
        drawdown = ((start_bal - here) / start_bal * 100.0) if start_bal else 0.0
        net_if = (float(led["k_per_percent"]) * max(0.0, drawdown)
                  - float(led["sunk_cost"]))

    # Against the firm's allowance and NOT against `limit`, deliberately. The
    # bar answers "how much of what the firm granted is gone", and banked
    # profit is a cushion sitting above that line rather than a reason to call
    # a day that has spent 4 of its 5 anything other than nearly over. The two
    # agree wherever it matters: below the opening, `left == allowance - lost`.
    used = (lost / allowance) if allowance else 0.0
    breached = worst_lost >= allowance - 1e-9
    stale = out["stale_seconds"] is not None and out["stale_seconds"] > AGENT_STALE_SECONDS

    if breached:
        status = "breached"
    elif stale:
        status = "stale"
    elif used >= out["danger_share"]:
        status = "danger"
    elif used >= out["warn_share"]:
        status = "warn"
    else:
        status = "ok"

    whys = {
        # RECOVERED IS NOT CLEARED, but it is not the same sentence either.
        # An account sitting 8,214.50 UP on the day, under a flag reading
        # "the firm counts this day as failed", invites the reader to decide
        # the card is simply broken -- and the next thing it says that they
        # need is disbelieved too.
        "breached": (f"the day's worst point was {worst_lost:,.2f} down, past the "
                     f"{float(rule):g}% line — most firms fail the day on that "
                     f"tick, so check theirs"
                     + (f"; it has since recovered to {mark:,.2f}, "
                        f"{left:,.2f} above the {floor:,.2f} line"
                        if left > 0 else "")),
        "stale": "these figures are as stale as the prop agent's last heartbeat",
        "danger": f"{used * 100:,.0f}% of today's allowance is gone",
        "warn": f"{used * 100:,.0f}% of today's allowance is gone",
        "ok": (f"{left:,.2f} of room left before {floor:,.2f} fails the day"
               + (f" — the firm's {allowance:,.2f} plus {banked:,.2f} the day "
                  f"is up" if banked > 0.005 else "")
               + (f", of which {banked - banked_closed:,.2f} is still floating"
                  if banked - banked_closed > 0.005 else "")),
    }
    # **EVERY PERCENT ON THIS CARD IS A SHARE OF THE STARTING BALANCE**, which
    # is the unit the firm publishes its rule in and now the unit the
    # allowance is computed in. They were shares of the DAY's opening, and the
    # moment the allowance stopped being a percent of that, the card began
    # contradicting itself: a 5,000 allowance against a day that opened at
    # 96,513.50 is 5.18% of it, so the card read "today's limit is 5.18%, the
    # firm's 5% plus 0.00% banked today".
    #
    # In this unit the sentence is an identity: `limit_pct = rule + banked_pct`
    # and `left_pct = limit_pct - lost_pct`, always, whatever the day opened
    # at. The DISTANCES (`left`, `lost`, `banked`) are unchanged -- they are
    # money, measured from the floor, and the floor is still the day's opening
    # less the allowance.
    span = float(account["starting_balance"] or 0) or anchor
    out.update({
        "anchor": anchor, "balance": balance, "equity": equity, "mark": mark,
        "floor": round(floor, 2),
        "lost": round(lost, 2), "lost_pct": round(lost / span * 100.0, 4),
        "banked": round(banked, 2),
        "banked_closed": round(banked_closed, 2),
        "banked_floating": round(max(0.0, banked - banked_closed), 2),
        "banked_pct": round(banked / span * 100.0, 4),
        "allowance": round(allowance, 2),
        "limit": round(limit, 2), "limit_pct": round(limit / span * 100.0, 4),
        "left": round(left, 2),
        "left_pct": round(left / span * 100.0, 4),
        "used_share": round(used, 4),
        "worst_mark": worst_mark, "worst_lost": round(worst_lost, 2),
        "worst_pct": round(worst_lost / span * 100.0, 4),
        "breached": breached,
        "net_if_daily_kills_now": None if net_if is None else round(net_if, 2),
        "status": status, "why": whys[status],
    })
    return out


# ---------------------------------------------------------------------------
# A PROP POSITION WITH NOTHING BEHIND IT
# ---------------------------------------------------------------------------
#: How long a prop ticket may be open with no live hedge before it is called
#: naked. A fill and its mirror are two events a few hundred milliseconds
#: apart, and a snapshot lands between them often enough that zero would cry
#: wolf on every trade. Nothing legitimate stays unmirrored for a minute.
NAKED_GRACE_SECONDS = 60.0


def _mirrors_still_resting(conn: sqlite3.Connection) -> set[int]:
    """Prop tickets the hedge agent says are mirrored by an ORDER, not a position.

    Read from the hedge role's own heartbeat because it is the only process
    that can see the hedge broker. Anything unreadable -- no heartbeat yet, an
    agent too old to report it, malformed JSON -- answers "none", which is the
    behaviour this check had before the fact existed.
    """
    row = conn.execute(
        "SELECT facts FROM factory_heartbeat WHERE role='hedge' "
        " ORDER BY last_ping DESC LIMIT 1").fetchone()
    if row is None or not row["facts"]:
        return set()
    try:
        return {int(t) for t in (json.loads(row["facts"]).get("mirrors_resting")
                                 or []) if t is not None}
    except (ValueError, TypeError, AttributeError):
        return set()


def _check_naked(conn: sqlite3.Connection, account_id: int,
                 open_tickets) -> None:
    """Is every open prop position still covered by a live hedge?

    **THE CONTROL HOST HAS BOTH HALVES AND NEVER COMPARED THEM.** Every
    `PROP_SNAPSHOT` carries `open_tickets` -- the prop account's live
    positions, as the terminal reports them -- and this table knows what the
    hedge agent has placed against each one. The pairing invariant is a
    statement about exactly those two sets, and nothing on this side was
    asking.

    22 Oct 2026, 17:07:34: the hedge agent was restarted, its guard read "no
    snapshot yet" as "the prop side is dead", and it closed the live hedge on
    prop 2106031631. The prop position ran unhedged for the rest of the
    session. The agent's own guard cannot see it -- it closed the pair, so the
    pair is no longer in its live set -- and the host, which could see it in
    every snapshot for fifty-five minutes, was not looking. The agent-side
    cause is fixed in `PairGuard._prop_is_stale`; this is the independent
    check, on the other side of the wire, that does not share its reasoning.

    **COVERED MEANS THERE IS A HEDGE TICKET.** Not "the row says pending":
    `PROP_ORDER_FILLED` opens the row in `pending` on this side, before any
    mirror exists, so a fill the hedge agent never acted on sits in `pending`
    for ever and reads as covered. The thing that makes a prop position safe
    is a position at the hedge broker, and `hedge_ticket` is the only column
    that knows whether there is one.

    So a `closed` or `refused` hedge against a live prop leg is naked, and so
    is a row still waiting for a mirror that never came, and so is a ticket
    with no row at all.
    """
    live = {int(t) for t in open_tickets if t is not None}
    stamp = now()
    # **A RESTING ORDER IS NOT A POSITION**, and the test below could not tell
    # the difference: `hedge_ticket IS NOT NULL` is satisfied by a mirrored
    # order that has never triggered, and `state` on THIS side is set to
    # `open` when the PROP leg fills, not when the mirror does. So a prop
    # position whose hedge was still resting read as covered, by the one check
    # that exists to notice it is not.
    #
    # The agent is the only process that can see which is which, so it says so
    # in its heartbeat (`PairGuard.mirrors_resting`). A missing or stale fact
    # leaves the set empty, which is the old behaviour -- this can only ever
    # find MORE uncovered positions, never fewer.
    resting = _mirrors_still_resting(conn)
    was = {r["dedupe_key"]: r for r in conn.execute(
        "SELECT dedupe_key FROM alert WHERE kind='hedge_naked' "
        " AND cleared_at IS NULL AND account_id IS ?", (account_id,))}

    still: set[str] = set()
    for ticket in sorted(live):
        # The heartbeat lists open prop tickets and knows nothing about
        # lineages, so this is one of the few callers with only a ticket.
        # Through the resolver, which refuses an ambiguous one -- and a
        # pair that cannot be resolved reads as no pair, which is the safe
        # direction here: it raises `hedge_naked` rather than suppressing
        # it.
        pair_account = (account_id if conn.execute(
            "SELECT 1 FROM hedge_position WHERE account_id=? AND prop_ticket=?",
            (account_id, ticket)).fetchone() else _pair_account(conn, ticket))
        pair = None if pair_account is None else conn.execute(
            "SELECT state, hedge_ticket, opened_at, closed_at, note "
            "  FROM hedge_position WHERE prop_ticket=? AND account_id IS ?",
            (ticket, pair_account)).fetchone()
        if (pair is not None and pair["hedge_ticket"]
                and str(pair["state"]) not in ("closed", "refused")
                and ticket not in resting):
            continue
        # **A DAY-COUNT TRADE IS UNCOVERED ON PURPOSE AND IS NOT NAKED.** It
        # has no hedge ticket and never will -- that is what makes it a token
        # -- so without this it would ring the pairing alarm for as long as it
        # stayed open, which is the whole day it exists to fill.
        if pair is not None and str(pair["state"]) == "token":
            continue
        # HOW LONG IT HAS BEEN UNCOVERED. For a pair that was closed, that is
        # from the close; for one that never existed, from the fill event, so
        # the grace is counted from the moment the prop trade appeared rather
        # than from whenever this host happened to look.
        since = None
        if pair is not None:
            since = pair["closed_at"] or pair["opened_at"]
        if since is None:
            fill = conn.execute(
                "SELECT at_ts FROM factory_event WHERE prop_ticket=? "
                " AND kind='PROP_ORDER_FILLED' ORDER BY event_id DESC LIMIT 1",
                (ticket,)).fetchone()
            since = fill["at_ts"] if fill else None
        if since is None:
            # Nothing on this side has ever heard of the ticket. That is a
            # fill the host never received, which is worth saying -- but not
            # before the grace, because the snapshot may simply have beaten
            # the fill through the queue.
            continue
        if _age_seconds(since, stamp) < NAKED_GRACE_SECONDS:
            continue

        key = _akey(conn, f"hedge_naked:{ticket}", account_id)
        still.add(key)
        state = str(pair["state"]) if pair is not None else "no record"
        if ticket in resting:
            why = (f"its mirror {pair['hedge_ticket']} is still a RESTING "
                   f"ORDER and has not triggered - an order is not cover")
        elif state == "closed":
            why = f"its hedge {pair['hedge_ticket']} was CLOSED"
        elif state == "refused":
            why = "the hedge was REFUSED"
        else:
            why = "no hedge was ever placed for it"
        safety.raise_alert(
            conn, "hedge_naked", "critical",
            f"prop position {ticket} is OPEN and UNHEDGED - {why}. "
            f"The factory cannot close a prop position; close it by hand, or "
            f"place the mirror manually.",
            dedupe_key=key, account_id=account_id,
            detail={"prop_ticket": ticket, "pair_state": state,
                    "hedge_ticket": (None if pair is None
                                     else pair["hedge_ticket"]),
                    "uncovered_since": since,
                    "uncovered_seconds": round(_age_seconds(since, stamp)),
                    "note": None if pair is None else pair["note"]})

    # ...and it clears itself the moment the prop leg is closed or a hedge
    # appears behind it. An alert that can only be raised is one nobody
    # believes the second time.
    for key in was.keys() - still:
        safety.clear_alert(conn, key)


def _age_seconds(stamp: str, against: str) -> float:
    try:
        a = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        b = datetime.fromisoformat(str(against).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if (a.tzinfo is None) != (b.tzinfo is None):
        a = a.replace(tzinfo=None)
        b = b.replace(tzinfo=None)
    return (b - a).total_seconds()


def _check_unbracketed(conn: sqlite3.Connection, account_id: int) -> None:
    """**IS THERE A LIVE HEDGE WITH NO STOP ON IT?**

    `hedge_sl` was NULL on 57 of 57 pairs ever recorded, against `prop_sl`
    set on 54 of them -- so this question has never once been answerable, let
    alone asked. It is the question that decides whether the hedge survives
    this system dying.

    How the account actually trades, from prop 2129870098:

        15:00:56.299  PROP_ORDER_FILLED  market, 5.0 lots  (no sl, no tp)
        15:00:56.533  HEDGE_PLACED       market, 1.0 lot   (no sl, no tp)
        15:01:06.157  PROP_MODIFIED      <- the stop appears, 10s later

    `mirrored_brackets(None, None)` is `(None, None)`, so for those ten
    seconds the hedge is a naked directional position whose only protection
    is a Python process staying alive: exit parity does not exist, and if the
    prop leg closes while the agent is down nothing closes the hedge. Ever.
    The window is not bounded by anything here -- it is however long the
    trader takes.

    WARN, not critical, and only while the pair is live. The hedge IS in
    place and it IS the right size and side; what is missing is the
    self-terminating exit. A critical would sit beside `hedge_naked`, which
    means something strictly worse, and the two must stay distinguishable.

    It clears itself the moment the brackets land, which on this account is
    seconds -- so an alert that stays up is a stop the trader never set.

    **THE CONDITION IS `prop_sl IS NULL`, NOT `hedge_tp IS NULL`, AND THE
    FIRST VERSION OF THIS GOT IT WRONG ON THE LIVE BOX.**

    It read `hedge_tp IS NULL` -- measure the mirror -- and raised against
    prop 2152920550 within four minutes of the deploy, on a pair whose
    `prop_sl` was 3897.551 and whose `prop_tp` was 3921.623. That hedge is
    bracketed: `PairGuard._reconcile_mirror` compares the leg the BROKER
    holds against `mirrored_brackets(prop_sl, prop_tp)` on every sweep and
    re-sends any disagreement. What was NULL was this host's column, because
    `hedge_tp` is only written from `PROP_MODIFIED` and no modification had
    arrived since the deploy. The alert said "the hedge will not
    self-terminate at the broker" about a hedge that would.

    Which is the fault F9 is about, in a new place: a warning that fires on a
    healthy pair is one an operator learns to dismiss, and then the real one
    is dismissed with it. So the question asked is the one this host can
    actually answer from its own data -- **is there anything to mirror?** A
    prop trade with no stop has no exit for the hedge to copy, and that is
    the whole of F5. When the prop leg DOES have a stop, the agent is the
    authority on whether the mirror carries it, and the agent already warns
    on its own account when the broker disagrees.
    """
    was = {r["dedupe_key"] for r in conn.execute(
        "SELECT dedupe_key FROM alert WHERE kind='hedge_unbracketed' "
        " AND cleared_at IS NULL AND account_id IS ?", (account_id,))}
    still: set[str] = set()
    # Scoped to the account the snapshot was for. The factory is sequential,
    # so in practice there is one -- but attributing another lineage's pair to
    # this account_id would file the alert against the wrong challenge, and
    # `safety.clear_alert` is keyed on the ticket, so it would then never be
    # cleared by the account that owns it.
    rows = conn.execute("""
        SELECT prop_ticket, hedge_ticket, lots, symbol, opened_at
          FROM hedge_position
         WHERE account_id = ?
           AND state IN ('pending','open')
           AND hedge_ticket IS NOT NULL
           AND prop_sl IS NULL
    """, (account_id,)).fetchall()
    for row in rows:
        key = _akey(conn, f"hedge_unbracketed:{int(row['prop_ticket'])}",
                    account_id)
        still.add(key)
        safety.raise_alert(
            conn, "hedge_unbracketed", "warn",
            f"hedge {row['hedge_ticket']} on prop {row['prop_ticket']} has no "
            f"mirrored exit - the prop trade has no stop, so there is nothing "
            f"to mirror. The hedge will not self-terminate at the broker if "
            f"the agent stops.",
            dedupe_key=key, account_id=account_id,
            detail={"prop_ticket": int(row["prop_ticket"]),
                    "hedge_ticket": row["hedge_ticket"],
                    "lots": row["lots"], "symbol": row["symbol"],
                    "note": "set a stop on the prop trade and the mirror "
                            "follows within one poll"})
    for key in was - still:
        safety.clear_alert(conn, key)


#: **HOW FAR BACK UNDER THE CEILING THE BOOK MUST COME BEFORE THE FLOAT IS
#: CALLED HEALTHY AGAIN.** A share of the ceiling, not a lot count, because
#: the ceiling is what moves.
#:
#: 9 Nov: 30 `hedge_float_thin` alerts and 28 `hedge_gate_blocked` criticals
#: in eleven hours, each raised and cleared within ten seconds, each pair
#: sending two Telegram messages. 65 notifications in a day, almost all of
#: them "CLEARED ... open 0m, seen 1x".
#:
#: Nothing was wrong with the readings. `open_lots` was a flat 0.94 all
#: morning; the CEILING was 0.87, 0.93, 0.92, 0.93, because
#: `hedger.capacity_lots` derives it from the float's LIVE EQUITY and the
#: float was carrying an open position. The book sat on the line and a bare
#: `>` flipped it every tick.
#:
#: So the condition has a deadband, and it is deliberately wide: the observed
#: equity noise moved the ceiling about 6.5%, so 10% is outside it. Coming
#: back under the ceiling by a tenth means a position closed or the float was
#: funded -- something actually happened -- rather than gold moving a dollar.
FLOAT_THIN_CLEAR_SHARE = 0.90



def _thin_words(cap: dict) -> tuple[str, str] | None:
    """The float-thin finding in MONEY, when it was judged in money: what is
    open, what the float carries, and what the configured move would cost.
    None when the verdict came from the older lots rule."""
    ceiling = float(cap.get("notional_ceiling") or 0.0)
    held = cap.get("open_notional")
    if ceiling <= 0 or held is None:
        return None
    pct = float(cap.get("excursion_pct") or 0.0)
    move = float(held) * pct / 100.0
    eq = float(cap.get("equity") or 0.0)
    text = (f"{float(held):,.0f} of hedge notional is open against "
            f"{ceiling:,.0f} the float carries - a {pct:g}% move against "
            f"every hedge costs {move:,.0f} against equity {eq:,.0f}")
    return text, f"{float(held):,.0f} of {ceiling:,.0f}"

def _float_is_thin(conn: sqlite3.Connection, cap: dict) -> bool:
    """Is the book past what the float carries? With hysteresis.

    **THE STATE IS THE ALERT, which is the only thing that already remembers.**
    Not raised: it takes going over the ceiling. Already raised: it takes
    coming back a tenth under it. In between, the answer is whatever it was
    last time, which is the entire point.

    Both readers go through here -- the alert in `_check_float` and the gate
    row in `_trading_rows` -- so the chip and the channel cannot disagree
    about whether the float is thin, which they would the moment one of them
    had a deadband and the other did not.
    """
    # In money when the agent reported its open notional (any instrument);
    # in lots only for an older agent, which is gold's unit.
    if float(cap.get("notional_ceiling") or 0.0) > 0             and cap.get("open_notional") is not None:
        ceiling = float(cap["notional_ceiling"])
        open_lots = float(cap["open_notional"])
    else:
        ceiling = float(cap.get("lots") or 0.0)
        open_lots = float(cap.get("open_lots") or 0.0)
    if ceiling <= 0:
        return False
    standing = conn.execute(
        "SELECT 1 FROM alert WHERE dedupe_key='hedge_float_thin' "
        "  AND cleared_at IS NULL").fetchone() is not None
    if standing:
        return open_lots >= ceiling * FLOAT_THIN_CLEAR_SHARE
    return open_lots > ceiling


def _check_float(conn: sqlite3.Connection, account_id: int) -> None:
    """**IS THE SAFETY NET THIN ENOUGH TO BE THE NEXT PROBLEM?**

    Two facts, both reported on every hedge heartbeat and both read by
    nothing until now.

    `margin_level` is equity as a percentage of margin in use -- the number
    the broker liquidates on. There is a preflight ROW for it, which answers
    while the page is open; this is the alert, which answers while it is not.

    `dollars_to_zero` is equity divided by the book's P&L per $1.00 of the
    instrument: how far gold can move against the whole float before there is
    nothing left. On 27 Oct that was $13.62, against prop entries spanning
    $54.54 in the same session.

    The reason both matter more than they look: the hedge loses money exactly
    when the prop account WINS. So the float is drained by a prop winning
    streak -- the one scenario nobody is watching for trouble in -- and when
    the broker liquidates, every hedge closes at once, every pair goes naked
    together, and the sunk-cost recovery K promises goes with the money.

    Monitoring only. Nothing here closes, locks or resizes anything.
    """
    hb = conn.execute(
        "SELECT facts, last_ping FROM factory_heartbeat WHERE role='hedge' "
        "ORDER BY last_ping DESC LIMIT 1").fetchone()
    if hb is None:
        return
    try:
        facts = json.loads(hb["facts"] or "{}") or {}
    except (ValueError, TypeError):
        return
    # A photograph, not a window: a dead agent's last words must not keep
    # raising alarms about a float nobody is trading. The agent rows on the
    # gate already say the agent is gone, which is the louder fact.
    age = _age(hb["last_ping"])
    if age is not None and age > AGENT_STALE_SECONDS:
        safety.clear_alert(conn, "hedge_margin_level")
        safety.clear_alert(conn, "hedge_float_thin")
        return

    pol = hedger.policy(conn)
    # `hedge_margin_level_bad` is one of the gate's own columns and is NOT in
    # `POLICY_DEFAULTS`, so `policy()` does not carry it -- it has to come off
    # the row, through `_pol`, which tolerates a column older than its
    # migration. Reading it off `pol` returned None and silenced this alert.
    pol_row = conn.execute(
        "SELECT * FROM factory_policy ORDER BY version DESC LIMIT 1").fetchone()
    level = facts.get("margin_level")
    bad_at = float(_pol(pol_row, "hedge_margin_level_bad", 150.0))
    if level is not None and float(level) < bad_at:
        safety.raise_alert(
            conn, "hedge_margin_level", "critical",
            f"the hedge float's margin level is {float(level):.0f}%, under "
            f"the {bad_at:.0f}% floor - the broker liquidates on this number, "
            f"and a liquidation closes EVERY hedge at once and leaves every "
            f"prop position naked together",
            "hedge_margin_level", account_id=None,
            detail={"margin_level": float(level), "floor": bad_at,
                    "equity": facts.get("equity"),
                    "margin": facts.get("margin")})
    else:
        safety.clear_alert(conn, "hedge_margin_level")

    # The capacity ceiling against what is actually open. `capacity_lots`
    # derives the ceiling from this same equity, so this says "the book is
    # already past what the money carries" rather than predicting anything.
    cap = hedger.capacity_lots(conn, pol)
    open_lots = float(cap.get("open_lots") or 0.0)
    ceiling = float(cap.get("lots") or 0.0)
    if _float_is_thin(conn, cap):
        to_zero = cap.get("dollars_to_zero")
        money = _thin_words(cap)
        safety.raise_alert(
            conn, "hedge_float_thin", "warn",
            (money[0] if money is not None else
             f"{open_lots:.2f} hedge lots are open against a float that "
             f"carries {ceiling:.2f}"
             + (f" - ${float(to_zero):,.2f} of adverse movement in the "
                f"instrument takes the float to zero" if to_zero else ""))
            + ". The hedge account is the safety net and it is thinner than "
              "the book it is carrying: add funds, or lower the hedge ratio.",
            "hedge_float_thin", account_id=None,
            detail={"open_lots": open_lots, "capacity_lots": ceiling,
                    "equity": cap.get("equity"),
                    "dollars_to_zero": to_zero,
                    "excursion": cap.get("excursion"),
                    "equity_share": cap.get("share")})
    else:
        safety.clear_alert(conn, "hedge_float_thin")


#: When the two daylight-saving rules a broker might follow change over. Dates
#: rather than instants: this is used to ask "has a transition happened since
#: somebody last looked at this firm row", and a few hours either side of a
#: Sunday morning does not change the answer.
#:
#:   US  -- second Sunday in March, first Sunday in November
#:   EU  -- last Sunday in March, last Sunday in October
#:
#: Computed rather than tabulated so it does not expire. FundedNext follows the
#: US rule and said so; FTMO's servers run EET/EEST, which is the EU rule; and
#: the two are a week apart in autumn and three in spring, which is exactly the
#: window in which a firm's day boundary and ours disagree.
def _nth_sunday(year: int, month: int, nth: int) -> date:
    first = date(year, month, 1)
    first_sunday = first + timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + timedelta(weeks=nth - 1)


def _last_sunday(year: int, month: int) -> date:
    nxt = date(year + (month == 12), (month % 12) + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() + 1) % 7)


def dst_transitions(year: int) -> list[tuple[date, str]]:
    """Both rules' changeover dates for a year, oldest first."""
    return sorted([
        (_nth_sunday(year, 3, 2), "US DST begins"),
        (_nth_sunday(year, 11, 1), "US DST ends"),
        (_last_sunday(year, 3), "EU DST begins"),
        (_last_sunday(year, 10), "EU DST ends"),
    ])


def last_dst_transition(when: date) -> tuple[date, str] | None:
    """The most recent changeover on or before `when`, either rule."""
    past = [t for t in dst_transitions(when.year) if t[0] <= when]
    if past:
        return past[-1]
    prior = dst_transitions(when.year - 1)
    return prior[-1] if prior else None


def _check_the_firms_clock(conn: sqlite3.Connection) -> None:
    """**HAS THE BROKER'S CLOCK MOVED UNDER THE DAILY LOSS LINE?**

    `firm.daily_reset_hour_utc` is the firm's Maximum Daily Loss reset --
    midnight on the firm's own server -- expressed in UTC. It is a fixed
    integer, and a broker's server offset is NOT fixed: it follows a daylight
    saving rule.

        server GMT+3 -> 00:00 server = 21:00 UTC -> the column is 21
        server GMT+2 -> 00:00 server = 22:00 UTC -> the column is 22

    FundedNext, by email on 1 Nov 2026: *"in accordance with the end of the US
    Daylight Saving Time, the server time ... will be adjusted from GMT+3 to
    GMT+2 ... Traders should take this time shift into consideration,
    especially when planning for the reset time of the Maximum Daily Loss."*

    **AND IT FAILS IN THE DANGEROUS DIRECTION.** An hour-early boundary makes
    this host report a fresh allowance before the firm grants one: 4% down at
    20:00, we roll at 21:15 and show the full 5% again, the trader takes
    another 3%, and the firm sees 7% in one day. The guard never acts, so it
    cannot stop that -- it can only have told the truth, which is the entire
    job of `daily_room`.

    **WHY A COINCIDENCE HID IT FOR MONTHS.** `retire_n_2026-10-22.py`
    justified 21 as "21:00 UTC is midnight in Riyadh, which is where this
    fleet trades", and `daily_room`'s docstring repeats it. Riyadh is UTC+3 all
    year -- Saudi Arabia keeps no daylight saving -- so Riyadh midnight is
    21:00 UTC always, and FundedNext's GMT+3 server midnight was also 21:00
    UTC. Two numbers, equal for unrelated reasons, now come apart. The column
    means the FIRM's reset; it sits on the firm row beside `daily_loss_pct`.

    **THIS ASKS A QUESTION; IT DOES NOT MOVE THE LINE.** Deriving the hour
    from a stored timezone was the alternative and is rejected: a broker's
    offset is its own business, brokers differ on which rule they follow (US
    and EU are a week apart in autumn, three in spring), and silently
    re-deriving the one line that fails an account in a session -- from a rule
    nobody confirmed -- is how a breach gets erased. `rekey_the_day` already
    refuses to guess in exactly this situation. So the operator is told, with
    the arithmetic, and `firm_set` applies it through the path that re-keys
    without forgiving anything.

    Raised when a changeover has happened since the firm row was last touched,
    and cleared by touching it -- `firm_set` stamps `updated_at`, so
    confirming the hour clears this whether or not the number changed.

    **AN ALERT AND NOT A PREFLIGHT ROW.** It was both for an afternoon, and
    the hedge gate went `degraded` over it. That gate answers exactly one
    question -- *will the next prop trade be hedged* -- and an unconfirmed
    daily-reset hour does not bear on it: the hedge is placed, at the right
    size, on the right side, either way. What is at stake is the accuracy of
    the DAILY CARD, which is a different claim on a different screen.
    Degrading the hedge light for it is the same fault as lighting the header
    amber because `margin_source` fell back to the local formula -- a warning
    about our own bookkeeping in the place reserved for the broker and the
    account, and an operator who sees yellow for that learns to ignore
    yellow.
    """
    # **EVERY FIRM WITH AN OPEN ACCOUNT, NOT JUST THE ONE THAT REPORTED.**
    #
    # This took an `account_id` and looked up that account's firm, which meant
    # it only ever asked about whichever firm happened to be posting
    # PROP_SNAPSHOT -- the Funding Factory's own lineage. The ladder accounts
    # are the ones this matters most for: 3, 4 and 5 are live FundedNext
    # accounts and none of them posts a factory snapshot, so the firm whose
    # clock actually moved was the one firm that could never have been asked.
    #
    # Checked off any snapshot, for all of them. It is a handful of rows and
    # the work is idempotent.
    try:
        today = datetime.fromisoformat(now()).date()
    except ValueError:
        return
    # **AND AN ALERT DOES NOT OUTLIVE ITS CONDITION.** A firm whose last
    # account closes drops out of the set below, so without this its alert
    # would sit open for ever with nothing left to examine it -- the fault
    # this codebase names in `safety.raise_alert` and fixes in `_check_naked`
    # and `_check_unbracketed` with exactly this shape.
    was = {r["dedupe_key"] for r in conn.execute(
        "SELECT dedupe_key FROM alert WHERE kind='firm_clock_review' "
        " AND cleared_at IS NULL")}
    still: set[str] = set()
    for firm_row in conn.execute(
            "SELECT f.* FROM firm f "
            " WHERE EXISTS (SELECT 1 FROM prop_account a "
            "                WHERE a.firm_id = f.firm_id "
            "                  AND a.closed_at IS NULL)").fetchall():
        if _ask_one_firms_clock(conn, firm_row, today):
            still.add(f"firm_clock_review:{firm_row['firm_id']}")
    for key in was - still:
        safety.clear_alert(conn, key)


def _ask_one_firms_clock(conn: sqlite3.Connection, firm_row, today) -> bool:
    """One firm's reset hour, against the last changeover. See the caller.

    True when the question is still open, which is what the caller uses to
    decide whose alert to clear.
    """
    firm_id = str(firm_row["firm_id"])
    key = f"firm_clock_review:{firm_id}"

    # A firm with no daily rule has no daily boundary to be wrong about.
    if not firm_row["daily_loss_pct"]:
        safety.clear_alert(conn, key)
        return False
    transition = last_dst_transition(today)
    if transition is None:
        return False
    changed_on, what = transition

    touched = None
    try:
        raw = firm_row["updated_at"]
        if raw:
            touched = datetime.fromisoformat(str(raw).replace("Z", "")).date()
    except (ValueError, TypeError, IndexError, KeyError):
        touched = None

    if touched is not None and touched >= changed_on:
        safety.clear_alert(conn, key)
        return False

    hour = int(firm_row["daily_reset_hour_utc"] or 0)
    implied = (24 - hour) % 24
    safety.raise_alert(
        conn, "firm_clock_review", "warn",
        f"{what} on {changed_on.isoformat()} and {firm_id}'s daily-reset hour "
        f"has not been confirmed since. It is still {hour}:00 UTC, which is "
        f"midnight on a GMT+{implied} server. If the broker moved its clock, "
        f"the Maximum Daily Loss now resets an hour {'later' if implied == 3 else 'earlier'} "
        f"than this host thinks, and the daily card is wrong by that hour in "
        f"the direction that reports room the firm has not granted. Read the "
        f"server clock in that terminal's Market Watch, then set the hour on "
        f"the Firms table to confirm it -- that clears this even if the number "
        f"does not change.",
        key,
        detail={"firm_id": firm_id, "reset_hour_utc": hour,
                "implies_server_offset": f"GMT+{implied}",
                "transition": what, "transition_date": changed_on.isoformat(),
                "firm_updated_at": None if touched is None else touched.isoformat(),
                "note": "the column is the FIRM's server midnight, not the "
                        "trader's local midnight -- those were equal only "
                        "while the server ran GMT+3"})
    return True


def _check_daily(conn: sqlite3.Connection, account_id: int) -> None:
    """Raise -- and clear -- the daily-limit alert. IT DOES NOT ACT.

    `safety.check_limits` would also LOCK the account, and it is called from the
    copier's sync path, never from the factory's heartbeat, which is why a
    -8.26% day passed in silence. This is the monitoring half only: the prop
    side of this system is read-only by construction and a daily breach is a
    number the FIRM confirms, not one to close an account on.

    Keyed per day, so each breached day is ONE alert rather than a single row
    that flickers; and when the window rolls, yesterday's is CLEARED rather
    than left open.

    **Left open was the first version, and it was wrong in two ways that only
    showed up the next morning.** An open critical makes `/health` report
    `degraded` for ever -- the endpoint stops meaning anything -- and
    `notify.enqueue(escalate=True)` re-pushes an uncleared critical on a
    schedule, so a day that ended hours ago would go on buzzing the channel
    indefinitely. The record of a breached day does not need an alert to stay
    open: the row keeps its `raised_at`, its detail and its seen count with
    `cleared_at` filled in, which is what every other condition in this file
    means by over, and the day's real evidence is in `prop_account.day_low_*`
    and the ledger besides.

    The firm's counter resets at the window; so does this.
    """
    acc = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if acc is None:
        return
    # A settled account has no daily line left to watch. Its terminal goes on
    # reporting, so without this the breach came back the second after the
    # settle cleared it, and stayed critical on a closed account.
    if acc["closed_at"] is not None:
        for stale in conn.execute(
                "SELECT dedupe_key FROM alert WHERE kind='hedge_daily_breach' "
                "AND account_id=? AND cleared_at IS NULL",
                (account_id,)).fetchall():
            safety.clear_alert(conn, stale["dedupe_key"])
        return
    room = daily_room(conn, acc)
    if room is None or room["rule_pct"] is None:
        return
    key = f"hedge_daily_breach:{account_id}:{room['day']}"
    # Every breach this account raised on a day that is no longer the current
    # one. The window has rolled, the allowance is fresh, and the condition is
    # over whatever today happens to be doing.
    for stale in conn.execute(
            "SELECT dedupe_key FROM alert WHERE kind='hedge_daily_breach' "
            "AND account_id=? AND cleared_at IS NULL AND dedupe_key<>?",
            (account_id, key)).fetchall():
        safety.clear_alert(conn, stale["dedupe_key"])

    if room["status"] == "breached":
        safety.raise_alert(
            conn, "hedge_daily_breach", "critical",
            f"account #{account_id} is past its {room['rule_pct']:g}% daily "
            f"loss limit for {room['day']}: worst point {room['worst_lost']:,.2f} "
            f"below the day's opening {room['anchor']:,.2f}",
            key, account_id=account_id, detail=room)
    else:
        safety.clear_alert(conn, key)


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

#  How stale a heartbeat may be before the agent counts as gone. Generous
#  against the 5s heartbeat, because a missed ping is not a dead agent.
AGENT_STALE_SECONDS = 30

#: How far apart the two hosts' clocks may be before the guard's cross-host
#: timestamp comparisons are worth a word. A snapshot interval is 5s and the
#: hedge agent polls at 50ms, so a second of skew is already enough to make
#: `_snapshot_covers` answer the wrong way round on a pair opened near a
#: snapshot. Half of that, because a warning is cheap and the failure is not.
CLOCK_SKEW_WARN_MS = 500.0


def _hb(conn: sqlite3.Connection, role: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM factory_heartbeat WHERE role=? "
        "ORDER BY last_ping DESC LIMIT 1", (role,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    try:
        out["facts"] = json.loads(row["facts"]) if row["facts"] else {}
    except (ValueError, TypeError):
        out["facts"] = {}
    return out


def _age(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return (datetime.fromisoformat(now())
                - datetime.fromisoformat(stamp)).total_seconds()
    except ValueError:
        return None


def prop_is_watching(conn: sqlite3.Connection,
                     account_id: int) -> tuple[bool, str]:
    """Is the hedge actually going to see this account's trades?

    **THE CONDITION THAT REPLACED A BAN.** The copier refused a factory
    account in four places, and `fleet.node_bind` gave the reason plainest:

        bind a slave here and the copier trades the hedged prop account. The
        hedge agent is not watching those trades and will not mirror them, so
        they are naked prop exposure moving the very drawdown arithmetic the
        hedge is sized against.

    Read the PREMISE, not the conclusion. The rule exists because the hedge
    agent could not see slave-EA trades. With the prop agent attached to that
    same terminal it can: `roles/prop.py` diffs the full position set every
    tick and does not care who opened a position -- a trade placed by hand, by
    a slave EA, or by anything else is a new row in `positions_get()` and is
    mirrored. So the ban becomes a question, asked per signal.

    **THE BROKER LOGIN IS THE REAL CHECK.** A live `prop` heartbeat proves an
    agent is running; it does not prove it is pointed HERE. An agent left on
    yesterday's demo would report healthy all day while the account it is
    supposedly covering trades unhedged -- which is the exact failure the ban
    existed to prevent, wearing a green light. The login has to match.

    Returns `(ok, why_not)`. `why_not` is empty when ok, and is written to be
    read on a skip row, so it names the thing to go and fix.
    """
    account = conn.execute(
        "SELECT broker_login FROM prop_account WHERE account_id=?",
        (account_id,)).fetchone()
    if account is None:
        return False, f"no account {account_id}"
    want = str(account["broker_login"] or "").strip()
    if not want or want.startswith("pending-"):
        return False, ("account {} has no broker login on file, so there is "
                       "no way to tell whether the prop agent is on it"
                       .format(account_id))

    prop = _hb(conn, "prop")
    if prop is None:
        return False, "no prop agent has ever reported"
    age = _age(prop["last_ping"])
    if age is None or age > fleet.STALE_AFTER_SECONDS:
        return False, ("the prop agent last reported {} ago"
                       .format("never" if age is None
                               else f"{int(age)}s"))
    if not prop["session_alive"]:
        return False, "the prop agent is running but its terminal is down"
    seen = str((prop.get("facts") or {}).get("broker_login") or "").strip()
    if seen != want:
        return False, ("the prop agent is watching login {}, not this "
                       "account's {}".format(seen or "nothing", want))

    hedge = _hb(conn, "hedge")
    if hedge is None:
        return False, "no hedge agent has ever reported"
    h_age = _age(hedge["last_ping"])
    if h_age is None or h_age > fleet.STALE_AFTER_SECONDS:
        return False, ("the hedge agent last reported {} ago"
                       .format("never" if h_age is None else f"{int(h_age)}s"))
    if not hedge["session_alive"]:
        return False, "the hedge agent is running but its terminal is down"

    led = hedger.read_ledger(conn, account_id)
    if led is None:
        return False, f"account {account_id} has no hedge ledger"
    if led["revoked"]:
        return False, "the hedge mandate is revoked"
    if float(led["k_per_percent"] or 0.0) <= 0:
        return False, "K is zero, so nothing would be mirrored"
    return True, ""


def preflight(conn: sqlite3.Connection, account_id: int | None = None) -> dict:
    """Will the next prop trade be hedged, and if not, why not?

    Named PREFLIGHT, not readiness: `state()` already returns a `readiness`
    block and it means something else entirely -- whether Phase 0's exit
    conditions have been met (enough pairs, tight enough basis, a settled
    lineage). That is a question about the EXPERIMENT. This is a question about
    the next five seconds.

    One question, answered from the live system rather than from a config file,
    because every failure this has had looked like something else: a wrong
    header read as "the control host is unreachable", a missing symbol map read
    as a broker error, a settled lineage read as "no usable mandate". Each row
    below is a thing that has actually broken, and each failing row carries the
    fix rather than the symptom.
    """
    rows: list[dict] = []

    def check(key, label, ok, detail, fix="", warn=False, value=""):
        # `warn` means "this will not stop a hedge, but you should see it" --
        # shadow mode, a prop login that can trade, an empty symbol map. It
        # downgrades a pass as well as softening a failure, because a green
        # tick next to "nothing reaches a broker" is how an operator comes to
        # believe they are hedged when they are not.
        #
        # **TWO LENGTHS, BECAUSE THEY ANSWER TWO QUESTIONS.** `value` is the
        # figure -- `1:2000`, `80 pts`, `K 201.99` -- and it is what the card
        # draws on a row that passes. `detail` is the sentence, and it only
        # earns its space when something is wrong. The card drew the sentence
        # on every row for a while, which made twenty passing checks read as
        # twenty paragraphs: the state of a HEALTHY system became the hardest
        # thing on the page to take in, which is the one job a status light
        # has.
        #
        # A row that gives no `value` falls back to its sentence, so a check
        # added later is merely verbose rather than blank.
        state = "bad" if (not ok and not warn) else ("warn" if warn else "ok")
        rows.append({"key": key, "label": label, "state": state,
                     "value": (value or detail), "detail": detail, "fix": fix})

    # **EVERY OPEN CHALLENGE, NOT THE ONE THAT REPORTED LAST.** The rows below
    # asked "the prop agent" about "the live lineage", and with two of each
    # they compared one account's agent with another account's rules -- while
    # the second agent could be dead with nothing here to say so.
    # `account_id` narrows it to one, for an alert about that one.
    lines = _prop_lines(conn, account_id)
    many = len(lines) > 1
    hedge = _hb(conn, "hedge")
    hf = (hedge or {}).get("facts") or {}

    # EVERY row below the agent rows is read out of a heartbeat, and a
    # heartbeat is a photograph, not a window. When the hedge agent stopped,
    # this panel went on reporting its last words in the present tense --
    # "mandate: lineage 10 - K 66.67 - fresh 13s" from a heartbeat that was
    # already seven minutes old. The mandate was not fresh; it was 13s old at
    # the moment the picture was taken.
    #
    # So: age the facts by the age of the heartbeat that carried them, and say
    # when they are a recording rather than a live reading. Reporting a dead
    # agent's state as current is the same failure as the one that made this
    # panel worth building.
    hedge_hb_age = _age(hedge["last_ping"]) if hedge else None
    hedge_stale = bool(hedge_hb_age is not None
                       and hedge_hb_age >= AGENT_STALE_SECONDS)
    as_of = (f" [as of {hedge_hb_age:.0f}s ago - the hedge agent is not "
             f"reporting]" if hedge_stale else "")

    # ---- the two agents ----------------------------------------------------
    for role, hb, acct in [("prop", h, a) for a, h in lines] + [
            ("hedge", hedge, None)]:
        age = _age(hb["last_ping"]) if hb else None
        tail = f":{acct['account_id']}" if many and acct is not None else ""
        name = (f"{role} #{acct['account_id']}" if tail else role)
        key = f"{role}_agent{tail}"
        if hb is None:
            check(key, f"{name} agent", False, "never reported",
                  f"start the {role} agent from the setup window",
                  value="never seen")
        elif age is not None and age >= AGENT_STALE_SECONDS:
            check(key, f"{name} agent", False,
                  f"last seen {age:.0f}s ago",
                  "the agent is not running, or cannot reach this host",
                  value=f"{age:.0f}s ago")
        elif not hb["session_alive"]:
            check(key, f"{name} agent", False,
                  "running, but its terminal is not connected",
                  "check the MT5 terminal is open and logged in",
                  value="no terminal")
        else:
            login = (hb["facts"] or {}).get("broker_login") or "?"
            problem = (hb["facts"] or {}).get("lineage_problem") or ""
            if problem:
                check(key, f"{name} agent", False,
                      f"{hb['node_id']} is not linked to a challenge: "
                      f"{problem}",
                      "Funding Factory - Prop account - Test this account",
                      value="not linked")
            else:
                check(key, f"{name} terminal", True,
                      f"{login} - online", "", value=f"{login} online")

    # **WHOSE CLOCK.** `PairGuard._snapshot_covers` compares `prop_seen_at`,
    # stamped by the PROP host, against `pair.opened_at`, stamped by the HEDGE
    # host -- "was the prop account looked at AFTER this pair existed". Both
    # roles are on one PC today so the comparison is exact and this is inert;
    # it stops being inert the moment either role moves, and the failure is
    # the guard closing a live pair early or never closing a dead one. Neither
    # would look like a clock problem from any other row on this page.
    #
    # `heartbeat()` measures each agent's own stamp against this host's clock,
    # so the difference between the two is the skew that actually matters.
    # Drawn only when it is big enough to reorder events a snapshot apart.
    skews = [((h or {}).get("facts") or {}).get("clock_skew_ms")
             for _a, h in lines]
    skews = [float(s) for s in skews if s is not None]
    mine = ((hedge or {}).get("facts") or {}).get("clock_skew_ms")
    if skews and mine is not None:
        apart = max(abs(s - float(mine)) for s in skews)
        if apart > CLOCK_SKEW_WARN_MS:
            check("clock", "clocks", True,
                  f"the prop and hedge hosts' clocks are {apart:,.0f}ms apart "
                  f"- the guard decides whether a prop leg has gone by "
                  f"comparing one host's timestamp with the other's",
                  "sync both hosts to the same time source (w32tm /resync "
                  "on Windows)",
                  warn=True, value=f"{apart:,.0f}ms apart")

    # NO `prop is read-only` ROW. It used to sit here and it has been removed
    # deliberately: the investor login is belt to `ReadOnly`'s braces, and the
    # braces are the part that holds -- every write path raises inside the prop
    # agent's own process before anything can reach a broker, whatever the
    # credentials are capable of. A full-password login is therefore not a
    # route to a trade, and a row that is permanently amber for a condition
    # that cannot cause one spends attention that the rows below need.
    if hedge and hf.get("trade_allowed") is not None:
        ok = bool(hf["trade_allowed"])
        check("hedge_can_trade", "hedge can trade", ok,
              ("algo trading on" if ok else "trading is NOT allowed") + as_of,
              "" if ok else "turn on Algo Trading in the hedge terminal "
                            "(Tools - Options - Expert Advisors, and the "
                            "toolbar button)",
              value=("algo on" if ok else "algo OFF"))

    # ---- the mandate -------------------------------------------------------
    #
    # Report the lineage the agent's K ACTUALLY BELONGS TO, not the one its
    # config asks for. Those disagreed for two hours on 2026-10-09 and this
    # panel showed the config's answer, so it read "lineage 10" while every
    # hedge was being sized from retired lineage 9's K. See the agent's
    # `Mandates.accept`: mandate versions restart at 1 per lineage, the agent
    # compared them across lineages, and so refused the new one for ever.
    if hedge:
        age_s = hf.get("mandate_age_s")
        # The mandate has gone on ageing since the heartbeat was sent, so a
        # TTL judged on the reported figure alone outlives the mandate itself.
        if age_s is not None and hedge_hb_age:
            age_s = float(age_s) + hedge_hb_age
        ttl = float(hf.get("mandate_ttl_s") or 900.0)
        usable = bool(hf.get("mandate_usable")) and not (
            age_s is not None and age_s > ttl)
        held = str(hf.get("mandate_lineage_id") or "")
        k_held = float(hf.get("k_per_percent") or 0.0)
        if usable and age_s is not None:
            detail = (f"lineage {held or hedge['lineage_id']} - "
                      f"K {k_held:.2f} - {age_s:.0f}s old{as_of}")
            short = f"K {k_held:.2f} \u00b7 L{held or hedge['lineage_id']}"
        elif age_s is not None and age_s > ttl:
            detail = f"mandate is {age_s:.0f}s old, ttl {ttl:.0f}s{as_of}"
            short = f"{age_s:.0f}s old"
        else:
            detail = (hf.get("mandate_why_not") or "no mandate") + as_of
            short = "none"
        check("mandate", "mandate", usable, detail,
              "" if usable else "open a lineage. The agent stands itself down "
                                "when there is none and picks the next one up "
                                "within a refresh, so there is nothing to "
                                "restart unless this persists",
              value=short)

        # **DOES THE AGENT HOLD A CORRECT MANDATE FOR EVERY OPEN
        # LINEAGE?** -- which is the question once there is more than
        # one, and is not the question this check used to ask.
        #
        # It compared the agent's single `mandate_lineage_id` against
        # "the newest open lineage" and went red whenever they differed.
        # For a hedge role serving two lineages that is permanent and
        # meaningless: it holds a mandate for BOTH, `current` is simply
        # whichever it last asked about, and the newest is an arbitrary
        # one of the two. The operator's board sat BLOCKED on
        # "L1 vs L2" with nothing wrong.
        #
        # An agent that does not report the set is an older one, and
        # falls through to the single comparison below unchanged.
        reported = hf.get("mandate_lineages")
        if isinstance(reported, dict) and reported:
            want = {str(m["lineage_id"]): float(m["k_per_percent"] or 0.0)
                    for m in hedger.mandates(conn)}
            missing = [lid for lid in want if lid not in reported]
            wrong = [lid for lid, k in want.items()
                     if lid in reported
                     and abs(float(reported[lid]) - k) > 0.01]
            if missing or wrong:
                bits = []
                if missing:
                    bits.append("holds no mandate for lineage "
                                + ", ".join(sorted(missing)))
                if wrong:
                    bits.append("; ".join(
                        f"lineage {lid} at K {float(reported[lid]):.2f} against "
                        f"the live K {want[lid]:.2f}" for lid in sorted(wrong)))
                check("mandate lineage", "mandate lineage", False,
                      " and ".join(bits),
                      "the agent re-asks every refresh, so a mismatch that "
                      "outlives one interval means it is not running - "
                      "restart it. Over-hedging is the dangerous direction: "
                      "a full max-loss then pays out MORE than the sunk "
                      "cost, which makes failing the challenge profitable",
                      value=f"{len(missing) + len(wrong)} of {len(want)} wrong")
            else:
                check("mandate lineage", "mandate lineage", True,
                      f"the agent holds the live K for all {len(want)} open "
                      f"lineage(s){as_of}", "",
                      value=f"{len(want)} agreed")
            live = None
        else:
            live = hedger.mandate(conn)
        if live and held:
            k_live = float(live.get("k_per_percent") or 0.0)
            agrees = (str(live.get("lineage_id")) == held
                      and abs(k_live - k_held) < 0.01)
            if not agrees:
                ratio = (k_held / k_live) if k_live > 0 else 0.0
                check("mandate lineage", "mandate lineage", False,
                      f"agent is sizing from lineage {held} at K {k_held:.2f}; "
                      f"the live lineage is {live.get('lineage_id')} at "
                      f"K {k_live:.2f}"
                      + (f" - every hedge is {ratio:.1f}x the right size"
                         if ratio > 1.05 else
                         f" - every hedge is {ratio:.2f}x the right size"
                         if 0 < ratio < 0.95 else ""),
                      "the agent re-asks every refresh and drops a stale pin "
                      "by itself, so a mismatch that outlives one interval "
                      "means it is not running - restart it. Over-hedging is "
                      "the dangerous direction: a full max-loss then pays out "
                      "MORE than the sunk cost, which makes failing the "
                      "challenge profitable",
                      value=f"L{held} vs L{live.get('lineage_id')}")
            else:
                check("mandate lineage", "mandate lineage", True,
                      f"agent and host agree on lineage {held}{as_of}", "",
                      value=f"L{held} agreed")

    # ---- the symbol map ----------------------------------------------------
    if hedge:
        unresolved = hf.get("symbols_unresolved") or []
        smap = hf.get("symbol_map") or {}
        if not smap:
            check("symbol_map", "symbol map", True,
                  "empty - both brokers use the same names", "", warn=True,
                  value="not needed")
        elif unresolved:
            check("symbol_map", "symbol map", False,
                  f"{', '.join(unresolved)} does not resolve at the hedge broker",
                  "fix the name in Factory settings - symbol map "
                  "(Exness raw suffixes gold as XAUUSDr)",
                  value=f"{', '.join(unresolved)} unresolved")
        else:
            check("symbol_map", "symbol map", True,
                  " - ".join(f"{a} to {b}" for a, b in sorted(smap.items())), "",
                  # ONE LINE. Two mappings onto the same hedge symbol is the
                  # ordinary case here, and printing both in full wrapped the
                  # row and squeezed its own label down to "m...".
                  value=(" \u00b7 ".join(f"{a}\u2192{b}"
                                    for a, b in sorted(smap.items()))
                         if len(set(smap.values())) != 1 or len(smap) == 1
                         else f"{len(smap)} \u2192 {next(iter(smap.values()))}"))

    for acct, hb in lines:
        pf = (hb or {}).get("facts") or {}
        if not pf.get("watch_symbol") or pf.get("symbol_ok", True):
            continue
        tail = f":{acct['account_id']}" if many and acct is not None else ""
        check("prop_symbol" + tail, "prop symbol" + tail.replace(":", " #"),
              False,
              f"{pf['watch_symbol']} does not exist at the prop broker",
              "a name this broker does not list means the watcher sees no "
              "trades at all and reports nothing wrong",
              value=f"{pf['watch_symbol']} missing")

    # ---- the max-loss line -------------------------------------------------
    #
    # ON SCREEN, BECAUSE THIS IS WHAT WENT UNNOTICED. K = sunk / (MLL% -
    # friction), so a loss of exactly the firm's max-loss returns the sunk cost
    # and the attempt settles at zero -- and past it the hedge returns MORE than
    # was sunk, which makes failing the challenge profitable. The prop agent
    # used to hold its own copy of that percentage in YAML. On 14 Oct the firm
    # said 9% and the agent said 10%, attempt 14 failed at -9.162%, and nothing
    # on any screen said the account was dead.
    #
    # The mandate carries the number now, so this compares what the agent is
    # actually using against the firm's terms for the stage that is running.
    for acct, hb in lines:
        pf = (hb or {}).get("facts") or {}
        if pf.get("max_loss_pct") is None:
            continue
        tail = f":{acct['account_id']}" if many and acct is not None else ""
        mine = float(pf["max_loss_pct"])
        m = (hedger.mandate(conn, int(acct["account_id"]))
             if acct is not None else None) or {}
        theirs = float(m.get("max_loss_points") or 0.0)
        src = pf.get("max_loss_from") or "?"
        stage = m.get("stage") or "stage"
        mlk, mll = "max_loss" + tail, "max loss" + tail.replace(":", " #")
        if theirs <= 0:
            check(mlk, mll, True,
                  f"{mine:.2f}% from {src} - no open attempt to compare with",
                  "", warn=True, value=f"{mine:.2f}%")
        elif abs(mine - theirs) > 0.01:
            check(mlk, mll, False,
                  f"the agent is using {mine:.2f}%, the firm's {stage} limit "
                  f"is {theirs:.2f}%",
                  "restart the prop agent so it takes the line from the "
                  "mandate. A looser line means a blown account goes "
                  "unnoticed; a tighter one closes hedges on a live account",
                  value=f"{mine:.2f}% vs {theirs:.2f}%")
        else:
            check(mlk, mll, True,
                  f"{mine:.2f}% - the firm's {stage} limit, and the line K is "
                  f"sized from", "", value=f"{mine:.2f}%")

    # ---- mode --------------------------------------------------------------
    if hedge:
        pol = hedger.policy(conn)
        executing = bool(hedge["execute"]) and bool(pol["execute"])
        confirm = bool(hf.get("require_confirm")) or bool(pol["require_confirm"])
        if not executing:
            where = ("this host" if not hedge["execute"] else "the dashboard")
            check("mode", "mode", True,
                  f"SHADOW - nothing reaches a broker ({where} says no)",
                  "", warn=True, value="SHADOW")
        else:
            check("mode", "mode", True,
                  "executing" + (" - each hedge waits for a click" if confirm
                                 else " - no confirmation"), "",
                  value="executing" + (" \u00b7 confirm" if confirm else ""))
        check("bus", "transport", True,
              {"direct": "local - prop talks straight to hedge",
               "local": "single process"}.get(
                  hf.get("bus_mode") or "http", "online - via this host"), "",
              value={"direct": "local", "local": "one process"}.get(
                  hf.get("bus_mode") or "http", "via host"))

    # ---- can the hedge account carry it ------------------------------------
    #
    # **THIS ROW USED TO PASS UNCONDITIONALLY.** It printed the equity and the
    # factor, called itself "can the hedge account carry it", and never
    # compared them -- which is the exact failure the docstring above warns
    # about, on the row where it costs the most. It now asks the broker.
    pol_row = hedger.policy(conn)

    # **ASKED FIRST, BECAUSE THE CAPACITY ROWS BELOW DEPEND ON IT.** It used to
    # be computed after them, which is why they could price a hedge at 1:2000
    # in the middle of a window that caps it at 1:200.
    try:
        nw = news.hedge_window(conn, pol_row)
    except Exception as exc:                 # a gate must never 500
        nw = {"enabled": False, "error": str(exc)}
    # The cap Exness publishes for new XAU/XAG around high-impact news. It is
    # named in the news row's fix text and nowhere else: the margin rows ask
    # `order_check`, so if the cap is ever applied to this account it arrives
    # as a measurement rather than as something this host has to predict.
    news_cap = int(_pol(pol_row, "hedge_news_cap_leverage", 200))

    if hedge and hf.get("lots_per_prop_lot"):
        equity = float(hf.get("equity") or 0.0)
        factor = float(hf["lots_per_prop_lot"])
        cur = hf.get("currency") or ""
        per_lot = hf.get("margin_per_prop_lot")
        affordable = hf.get("prop_lots_affordable")
        eff = hf.get("effective_leverage")

        # **NO CAP ARITHMETIC HERE ANY MORE, BECAUSE THE SERVER IS ASKED.**
        #
        # Two wrong versions of this row went out in one afternoon. The first
        # derived the leverage in force by inverting `order_calc_margin`, which
        # is a LOCAL formula -- the terminal dividing notional by the account
        # leverage -- so it could only ever echo the account tier and reported
        # "matches the account tier" inside the window it was written to catch.
        # The second took Exness's published 1:200 cap and priced the float at
        # it, asserting a restriction nobody had observed against a terminal
        # showing 1:2000 in every field.
        #
        # Both were the same mistake: reasoning about the broker instead of
        # asking it. The agent now prices the next hedge with `order_check`,
        # the same call the terminal makes to decide whether to grey out the
        # Buy button -- so a restriction, if one is ever applied to this
        # account, arrives in `margin_per_prop_lot` as a fact. `margin_source`
        # says which answer this is.
        # THREE STATES, NOT TWO. An agent that has not been restarted since
        # `order_check` landed sends no `margin_source` at all, and claiming
        # "priced by the broker's own order check" on its behalf would be the
        # page asserting something it cannot know -- which is the exact fault
        # this whole row exists to stop making.
        source = hf.get("margin_source")
        local_only = (source == "local")
        from_server = (source == "server")

        if not hf.get("margin_priced"):
            # NOT a pass. "We could not ask" and "it is affordable" are
            # opposite readings, and only one of them is safe to draw green.
            check("capacity", "covers", True,
                  f"{equity:,.0f} {cur} - {factor:.4f} hedge lots per prop lot"
                  f" - the broker could not price the margin",
                  "check the hedge symbol resolves and the terminal has a tick",
                  warn=True, value="not priced")
        else:
            ok = float(affordable or 0.0) >= 1.0
            detail = (f"{equity:,.0f} {cur} covers {affordable:.1f} prop "
                      f"lots at {per_lot:,.2f} margin each "
                      f"({factor:.4f} hedge lots per prop lot)"
                      # Only when it is NOT the broker's own answer. "priced
                      # by the broker's order check" on every healthy poll is
                      # a sentence nobody needs to read twice.
                      + ("" if from_server else
                         ". Priced by the TERMINAL's local formula - the "
                         "order check could not be made, and the local one "
                         "cannot see a server-side restriction" if local_only
                         else ". This agent predates the order check; restart "
                              "it"))
            check("capacity", "covers", ok, detail,
                  "the float cannot cover one prop lot at the margin the "
                  "broker is charging right now - add funds, lower the hedge "
                  "ratio, or wait for the restriction to lift",
                  # **NOT AN AMBER FOR PROVENANCE.** Where the figure came
                  # from belongs in the sentence; an amber is for a figure
                  # that is BAD. Lighting the whole header up because the
                  # order check fell back to the local formula warns about
                  # our own plumbing in the place reserved for the broker and
                  # the account, and an operator who sees yellow for that
                  # learns to ignore yellow.
                  value=f"{float(affordable or 0.0):.1f} prop lots")

        # **WOULD THE BROKER TAKE IT?** A separate question from what it
        # would cost, and the one that actually ends in an uncovered prop
        # position: an order can be priced perfectly and still be declined.
        # `order_check` returns the retcode with the figure, so this is known
        # before a send rather than discovered by one. 10019 is "No money",
        # 10018 is "Market closed".
        # ONLY WHEN THE ANSWER IS NO. A row that reads "would accept" on
        # every poll is a line of text that is never once worth reading, and
        # the gate is already green when the broker agrees. A refusal is the
        # whole reason the check is made.
        if hf.get("margin_accepted") is False:
            why = (hf.get("margin_comment") or "").strip() or "declined"
            check("margin_check", "broker", False,
                  f"the broker would REFUSE the next hedge: {why} "
                  f"(retcode {hf.get('margin_retcode')}){as_of}",
                  "this is the broker's own verdict on the exact order the "
                  "agent would send - a refusal here is a prop trade that "
                  "will go uncovered",
                  value=f"REFUSED - {why}")

        # The account's own tier. It does not move for a news window -- if
        # Exness caps, it caps the symbol's requirement server-side and leaves
        # this reporting 2000 -- so this is here to catch a broker-side change
        # to the ACCOUNT, which has no other way of being seen.
        lev = int(hf.get("leverage") or 0)
        floor = int(_pol(pol_row, "hedge_min_leverage", 2000))
        if lev:
            # **TWO ROWS IN THIS TILE, AND ONLY EVER TWO.** The account's
            # own tier, and the leverage the next hedge would actually get.
            # A third ("charged on open", the margin already held) and a
            # fourth (the broker's accept/refuse verdict) were both here for
            # an afternoon, and three or four leverages on one card is not a
            # status light -- it is a puzzle. The verdict earns its place only
            # when the answer is NO; the margin already held is on the Hedge
            # tab where the open pair is.
            check("leverage", "account", lev >= floor,
                  f"1:{lev}" + ("" if lev >= floor else f" - below 1:{floor}"),
                  f"the account tier changed; one prop lot now needs "
                  f"{'more' if lev < floor else 'the usual'} margin",
                  warn=lev < floor, value=f"1:{lev}")
        # **THE LEVERAGE THE NEXT HEDGE WOULD ACTUALLY GET**, recovered by
        # inverting the margin the broker's own order check just returned:
        # notional / margin. One number, from the one place that knows.
        if eff:
            restricted = bool(lev and int(eff) < lev * 0.9)
            check("restriction", "leverage in force", not restricted,
                  f"1:{int(eff)} - what the next hedge would be opened at"
                  + (f", RESTRICTED from the account's 1:{lev}"
                     if restricted else "")
                  + ("" if from_server else
                     ". Worked out by the terminal, not the broker - restart "
                     "the hedge agent" if not local_only else
                     ". The broker's order check could not be made, so this "
                     "is the terminal's own arithmetic and cannot show a "
                     "server-side restriction"),
                  "a news window, the daily break or the weekend rule - the "
                  "hedge is sized the same but costs more to open",
                  warn=restricted,          # provenance is not a warning
                  value=f"1:{int(eff)}")

        # **WHAT THE FLOAT CARRIES, AS OPPOSED TO WHAT IT CAN OPEN.**
        #
        # The `covers` row above is about MARGIN: can the next hedge be
        # opened. This is about SURVIVAL: how far the instrument can move
        # against the whole book before the float is gone. They are different
        # questions and the second one has never been asked anywhere -- the
        # row literally called "can the hedge account carry it" printed the
        # equity and the factor and passed unconditionally.
        #
        # **DRAWN ONLY WHEN THE BOOK IS PAST IT.** A fourth permanent line in
        # this tile is a line nobody reads, and the healthy answer is already
        # carried by `covers`. Same rule as the broker-refusal row above it:
        # it earns its space when the answer is no.
        # **THIS HOST'S OWN NUMBER, NOT THE AGENT'S ECHO OF IT.** The
        # ceiling is derived here, shipped on the mandate, and reported back
        # in the heartbeat -- so reading it off `hf` would make the row
        # silent against an agent that has not been restarted, which is the
        # one state in which this question most wants answering.
        _cap = hedger.capacity_lots(conn)
        cap_lots = _cap["lots"]
        held_lots = float(_cap.get("open_lots") or 0.0)
        to_zero = _cap.get("dollars_to_zero")
        # **THREE READINGS, AND THE MIDDLE ONE IS THE USEFUL WARNING.** Past
        # the ceiling is a failure. One more prop lot taking it past is an
        # amber, because that is the state you can still do something about
        # and the one this row exists to catch before it becomes the first.
        # Comfortably inside draws nothing at all.
        #
        # One prop lot is the unit for the same reason `covers` uses it: it is
        # the size a person can reason about, and the real next trade's size
        # is not knowable from here.
        # The same deadband the alert uses -- see `_float_is_thin`. Without
        # it the chip flickered red and green every five seconds beside an
        # alert that was doing the same thing, and neither agreed with the
        # other at any given moment.
        over = _float_is_thin(conn, _cap)
        next_total = round(held_lots + factor, 2)
        close_to = (bool(cap_lots) and not over
                    and next_total > float(cap_lots))
        money = _thin_words(_cap)
        if money is not None:
            close_to = False            # a "next lot" is not a money unit
        if over and money is not None:
            check("float", "float", False, money[0] + as_of,
                  "the hedge account is the safety net and it is thinner "
                  "than the book it carries. A liquidation closes EVERY "
                  "hedge at once and leaves every prop trade naked together "
                  "- add funds, or lower the hedge ratio",
                  value=money[1])
        elif over or close_to:
            room = (f"{held_lots:.2f} hedge lots are open against a float "
                    f"that carries {float(cap_lots):.2f}" if over else
                    f"{held_lots:.2f} of {float(cap_lots):.2f} hedge lots are "
                    f"open, and one more prop lot would make it "
                    f"{next_total:.2f}")
            check("float", "float", not over,
                  room
                  + (f" - ${float(to_zero):,.2f} of adverse movement takes "
                     f"the float to zero" if to_zero else "") + as_of,
                  "the hedge account is the safety net and it is thinner "
                  "than the book it carries. A liquidation closes EVERY "
                  "hedge at once and leaves every prop trade naked together "
                  "- add funds, or lower the hedge ratio",
                  warn=close_to,
                  value=f"{held_lots:.2f} of {float(cap_lots):.2f} lots")

        # Margin level: the number the broker liquidates on.
        lvl = hf.get("margin_level")
        if lvl is not None:
            warn_at = float(_pol(pol_row, "hedge_margin_level_warn", 300.0))
            bad_at = float(_pol(pol_row, "hedge_margin_level_bad", 150.0))
            check("margin_level", "margin level", float(lvl) >= bad_at,
                  f"{float(lvl):,.0f}%",
                  "the float is close to a stop-out; a liquidation closes "
                  "EVERY hedge at once and leaves every prop trade naked",
                  warn=bad_at <= float(lvl) < warn_at,
                  value=f"{float(lvl):,.0f}%")

    # ---- a live hedge with no mirrored exit --------------------------------
    #
    # `hedge_tp = prop_sl` is what lets the hedge self-terminate AT THE BROKER
    # if the agent dies, and `hedge_sl`/`hedge_tp` were NULL on 57 of 57 pairs
    # ever recorded: the question has never been answerable. See
    # `_check_unbracketed`, which is this same reading as an alert -- including
    # why the condition is `prop_sl IS NULL` and not `hedge_tp IS NULL`. The
    # second one fired on a perfectly bracketed pair four minutes after this
    # shipped, because it measured this host's column rather than the mirror.
    #
    # Only when there is one. A row saying "all bracketed" on every poll is
    # one nobody reads, and this account's pairs acquire their brackets within
    # seconds of opening.
    try:
        bare = conn.execute("""
            SELECT COUNT(*) n FROM hedge_position
             WHERE state IN ('pending','open') AND hedge_ticket IS NOT NULL
               AND prop_sl IS NULL
        """).fetchone()["n"]
    except Exception:
        bare = 0
    if bare:
        check("brackets", "mirrored exit", True,
              f"{bare} live hedge(s) carry no mirrored exit - the prop trade "
              f"has no stop, so there is nothing to mirror. The hedge is the "
              f"right size and side; what is missing is the exit that fires "
              f"without this system being alive",
              "set a stop on the prop trade and the mirror follows within "
              "one poll",
              warn=True, value=f"{bare} unbracketed")

    # ---- is the hedge broker restricting leverage right now ----------------
    #
    # `nw` was computed at the top of the capacity section -- the rows there
    # price the float at the cap and need it first.
    if nw.get("enabled"):
        if nw.get("blocked"):
            titles = ", ".join(e["title"] for e in
                               (nw["window"]["events"] or [])[:2]) or "a release"
            # **THE DESK'S CLOCK, NOT THE SERVER'S.** This said "until 18:40
            # UTC" on a screen where every other time is Riyadh, so the one
            # number telling you how long to wait was the only one three hours
            # out. See `db.local_hhmm`: the page converts timestamps, but a
            # clock time baked into a sentence has already lost the chance.
            until = db.local_hhmm(nw["window"]["to"])
            # **A WARNING, NOT A BLOCKER, BECAUSE IT BLOCKS NOTHING.** The
            # router gates on `news.guard` -- the firm's rule -- and the agent
            # gates on what the broker says it will take, asked through
            # `order_check`. This row is the calendar's opinion about leverage,
            # and the one time it was measured, on 28 Oct, the cap it predicts
            # was not applied at all: a hedge filled 2.5 minutes before the
            # FOMC statement at 1:2000.
            #
            # Drawn red it turned the gate light to BLOCKED eight times on
            # 18 Nov -- seven of them for speeches in currencies this fleet
            # does not trade -- and `_check_gate` escalated each one to a
            # critical whenever a prop position happened to be open. A red
            # light that stops nothing, seven times a day, is how an operator
            # learns to ignore red.
            check("news", "news window", True,
                  f"inside a news window ({titles}) until "
                  f"{until} {db.DISPLAY_TZ_LABEL}",
                  f"spreads widen, and Exness publishes a 1:{news_cap} cap "
                  "on new gold around these. The margin rows ask the broker "
                  "directly, so if the cap is applied it shows up there as a "
                  "fact - it was not applied on 28 Oct",
                  warn=True, value=f"window until {until}")
        elif nw.get("minutes_to_next") is not None and nw["minutes_to_next"] <= 60:
            nxt = nw.get("next") or {}
            check("news", "news window", True,
                  f"{nw['minutes_to_next']:.0f} min until the window opens "
                  f"({nxt.get('title') or 'a release'})",
                  "size down or get the hedge in before the window", warn=True,
                  value=f"opens in {nw['minutes_to_next']:.0f}m")
        else:
            nxt = nw.get("next") or {}
            when = (f"next in {nw['minutes_to_next']:.0f} min"
                    if nw.get("minutes_to_next") is not None else "nothing ahead")
            check("news", "news window", True,
                  f"clear - {when}" + (f" ({nxt.get('title')})" if nxt else ""),
                  "", value=("clear" if nw.get("minutes_to_next") is None
                             else f"clear \u00b7 {nw['minutes_to_next']:.0f}m"))
        if nw.get("stale"):
            check("news_feed", "news calendar", True,
                  f"last refreshed "
                  f"{db.local_stamp(nw.get('last_refresh')) or 'never'}"
                  f" {db.DISPLAY_TZ_LABEL} - cannot see the window",
                  "the calendar is stale, so 'clear' means 'unknown'",
                  warn=True, value="stale")

    # ---- what a trade taken RIGHT NOW would run into ------------------------
    #
    # Everything above asks whether the hedge can be PLACED. These ask whether
    # placing it is walking into something -- a day that is already lost, a
    # max-loss line close enough that one trade reaches it, a book too wide to
    # cross, a venue that is shut on one side and open on the other. None of
    # them stops anybody: the prop side is read-only and this is a monitor.
    for i, (acct, hb) in enumerate(lines or [(None, None)]):
        _trading_rows(conn, check, hf, (hb or {}).get("facts") or {}, acct,
                      f":{acct['account_id']}" if many else "", venue=(i == 0))

    worst = "bad" if any(r["state"] == "bad" for r in rows) else (
        "warn" if any(r["state"] == "warn" for r in rows) else "ok")
    return {"state": worst, "rows": rows,
            "ready": worst != "bad",
            "gate": _gate(rows, hedger.policy(conn)),
            "checked_at": now()}


#: Which preflight rows belong to which chip on the header strip, in the order
#: they are drawn. A row not named here still counts towards the overall state
#: -- it joins `system` -- so adding a check can never make the light quieter
#: than the rows it is summarising.
GATE_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # `margin_check` leads when it is there at all: it only appears when the
    # broker says no, and that outranks anything about the price.
    # `float` sits with the margin rows and only appears when the book is
    # past what the float carries -- see the row itself for why it is not a
    # permanent fourth line.
    ("capacity", "margin", ("margin_check", "float", "capacity",
                            "margin_level")),
    # TWO ROWS. The leverage in force, and the account's own tier.
    ("leverage", "leverage", ("restriction", "leverage")),
    ("news", "news", ("news", "news_feed")),
    ("venue", "venue", ("venue", "spread")),
    ("daily", "daily loss", ("daily_loss", "max_loss_room")),
    ("risk", "risk", ("risk_size",)),
    ("agents", "agents", ("prop_agent", "hedge_agent", "prop_terminal",
                          "hedge_terminal", "hedge_can_trade", "clock")),
    ("mandate", "mandate", ("mandate", "mandate lineage", "max_loss")),
    ("symbol", "symbol", ("symbol_map", "prop_symbol")),
    ("pairs", "pairs", ("naked", "unhedged", "brackets", "drift")),
    ("mode", "mode", ("mode", "bus")),
)


def _check_gate(conn: sqlite3.Connection, account_id: int,
                open_tickets) -> None:
    """Raise when the hedge gate is shut WHILE a prop position is open.

    **A LIGHT NOBODY IS LOOKING AT IS NOT A CONTROL.** The strip answers the
    question the moment you ask it; this is what asks on your behalf. The
    condition it exists for is the one that does not announce itself -- a news
    window opens, the broker's margin for new gold goes to 1:200, and the
    gate turns red while the screen is closed and a prop position is running.

    Only with something ON THE LINE. A blocked gate over a flat account is
    information, not an emergency, and waking somebody for it is how an alert
    stops being read. Cleared the moment the gate reopens, so this cannot
    become another permanently-ringing critical.
    """
    key = f"hedge_gate_blocked:{account_id}"
    if not open_tickets:
        safety.clear_alert(conn, key)
        return
    try:
        gate = preflight(conn, account_id)["gate"]
    except Exception:
        return                      # a monitor must never break the pipeline
    if gate["state"] != "blocked":
        safety.clear_alert(conn, key)
        return
    safety.raise_alert(
        conn, "hedge_gate_blocked", "critical",
        f"the hedge gate is BLOCKED with {len(open_tickets)} prop position(s) "
        f"open - {gate['headline']}",
        key, account_id=account_id,
        detail={"headline": gate["headline"],
                "blockers": [{"label": g["label"], "detail": g["detail"],
                              "fix": g["fix"]}
                             for g in gate["groups"] if g["state"] == "bad"],
                "open_tickets": list(open_tickets),
                "note": "the factory cannot close a prop position. This says "
                        "the next one will not be hedged, and why."})


def _prop_lines(conn: sqlite3.Connection,
                account_id: int | None = None) -> list[tuple]:
    """(account, its own agent's heartbeat) for every open lineage.

    Matched on the login first -- what the terminal IS -- then on the lineage
    the agent says it is on. With nothing open the newest agent still shows,
    against no account.
    """
    beats = []
    for r in conn.execute("SELECT * FROM factory_heartbeat WHERE role='prop' "
                          "ORDER BY last_ping DESC"):
        d = dict(r)
        try:
            d["facts"] = json.loads(d["facts"] or "{}")
        except (ValueError, TypeError):
            d["facts"] = {}
        beats.append(d)
    ids = hedger.open_lineages(conn)
    if account_id is not None:
        ids = [i for i in ids if i == int(account_id)]
    if not ids:
        return [(None, beats[0])] if beats and account_id is None else [
            (None, None)]
    out, used = [], set()
    for i in ids:
        a = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                         (i,)).fetchone()
        login = str(a["broker_login"] or "")
        hit = next((b for b in beats if login
                    and str(b["facts"].get("broker_login") or "") == login),
                   None)
        hit = hit or next((b for b in beats if b["node_id"] not in used
                           and str(b["facts"].get("lineage") or "") == str(i)),
                          None)
        hit = hit or next((b for b in beats if b["node_id"] not in used
                           and str(b["lineage_id"] or "") == str(i)), None)
        # One challenge and one agent need no matching; that is every box
        # before multi-hedge, where the config says `auto`.
        if hit is None and len(hedger.open_lineages(conn)) == 1 and beats:
            hit = beats[0]
        if hit is not None:
            used.add(hit["node_id"])
        out.append((a, hit))
    return out


def _trading_rows(conn: sqlite3.Connection, check, hf: dict, pf: dict,
                  account, tail: str = "", venue: bool = True) -> None:
    """The conditions that make a trade EXPENSIVE rather than impossible.

    Split out because they answer a different question from the rows above.
    Those ask *can the hedge be placed*; these ask *is now a bad moment to be
    opening anything*, which is the question the operator is actually holding
    in their head when they glance at a light before clicking buy.

    **NONE OF THEM BLOCKS ANYTHING.** The prop side is read-only by
    construction and this host has never been able to place or close a prop
    order. A red row here is a sentence addressed to a person.
    """
    # One lineage's lines, then -- once -- what they share: the hedge venue.
    said = check

    def check(key, label, *a, **k):
        said(key + tail, label + tail.replace(":", " #"), *a, **k)

    # -- the day's loss line, which is closer than the max loss and resets ----
    #
    # An attempt has three ways to die and the daily limit is the one nearest
    # to hand: it is measured from the day's own opening figure, not from the
    # starting balance, and it resets every night. A breach means the firm has
    # already counted this day as failed -- so a trade taken now is risking an
    # account whose day is gone, and a winning one does not give it back.
    if account is not None:
        try:
            room = daily_room(conn, account)
        except Exception:
            room = None
        if room and room.get("rule_pct") is not None:
            st = str(room.get("status") or "ok")
            why = str(room.get("why") or "")
            # The money still standing between the account and a failed day.
            # `why` spells out the arithmetic -- the allowance, what was banked
            # today, the price the day fails at -- and that sentence is worth
            # reading once, when it is red. The figure is worth a glance always.
            left = room.get("left")
            short = (f"{float(left):,.0f} left" if left is not None
                     else f"{st}")
            if st == "breached":
                check("daily_loss", "daily loss", False, why,
                      "the firm counts this day as failed - a trade now risks "
                      "an account that has already lost the day",
                      value="day LOST")
            elif st in ("danger", "warn"):
                check("daily_loss", "daily loss", True, why,
                      "most of today's allowance is gone; one more loser "
                      "reaches the line", warn=True, value=short)
            elif st == "stale":
                check("daily_loss", "daily loss", True, why,
                      "these figures are as old as the prop agent's last "
                      "heartbeat", warn=True, value=short)
            else:
                check("daily_loss", "daily loss", True, why, "", value=short)

        # -- the size of one trade against the lines it can cross ------------
        #
        # K is sized so a fall to the MAX-LOSS line returns the fee. One loss
        # bigger than the daily limit fails the account at the daily line
        # first, short of max loss, so the hedge returns only that share of
        # the fee. 9 Dec: 5% risk against a 2.5% daily limit -- half the fee.
        frow = conn.execute("SELECT daily_loss_pct FROM firm WHERE firm_id=?",
                            (account["firm_id"],)).fetchone()
        risk = float(_col_or(account, "risk_pct", 0.0) or 0.0)
        daily = float((frow["daily_loss_pct"] if frow else 0.0) or 0.0)
        if risk > 0:
            if daily > 0 and risk >= daily - 1e-9:
                check("risk_size", "risk", True,
                      "one loss fails the daily limit first - the hedge "
                      "returns only part of the fee",
                      f"keep risk under {daily:g}%", warn=True,
                      value=f"{risk:g}% > {daily:g}% day")
            else:
                check("risk_size", "risk", True,
                      f"{risk:g}% per trade"
                      + (f", inside the {daily:g}% daily limit" if daily else ""),
                      "", value=f"{risk:g}%")

        # -- and the line the whole model is sized against -------------------
        #
        # K = sunk / (MLL% - friction), so the max-loss line is the number the
        # hedge is built to return AT. Within one trade of it, the next trade
        # is the one that decides the attempt.
        #
        # Derived here rather than read off a column, from the two numbers that
        # already cross the wire: the prop agent's own breach percentage (which
        # it takes from the control host's firm terms, so there is only ever
        # one of them) and the account's equity against what it started at.
        left = None
        try:
            mll = float(pf.get("max_loss_pct") or 0.0)
            start = float(account["starting_balance"] or 0.0)
            equity = float(account["equity"] or 0.0)
            if mll > 0 and start > 0 and equity > 0:
                floor_at = start * (1.0 - mll / 100.0)
                left = (equity - floor_at) / start * 100.0
        except Exception:
            left = None
        if left is not None:
            check("max_loss_room", "room to max loss", left > 0.5,
                  f"{left:.2f}% left before the attempt fails",
                  "one more loser can end the attempt - this is the line K is "
                  "sized to return at",
                  warn=0.5 < left <= 1.5, value=f"{left:.2f}% left")

    if not venue:
        return
    check = said

    # -- is the hedge venue actually open ------------------------------------
    #
    # The two brokers keep their own session calendars, and they do not have to
    # agree. A prop market that is open while the hedge market is shut is the
    # worst shape this system has: the trade can be taken and cannot be covered,
    # and nothing upstream would say so.
    if hf.get("symbol_tradable") is False:
        check("venue", "hedge venue", False,
              f"{hf.get('hedge_symbol') or 'the hedge symbol'} is not tradable "
              f"at the broker right now",
              "the hedge market is shut or the symbol is disabled - a prop "
              "trade taken now cannot be covered until it opens",
              value="SHUT")

    # -- how wide the book is ------------------------------------------------
    #
    # Entry basis is the number the whole economic model is calibrated on, and
    # at a session open or a release the raw spread goes from a few points to
    # hundreds. Crossing it is basis paid before the market has done anything.
    spread = hf.get("spread_points")
    if spread is not None:
        try:
            limit = float(hedger.policy(conn)["basis_alert_points"])
        except Exception:
            limit = 400.0
        check("spread", "hedge spread", float(spread) <= limit,
              f"{float(spread):,.0f} pts",
              f"the book is wider than the {limit:,.0f}-point basis line - a "
              f"market hedge pays that before the trade has moved",
              warn=limit * 0.5 < float(spread) <= limit,
              value=f"{float(spread):,.0f} pts")

    # NO `open alerts` OR `ledger agrees` ROW. Both were tried here and both
    # are removed deliberately.
    #
    # The gate answers one question -- will the next prop trade be hedged --
    # and it has to be answerable in a glance. Mirroring the alert feed onto it
    # makes it a second copy of the Log tab, where every condition appears
    # twice and the ones with their own rows appear twice on the same row. The
    # alert feed is already pushed, already escalated and already badged; it
    # does not need a chip.
    #
    # The ledger is the clearer case: a drift between the books and the broker
    # is a BOOKKEEPING fault. It does not change whether the hedge goes out,
    # what size it is, or whether it covers the trade -- K is frozen from the
    # sunk cost, not from the float's balance. It belongs on the Hedge tab,
    # where it is fixed, and it was only ever on the gate because it happened
    # to be the alert that was open when the gate was built.


def _hedge_gate(conn: sqlite3.Connection) -> dict:
    """The gate for the dashboard poll. Never raises.

    A light that can 500 the payload it rides on would take the whole
    dashboard down with it -- which is a worse failure than the one it is
    there to report, because at least a blocked hedge is visible.
    """
    try:
        return preflight(conn)["gate"]
    except Exception as exc:
        return {"state": "blocked", "words": "UNKNOWN",
                "headline": f"the gate could not be computed: {exc}",
                "blockers": 1, "warnings": 0, "groups": []}


def _gate(rows: list[dict], pol) -> dict:
    """The header strip's whole payload: one light, and a chip per group.

    **FOUR STATES, NOT TWO.** `shadow` is its own colour because it is a
    deliberate, correct configuration: drawing it red teaches the operator to
    ignore red, and drawing it green is the thing `preflight`'s own docstring
    calls out -- a green tick beside "nothing reaches a broker" is how you come
    to believe you are hedged when you are not.

    The headline names the single worst blocker WITH ITS NUMBER, because
    "blocked" on its own sends you looking through eight panels for something
    the row already knows.
    """
    claimed = {k for _, _, keys in GATE_GROUPS for k in keys}

    # **ONE ACCOUNT'S BAD DAY IS NOT THE FACTORY'S.** A row keyed
    # `daily_loss:2` is about account 2 alone. When it was red the whole strip
    # read BLOCKED, while #3, #4 and #5 could trade and be hedged perfectly
    # well (9 Dec: #2 lost its day, the light went red for everyone). Such a
    # row now takes its ACCOUNT out, not the factory: the row stays red so the
    # account's own trouble is plain, its chip goes amber, and the light reads
    # BLOCKED only when a shared check fails or every account is out.
    def acct_of(r):
        tail = r["key"].split(":", 1)
        return tail[1] if len(tail) == 2 and tail[1].isdigit() else None
    accounts = {a for a in map(acct_of, rows) if a}
    out = sorted({acct_of(r) for r in rows
                  if r["state"] == "bad" and acct_of(r)}, key=int)
    all_out = bool(accounts) and set(out) == accounts

    def stops(r):
        """Does this red row stop the whole factory?"""
        return r["state"] == "bad" and (acct_of(r) is None or all_out)

    def tone(rs):
        return ("bad" if any(stops(r) for r in rs)
                else "warn" if any(r["state"] in ("bad", "warn") for r in rs)
                else "ok")

    groups = []
    for key, label, members in GATE_GROUPS:
        # `daily_loss:2` is `daily_loss` for lineage 2.
        mine = [r for m in members for r in rows
                if r["key"].split(":")[0] == m]
        if key == "pairs" and not mine:
            # Nothing to say is the healthy reading here: no naked pair, no
            # unhedged pair, no drift. Say it, rather than leaving a hole in a
            # row whose whole value is that it is always the same shape.
            groups.append({"key": key, "label": label, "state": "ok",
                           "value": "all hedged",
                           "detail": "every live pair is hedged", "fix": "",
                           "rows": []})
            continue
        if not mine:
            continue
        state = tone(mine)
        lead = next((r for r in mine if r["state"] == "bad"), None)             or next((r for r in mine if r["state"] == state), mine[0])
        groups.append({"key": key, "label": label, "state": state,
                       "value": lead.get("value") or lead.get("detail") or "",
                       "detail": lead.get("detail") or "",
                       "fix": lead.get("fix") or "",
                       "rows": mine})

    extra = [r for r in rows if r["key"].split(":")[0] not in claimed]
    if extra:
        state = tone(extra)
        lead = next((r for r in extra if r["state"] == "bad"), None)             or next((r for r in extra if r["state"] == state), extra[0])
        groups.append({"key": "system", "label": "system", "state": state,
                       "value": lead.get("value") or lead.get("detail") or "",
                       "detail": lead.get("detail") or "",
                       "fix": lead.get("fix") or "", "rows": extra})

    blockers = [r for r in rows if stops(r)]
    benched = [r for r in rows if r["state"] == "bad" and not stops(r)]
    warnings = [r for r in rows if r["state"] == "warn"]
    shadow = not bool(_pol(pol, "execute", 0))

    if blockers:
        state, words = "blocked", "BLOCKED"
        headline = (f"{blockers[0]['label']}: "
                    f"{blockers[0].get('value') or blockers[0]['detail']}")
    elif benched:
        # The factory runs; named accounts sit out. Said before shadow and
        # before ordinary warnings, because it is the thing to know first.
        state, words = ("shadow", "SHADOW") if shadow else ("degraded", "READY")
        b = benched[0]
        headline = (f"{', '.join('#' + a for a in out)} out - "
                    f"{b['label']}: {b.get('value') or b['detail']}"
                    f" - the others can trade")
    elif shadow:
        state, words = "shadow", "SHADOW"
        headline = "nothing reaches a broker - arm the factory to go live"
    elif warnings:
        state, words = "degraded", "READY"
        headline = (f"{len(warnings)} warning"
                    f"{'s' if len(warnings) != 1 else ''}: "
                    f"{warnings[0]['label']} - "
                    f"{warnings[0].get('value') or warnings[0]['detail']}")
    else:
        state, words = "ready", "HEDGING READY"
        headline = "the next prop trade will be hedged"

    return {"state": state, "words": words, "headline": headline,
            "blockers": len(blockers), "warnings": len(warnings),
            "out": [int(a) for a in out], "groups": groups}


def _pol(pol, column: str, fallback):
    """A policy column that may predate its migration.

    `sqlite3.Row` raises on a column its SELECT did not carry rather than
    returning None -- the same reason `news.settings` and `router._policy_get`
    exist.
    """
    try:
        keys = set(pol.keys()) if hasattr(pol, "keys") else set()
        raw = pol[column] if column in keys else None
    except Exception:
        raw = None
    return fallback if raw is None else raw


# ---------------------------------------------------------------------------
# Dashboard payload
# ---------------------------------------------------------------------------

#: The buttons, as the operator sees them. Named rather than pasted inline so
#: a sentence that says "press X" and the button it means cannot come apart,
#: and written as code points so the source stays ASCII -- this file is read
#: and patched by tooling that has mangled a glyph before.
_UP = chr(0x25B2)           # book the stage
_DOWN = chr(0x25BC)         # settle a blown attempt
_BAG = chr(0x1F4B0)         # take the payout
_PLUS = chr(0xFF0B)         # buy the next challenge (fullwidth plus)


def next_step(conn: sqlite3.Connection, lineage: dict | None,
              daily: dict | None, pol: dict, others=(),
              lineage_only: bool = False) -> list[dict]:
    """**WHAT TO DO NEXT, IN ORDER, FROM ONE PLACE.**

    The turnaround between one attempt and the next is the most repeated
    operation here -- twenty of them in three weeks, three on 28 Oct inside
    two hours -- and until now it existed only in the operator's head:

        settle the attempt -> pull the hedge profit back -> reset the account
        at the broker -> buy the next challenge

    Four steps across three systems, and this dashboard owned three of them
    behind four unrelated buttons that look identical whether it is their
    turn or not. Nothing knew they belonged to one cycle, so nothing could
    say "you settled it twenty minutes ago and never pulled the profit".

    **ONE FUNCTION, AND EVERYTHING ELSE READS IT.** The badge in the header
    and the glow on a button both come from this list, so a new path is one
    entry here rather than a condition copied into three renderers that then
    drift apart. That drift is a fault this repository has shipped more than
    once: a light computed from one column while the sentence beside it was
    computed from another.

    **IT IS A POINTER AND NEVER AN ACTION.** Nothing here closes, settles,
    transfers or buys. It says what to look at, in the order the work
    actually happens, and the operator presses the button.

    The order IS the order of the work, so the list doubles as the checklist
    for the cycle -- with an attempt just settled it reads "pull the profit,
    then buy the next challenge", and each line goes as it is done.
    """
    steps: list[dict] = []

    # **A STEP SAYS WHOSE IT IS.** The list was computed for the newest
    # lineage alone and the buttons beside whichever one is on screen wore
    # its glow: account 3's "book the stage" lit on accounts 1 and 2, which
    # needed settling and were never mentioned. `others` is every other open
    # lineage as `(lineage, daily)`.
    def step(sid, urgency, title, what, tab=None, button=None,
             hedge_account_id=None):
        steps.append({"id": sid, "urgency": urgency, "title": title,
                      "what": what, "tab": tab, "button": button,
                      "account_id": (int(lineage["account_id"])
                                     if lineage and not money[0] else None),
                      "hedge_account_id": hedge_account_id})
    money = [False]

    target = float(pol.get("hedge_float_target") or 0.0)
    dead_margin = float(pol.get("lineage_dead_margin_pct") or 0.0)

    # ---- 1. THE CARD IS NOT A READING ------------------------------------
    #
    # Ranked above everything, a dead account included, because every other
    # figure on the page is the opening books rather than something the
    # broker said -- so every judgement made from them is provisional.
    # `fleet.roll_the_day` freezes a snapshot that disagrees with books
    # nothing could have changed: the terminal still showing the PREVIOUS
    # stage, in the minutes between passing one and resetting the account.
    # See the comment there for the day it anchored a new stage at the old
    # one's closing balance and called it failed by 9.25%.
    if lineage and daily and daily.get("awaiting_broker"):
        seen = daily.get("unproven_reading")
        opened = float(lineage.get("balance") or 0.0)
        seen_txt = "" if seen is None else format(float(seen), ",.2f")
        step("broker_reset", "now", "Reset the account at the broker",
             "The terminal is still reporting " + seen_txt + ", which this "
             "stage cannot have produced, so the reading is being ignored "
             "and every figure on the card is the opening books. Set account "
             + str(lineage["account_id"]) + " back to " + format(opened, ",.2f")
             + " at the broker; it clears itself on the next snapshot that "
             "agrees.",
             tab="factory")

    # ---- 1b. THE ACCOUNT IS HELD BACK AFTER A REFUSAL -------------------
    #
    # Ranked with the readings rather than with the settlement steps: it is
    # not something to DO to the attempt, it is a state the attempt is in
    # that nothing else on the card would say. A locked account looks
    # exactly like a quiet one.
    if lineage and lineage.get("routing_lock_reason") == safety.REFUSAL_LOCK_REASON:
        step("refusal_hold", "now", "Held back after a refused hedge",
             "The hedge agent refused to mirror a prop trade, so account "
             + str(lineage["account_id"]) + " was held back -- whatever "
             "refused that mirror is still true for the next trade. Find it "
             "on the gate, fix it, then release the account. Any position "
             "already open is untouched and is yours to deal with.",
             tab="factory")

    if lineage and lineage.get("routing_lock_reason") == safety.FLOAT_SHORT_LOCK_REASON:
        step("float_short", "soon", "The float is short",
             "The reservations do not fit in the hedge account, so account "
             + str(lineage["account_id"]) + " is held from anything new. "
             "Trades are still hedged. Open Hedge to see who reserves what; "
             "the hold lifts itself when it fits.",
             tab="factory")

    # ---- 2. THE ATTEMPT IS OVER, ONE WAY OR THE OTHER --------------------
    if lineage:
        to_fail = float(lineage.get("to_max_loss_pct") or 0.0)
        to_target = float(lineage.get("to_target_pct") or 0.0)
        day_gone = bool(daily and daily.get("breached"))
        tgt = float(lineage.get("target_pct") or 0.0)
        # **A BREACHED DAY DOES NOT SETTLE THE ATTEMPT HERE, and it used to.**
        #
        # 5 Nov, account 36: equity 108,214.50 against a 108,000 target -- the
        # stage was PASSED -- while the day's worst tick had been 7,923.50
        # down, past a 5,000 line, hours earlier. The card went red, the hint
        # read "FAILED - the day is lost", and the glow sat on the button that
        # writes `blown`. One press and a passed stage would have been settled
        # as a failure, the lineage closed, the fee written off and the hedge
        # profit pulled -- on an account the firm's own dashboard shows at
        # +8.2%.
        #
        # The max-loss line is this host's to judge: it is a price, the books
        # are its own, and crossing it is permanent. The DAILY line is not.
        # It is reconstructed from `day_low_equity`, a MIN over raw terminal
        # ticks, so one bad print from the feed fails the day for the rest of
        # it and nothing afterwards can clear it -- and the firm's own
        # verdict, which is the only one that counts, may simply differ.
        # Evidence worth a step of its own; not grounds to write `blown`.
        if to_fail <= dead_margin:
            net = lineage.get("net_if_it_fails_now")
            why = ("%.2f%% from its fail line" % to_fail)
            tail = ("" if net is None
                    else "; the model says it lands at about "
                    + format(net, "+,.2f"))
            step("settle_blown", "now", "Settle the attempt",
                 "Account " + str(lineage["account_id"]) + " is " + why
                 + ". Press " + _DOWN + " to settle it" + tail + ".",
                 tab="factory", button="btn-factory-blown")
        elif to_target <= 0:
            if lineage.get("stage") == "funded":
                # A FUNDED ACCOUNT DOES NOT ADVANCE, IT PAYS OUT. Different
                # button and a different consequence: the account leaves the
                # factory for the ladder and its ledger is retired.
                step("take_payout", "now", "Take the payout",
                     "Account " + str(lineage["account_id"]) + " has made "
                     "its " + ("%.1f%%" % tgt) + ". Press " + _BAG + " to "
                     "book the first payout; the account leaves the factory "
                     "and hedging it stops.",
                     tab="factory", button="btn-factory-graduate")
            else:
                start = float(lineage.get("starting_balance") or 0.0)
                step("book_stage", "now", "Book the stage",
                     "Account " + str(lineage["account_id"]) + " has made "
                     "its " + ("%.1f%%" % tgt) + " at "
                     + str(lineage.get("stage")) + ". Press " + _UP + " to "
                     "book it; the books reset to " + format(start, ",.0f")
                     + " and K re-freezes for the next stage.",
                     tab="factory", button="btn-factory-passed")

        # **SAID, NOT ACTED ON.** Ranked below the two endings above because
        # it names no button and settles nothing: whether the firm has failed
        # the day is a question for the firm's dashboard, and the answer
        # changes which of the buttons above is the right one rather than
        # being a third ending. It is still said every time, because an
        # operator about to press the UP button on a day the firm has already
        # written off needs to know that before they press it.
        if day_gone and daily:
            worst = float(daily.get("worst_lost") or 0.0)
            left_now = daily.get("left")
            back = ("" if left_now is None or float(left_now) <= 0 else
                    " It is back above that line now, at "
                    + format(float(daily.get("mark") or 0.0), ",.2f") + ".")
            step("day_breached", "soon", "Check the day with the firm",
                 "Today's worst tick on account " + str(lineage["account_id"])
                 + " was " + format(worst, ",.2f") + " down, past the "
                 + format(float(daily.get("rule_pct") or 0.0), "g")
                 + "% daily line at "
                 + format(float(daily.get("floor") or 0.0), ",.2f")
                 + "." + back + " Most firms fail the day on the worst tick, "
                 "so open their dashboard before settling this attempt "
                 "either way - this reading is built from terminal ticks and "
                 "their verdict is the one that counts.",
                 tab="factory")

    if lineage_only:
        return steps
    for other, its_day in others:
        steps += next_step(conn, other, its_day, pol, lineage_only=True)
    money[0] = True                 # everything below is the fleet's

    # ---- 3. MONEY THAT MOVED AND WAS NOT WRITTEN DOWN --------------------
    #
    # Above the float steps below, because those are measured FROM the book
    # and the book is wrong until this one is answered.
    offer = transfer_offer(conn)
    if offer and offer.get("action") == "settle_at_broker":
        # **THE MONEY HAS NOT MOVED YET.** Nothing on this page can move it,
        # so this names no button -- the same rule as `broker_reset`.
        out_ = offer["kind"] == "hedge_withdrawal"
        step("settle_at_broker", "now",
             "Make the transfer at the broker",
             ("A withdrawal" if out_ else "A deposit") + " of "
             + format(offer["amount"], ",.2f") + " is recorded here but "
             + str(offer["label"]) + " still holds "
             + format(float(offer["broker_balance"]), ",.2f")
             + " against books of " + format(float(offer["book"]), ",.2f")
             + ". Move the money at the broker; the books already show it, "
             "and this clears itself when the balance catches up.",
             tab="hedge")
    elif offer:
        step("record_transfer", "now", "Record the transfer",
             format(offer["amount"], ",.2f") + " went " + offer["direction"]
             + " and is not recorded. The broker says "
             + format(float(offer["broker_balance"]), ",.2f")
             + "; the books say " + format(float(offer["book"]), ",.2f")
             + ". The amount is measured, not typed - one click on the "
               "Hedge tab.",
             tab="hedge", button="btn-offer-record",
             hedge_account_id=offer.get("hedge_account_id"))

    # ---- 4. THE MONEY MOVE THE ENDING CALLS FOR --------------------------
    #
    # **A TRANSFER IS TRIGGERED BY WHAT JUST HAPPENED, NOT BY THE FLOAT'S
    # LEVEL.** The first version of this asked "is the book above or below
    # `hedge_float_target`" and offered a pull or a top-up either way, which
    # is not how this system works at all: it would have nagged to drain the
    # float mid-cycle over three dollars, and asked for capital that has not
    # been earned yet.
    #
    # The ledger states the real rule without ambiguity. Every factory
    # lineage that has ever closed, against the movement that followed it:
    #
    #   34 blown    04 Nov 00:37:08  ->  withdrawal  571.14   (+30s)
    #   33 paid_out 02 Nov 15:27:31  ->  funding   2,442.28   (+2m)
    #   32 blown    30 Oct 14:39:42  ->  withdrawal  625.57   (+17s)
    #   31 blown    30 Oct 14:07:38  ->  withdrawal  571.47   (+12s)
    #   30 blown    30 Oct 13:32:52  ->  withdrawal  555.61   (+37s)
    #   29 blown    30 Oct 10:46:49  ->  withdrawal  572.88   (+24s)
    #   28 blown    29 Oct 16:12:29  ->  withdrawal  556.02   (+41s)
    #   27 blown    28 Oct 19:07:03  ->  withdrawal  589.52   (+19s)
    #
    # Eight for eight. **A CHALLENGE FAILS, so the hedge has been paid for
    # the fall, and that profit comes back to buy the next challenge. A
    # FUNDED ACCOUNT PAYS OUT, so there is new money, and some of it goes
    # back into the float.** Those are the only two transfers in the cycle
    # and each follows its ending within a minute.
    #
    # So the question is "has the move this ending calls for been recorded
    # yet", which self-clears the moment it has -- rather than "is the book
    # on a round number", which never stops asking.
    hedge_row = active_hedge_account(conn)
    if lineage is None and hedge_row is not None and not offer:
        # The LAST factory lineage to close. The join is the same one
        # `active_lineage` makes and matters for the same reason: the
        # ladder's own accounts are in this table and are not this cycle.
        last = conn.execute("""
            SELECT a.account_id, a.phase, a.close_reason,
                   l.retired_at AS closed_at
              FROM prop_account a JOIN hedge_ledger l USING (account_id)
             WHERE l.retired_at IS NOT NULL
             ORDER BY l.retired_at DESC LIMIT 1""").fetchone()
        if last is not None:
            hid = int(hedge_row["hedge_account_id"])
            acct = _hedge_account_row(conn, hedge_row)
            book = acct.get("book")

            def moved_since(kind: str) -> bool:
                """Has that transfer already been recorded for this ending?"""
                return conn.execute(
                    "SELECT 1 FROM cash_flow WHERE hedge_account_id=? "
                    "  AND kind=? AND at_ts >= ? LIMIT 1",
                    (hid, kind, last["closed_at"])).fetchone() is not None

            if (last["close_reason"] == "blown"
                    and not moved_since("hedge_withdrawal")
                    and book is not None and target):
                # **THE LEVEL THE FLOAT RUNS AT IS THE BASIS, NOT `opening`.**
                # `opening` is every funding row added together, so on a
                # float that has been topped up after a drawdown it reads far
                # above what is standing in it -- the fault `factory.hedge`
                # documents, where it showed 5,635.81 on a float of 3,000 and
                # made the Withdraw form offer nothing to take. Here it made
                # the profit come out NEGATIVE and the step vanish.
                #
                # `hedge_float_target` is the right basis and the ledger
                # agrees: fourteen of fifteen pulls land the book on exactly
                # it. The target is not a TRIGGER -- the ending is -- but it
                # is the line the pull measures from.
                profit = round(float(book) - target, 2)
                if profit >= 1.0:
                    step("pull_profit", "now", "Pull the hedge profit",
                         "Attempt " + str(last["account_id"]) + " failed at "
                         + str(last["phase"]) + ", so the hedge has been paid "
                         "for the fall: " + str(acct["label"]) + " holds "
                         + format(float(book), ",.2f") + ", which is "
                         + format(profit, ",.2f") + " above the "
                         + format(target, ",.2f") + " it runs on. Take that "
                         "back to the bankroll - it is what pays for the "
                         "next challenge.",
                         tab="hedge", button="btn-hedge-withdraw",
                         hedge_account_id=hid)

            elif (last["close_reason"] == "paid_out"
                    and not moved_since("hedge_funding")
                    and book is not None and target):
                # A PAYOUT IS THE ONLY SOURCE OF NEW CAPITAL for the float.
                # It is not topped up out of nothing between attempts; it is
                # topped up when an account has actually paid.
                short = round(target - float(book), 2)
                if short >= 1.0:
                    step("top_up_float", "now", "Put the float back up",
                         "Attempt " + str(last["account_id"]) + " paid out, "
                         "so there is new capital. " + str(acct["label"])
                         + " holds " + format(float(book), ",.2f") + ", "
                         + format(short, ",.2f") + " below the "
                         + format(target, ",.2f") + " it runs on. Fund it "
                         "before the next attempt, or the cover is thinner "
                         "than the book it carries.",
                         tab="hedge", button="btn-hedge-fund",
                         hedge_account_id=hid)

    # ---- 5. AND THEN BUY THE NEXT ONE ------------------------------------
    if lineage is None:
        step("buy_challenge", "soon" if steps else "now",
             "Buy the next challenge",
             "Nothing is on the line. Press " + _PLUS + " to buy a challenge "
             "and freeze K for its first stage.",
             tab="factory", button="btn-factory-open")

    return steps


def _sizing_guidance(conn: sqlite3.Connection, account) -> dict | None:
    """How much room is left, what one trade would cost, and the last verdict.

    **THE GATES BECOME ADVICE.** `router.evaluate` refuses an order that does
    not fit the room; it cannot refuse one the trader places by hand, and that
    is where prop accounts are going. The arithmetic does not stop being true
    when nothing acts on it, so it is put where the trader reads it.

    `risk_amount` is a percent of the STARTING balance -- see
    `router.risk_amount_for` -- which is the same base the room itself is
    measured from, so the two numbers can be compared directly.
    """
    if account is None:
        return None
    try:
        from tradesync.live.copier import router
        pol = router.current_policy(conn)
    except Exception:
        return None
    # **THE FIRM'S OWN COLUMNS, FETCHED.** `router.evaluate` passes its row
    # twice because its query joins the firm in; a bare `prop_account` row has
    # none of those keys and `headroom` raises on the first one it reads.
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    if firm is None:
        return None
    # With the peak the hedge trails from: `fleet.fail_line`.
    account = conn.execute(fleet.ACCOUNT_WITH_LINE + " WHERE a.account_id=?",
                           (account["account_id"],)).fetchone() or account
    room = fleet.headroom(account, firm)
    wanted = router.risk_amount_for(account, pol)
    verdict = conn.execute(
        "SELECT d.decision, d.reason, d.computed_volume, d.decided_at, "
        "       s.master_ticket "
        "  FROM routing_decision d JOIN signal s USING (signal_id) "
        " WHERE d.account_id=? ORDER BY d.decision_id DESC LIMIT 1",
        (account["account_id"],)).fetchone()
    fits = [r for r in (room.get("daily"), room.get("fail")) if r is not None]

    # **WHAT WOULD ACTUALLY BE SENT, NOT THE BARE ROOM.** The card printed the
    # room itself while `router.cap_to_room` sizes into it MINUS a cushion for
    # the commission, swap and slippage that make a 1R loss cost slightly more
    # than 1R -- so on 17 Nov the dashboard offered 1,324.21 and the router
    # sent 1,124.21. The router's own function is called here so the two
    # cannot drift apart again.
    base = float(account["starting_balance"] or 0.0)
    sized = wanted
    if room.get("fail") is not None and base:
        sized = max(0.0, router.cap_to_room(
            wanted, room["fail"], base * (float(
                router._policy_get(pol, "fail_buffer_pct", 0.2)) / 100.0)))

    # **AND WHETHER THE DAY WOULD REFUSE IT ANYWAY.** The two lines behave
    # differently -- the fail line caps, the daily line refuses outright, see
    # `router.proximity_floor` -- so a trade can fit the fail line perfectly
    # and still not be copied today. The trader reading this card is the one
    # about to place it by hand. `firm` carries `daily_loss_pct`; a bare
    # `prop_account` row does not.
    daily_refuses = False
    if room.get("daily") is not None and account["daily_start_balance"]:
        daily_refuses = room["daily"] <= router.daily_floor(
            firm, pol, base, sized)

    return {
        "room_daily": room.get("daily"),
        "room_fail": room.get("fail"),
        "risk_amount": wanted,
        "risk_pct": float(account["risk_pct"] or 0.0),
        # True when one trade at the operator's own setting no longer fits
        # under the nearest line. The copier would cap it; a hand-placed
        # trade will not be capped by anything, so this is the warning.
        "over_room": bool(fits) and wanted > min(fits),
        "fits_in": sized if room.get("fail") is not None else (
            min(fits) if fits else None),
        "daily_refuses": daily_refuses,
        "last": None if verdict is None else {
            "master_ticket": verdict["master_ticket"],
            "decision": verdict["decision"], "reason": verdict["reason"],
            "risk_amount": verdict["computed_volume"],
            "at": verdict["decided_at"]},
    }


def _other_lineages(conn: sqlite3.Connection, shown: dict,
                    pol: dict) -> list[tuple[dict, dict | None]]:
    """Every open lineage but the one on the card, thin, for `next_step`."""
    out = []
    for account_id in hedger.open_lineages(conn):
        if account_id == int(shown["account_id"]):
            continue
        a = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                         (account_id,)).fetchone()
        firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (a["firm_id"],)).fetchone() if a else None
        if firm is None:
            continue
        w = _where_it_stands(conn, a, firm)
        out.append(({
            "account_id": account_id, "stage": a["phase"],
            "balance": a["balance"], "starting_balance": a["starting_balance"],
            "routing_lock_reason": a["routing_lock_reason"],
            "to_max_loss_pct": w["line_left"], "target_pct": w["target"],
            "to_target_pct": max(0.0, w["target"]
                                 - min(w["bal_pct"], w["eq_pct"])),
        }, daily_room(conn, a, pol, hedger.read_ledger(conn, account_id))))
    return out


def lineage_summaries(conn: sqlite3.Connection) -> list[dict]:
    """One short row per open lineage, for the switcher and for anything
    that needs to know there IS more than one.

    **Deliberately thin.** The full card is `state()`'s `lineage`, and it
    costs a dozen queries per lineage -- a payout plan, a friction read, a
    stage history. Building N of those on a two-second poll would make the
    page slower in exact proportion to how much it has to show. This is
    what a tab needs: who exists, what stage, how far from the lines, and
    whether the allocator has blocked it.
    """
    out = []
    for account_id in hedger.open_lineages(conn):
        a = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                         (account_id,)).fetchone()
        led = hedger.read_ledger(conn, account_id)
        if a is None or led is None:
            continue
        firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                            (a["firm_id"],)).fetchone()
        w = _where_it_stands(conn, a, firm)
        pct = min(w["bal_pct"], w["eq_pct"])
        to_target, to_fail = w["climb_left"], w["line_left"]
        out.append({
            "account_id": account_id,
            "label": a["label"] or f"account {account_id}",
            "login": ("" if _login_is_unset(a["broker_login"])
                      else str(a["broker_login"])),
            "firm_id": a["firm_id"],
            "stage": a["phase"],
            "balance": float(a["balance"] or 0.0),
            "pct": round(pct, 3),
            "to_target_pct": round(to_target, 3),
            "to_max_loss_pct": round(to_fail, 3),
            "sunk_cost": round(float(led["sunk_cost"] or 0.0), 2),
            "k_per_percent": round(float(led["k_per_percent"] or 0.0), 2),
            "ended": w["ended"],
            "blocked": bool(_col_or(led, "blocked_at")),
            "blocked_reason": _col_or(led, "blocked_reason", "") or "",
            "locked": a["routing_lock_reason"] or "",
        })
    return out


def _col_or(row, name, default=None):
    """A column a row may predate -- `sqlite3.Row` raises on a name its
    SELECT did not carry, which is right for a typo and wrong for a ledger
    written before a migration."""
    try:
        v = row[name]
    except (IndexError, KeyError, TypeError):
        return default
    return default if v is None else v


def forget_role(conn: sqlite3.Connection, node_id: str, *,
                actor: str = "dashboard") -> dict:
    """Remove an agent from the Agents table.

    **THIS IS `factory_heartbeat`, NOT `node`.** The Agents panel on the
    Factory page is the AGENTS' own heartbeat table -- the Python roles,
    reporting over `/factory/heartbeat` -- while `control.node_forget`
    retires an MT5 TERMINAL from the copier's `node` table. They are two
    different populations that happen to be drawn as similar tables, and
    wiring this button to the copier's operation answered
    `no node 'test-prop-1'` for a row sitting in plain sight.

    Refused while the agent is still reporting, for the same reason
    `node_forget` refuses an online node: the row is upserted on every
    heartbeat and would be back within one poll, so the button would
    appear not to work rather than appear to be refused.
    """
    row = conn.execute("SELECT * FROM factory_heartbeat WHERE node_id=?",
                       (node_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"no agent {node_id!r}"}
    status = fleet.node_status(row["last_ping"])
    if status == "online":
        return {"ok": False,
                "error": f"{node_id} is still reporting - stop the agent "
                         f"first, or its next heartbeat puts the row back"}
    conn.execute("DELETE FROM factory_heartbeat WHERE node_id=?", (node_id,))
    safety.audit(conn, actor, "factory_role_forget", "node", node_id,
                 before={"role": row["role"], "last_ping": row["last_ping"]},
                 after=None)
    conn.commit()
    return {"ok": True, "node_id": node_id, "role": row["role"],
            "last_ping": row["last_ping"]}


def _hedge_fact(conn: sqlite3.Connection, name: str):
    """One field out of the hedge role's latest heartbeat facts.

    Returns None when the role has not reported, when it is too old to
    send the field, or when the blob will not parse -- all of which mean
    "not known", and none of which may raise on a read path that paints
    a card.
    """
    row = conn.execute(
        "SELECT facts FROM factory_heartbeat WHERE role='hedge' "
        " ORDER BY last_ping DESC LIMIT 1").fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["facts"] or "{}").get(name)
    except (ValueError, TypeError):
        return None


def lineage_card(conn: sqlite3.Connection, account, led, pol: dict) -> dict:
    """The full card for ONE lineage -- what `state()` calls `lineage`.

    Lifted out of `state()` so the Portfolio tab draws every account from
    the SAME figures the Now card shows for one. Two derivations of
    "recovered if it fails now" would be two answers to one question.
    """
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                        (account["firm_id"],)).fetchone()
    p = hedger.stage_params(conn, firm, account["phase"])
    # Fleet-wide, not per ledger: friction is a property of the broker and
    # the strategy, so the measured shortfall below is read from the one
    # place that holds it. See `hedger.Friction`.
    fr = hedger.Friction.load(conn)
    start = float(account["starting_balance"] or 0)
    # THE SAME MARK THE FLEET TABLE USES. This read `equity` alone, so an
    # account with a closed loss and an open winner was reported nearer
    # its starting balance than it had any right to be -- and
    # `recovered_if_it_fails_now`, the one figure the design is checked
    # against, was computed from the gap. See `fleet.the_mark`.
    equity = float(account["equity"] or account["balance"] or start)
    mark = fleet.the_mark(float(account["balance"] or start), equity)
    drawdown_points = ((start - mark) / start * 100.0) if start else 0.0
    k = float(led["k_per_percent"]) if led else 0.0
    sunk = float(led["sunk_cost"]) if led else 0.0
    # The part of it with no row of its own. The edit dialog pre-fills
    # from this, so a correction starts from what is actually stored.
    carried = float(led["carried_in"] or 0.0) if led else 0.0
    # **THE SAME FAIL LINE EVERYWHERE** (`fleet.fail_line`): on a
    # trailing firm the line has moved up with the peak, so the fall still
    # to come is shorter than the static max-loss less the drawdown -- and
    # this card's distance, its FAILED status and the hedge still to come
    # all disagreed with the switcher cards and Fleet that read it.
    line_row = conn.execute(fleet.ACCOUNT_WITH_LINE + " WHERE a.account_id=?",
                            (account["account_id"],)).fetchone() or account
    line_price, _ = fleet.fail_line(line_row, firm, account["phase"],
                                    float(p.mll_points))
    remaining = (max(0.0, (mark - line_price) / start * 100.0) if start
                 else max(0.0, p.mll_points - drawdown_points))
    # NET OF WHAT THE COVER COSTS TO RUN. K is grossed up by the friction
    # allowance precisely so that `K x MLL x (1 - phi)` comes to the sunk
    # cost -- so quoting `K x remaining` GROSS overstates the recovery by
    # exactly the allowance that was added to make it true. The card whose
    # own hint reads "the number the whole design is about -- should read
    # ~0" was showing +32.95 on an untouched lineage.
    to_come = k * remaining * (1.0 - max(0.0, fr.shortfall))

    # **AND THE MONEY THE HEDGE HAS ALREADY MADE ON THE WAY DOWN.**
    #
    # `K x remaining` prices the fall that has NOT happened yet. On its
    # own it answers "what is still to come", and the card is titled
    # "recovered if it fails now" -- which is the whole fall, the part
    # already travelled included. Every point the account has already
    # given up has been paid for by a hedge that settled, and that money
    # is sitting in `stage_hedge_pnl`.
    #
    # **WHAT IT LOOKED LIKE.** Account 35 on 4 Nov 2026, 8.99% down
    # against a 9% line, with three settled round turns worth 1,146.76
    # banked against a sunk cost of 1,167.88 -- the design working
    # exactly as drawn. The card read:
    #
    #     RECOVERED IF IT FAILS NOW    32.44
    #     NET IF IT FAILS NOW      -1,135.44   "should read ~0"
    #
    # It was quoting the last 0.25% of the fall and silently discarding
    # the first 8.75%. The closer a lineage came to failing -- the one
    # moment this card exists for -- the worse it lied, and it read ~0
    # only on an untouched account, where both terms are nearly their
    # whole selves. **A card that is only right when nothing has
    # happened is not a check on the model, it is a restatement of how K
    # was sized.** Both prior tests of this figure ran on fresh
    # lineages, which is why neither saw it.
    #
    # NET OF WHAT WAS ACTUALLY PAID TO EARN IT. `stage_hedge_pnl` is
    # gross: `observe_hedge_result` accumulates the position's realised
    # P&L and the commission separately, and `_hedge_account_row` books
    # the float the same way, `realised_pnl - exec_cost`. The friction
    # allowance `phi` is the MODELLED cost and belongs only on the
    # modelled leg; the travelled leg carries its real bill instead, so
    # the two are never charged to the same dollar twice.
    banked = (float(led["stage_hedge_pnl"] or 0.0)
              - float(led["friction_accrued"] or 0.0)) if led else 0.0

    # Once, into a name: the payload reads it twice now and
    # `payout_plan` walks the ledger, so calling it twice would be two
    # queries and two chances to disagree with itself.
    plan = hedger.payout_plan(conn, int(account["account_id"]), pol)

    # **AND WHAT IS OPEN RIGHT NOW, WHICH IS NEITHER OF THE ABOVE.**
    #
    # `drawdown_points` is measured on `fleet.the_mark`, which takes the
    # WORSE of balance and equity -- so an open prop position in loss has
    # already shrunk `remaining` and already moved this card. Its mirror's
    # offsetting gain, though, is in no closed pair and no ledger: it is
    # unrealised. Leaving it out makes the card dip exactly when a hedged
    # position is running against the prop account, which is the state in
    # which the hedge is doing its job.
    #
    # Taken from the float's own equity-minus-balance, and ONLY when this
    # host's ledger says every open hedge belongs to this lineage. The
    # float carries nothing but factory hedges by design, but "by design"
    # is not a measurement, and attributing a stranger's open position to
    # this lineage's recovery would be this card lying in the other
    # direction.
    unrealised = 0.0
    try:
        others = conn.execute(
            "SELECT COUNT(*) n FROM hedge_position "
            " WHERE state IN ('pending','open','closing','held') "
            "   AND account_id <> ?", (account["account_id"],)
        ).fetchone()["n"]
        mine = conn.execute(
            "SELECT COUNT(*) n FROM hedge_position "
            " WHERE state IN ('pending','open','closing','held') "
            "   AND account_id = ?", (account["account_id"],)
        ).fetchone()["n"]
        # **THE AGENT CAN SPLIT WHAT THIS HOST CANNOT.** It holds the
        # ticket-to-lineage mapping and asks the terminal what each
        # open mirror is worth, so with two lineages open the share is
        # MEASURED rather than apportioned. Preferred over the float's
        # equity-minus-balance whenever it is reported, because that
        # figure is the whole float and cannot be divided here.
        #
        # Without it, `mine and not others` meant that under
        # multi-hedge -- the entire point of this build -- NEITHER
        # lineage was credited: RECOVERED read 0.00 with the hedge
        # sitting on most of a 1% fall, and NET IF IT FAILS read the
        # full fee. Correct caution, wrong answer.
        reported = _hedge_fact(conn, "pair_float_by_lineage")
        key = str(account["account_id"])
        if isinstance(reported, dict) and key in reported:
            unrealised = float(reported[key] or 0.0)
        elif mine and not others:
            # The older path, still right when one lineage is open and
            # the agent is too old to report the split.
            hrow = active_hedge_account(conn)
            if hrow is not None:
                hacct = _hedge_account_row(conn, hrow)
                eq, bal = hacct.get("equity"), hacct.get("balance")
                if eq is not None and bal is not None:
                    unrealised = float(eq) - float(bal)
    except Exception:
        unrealised = 0.0          # a card must never break the payload

    # **RECOVERED IS THE WHOLE FALL, NOT THE REMAINDER OF IT**, and
    # that is `banked` plus `to_come`. Attempt two at this card moved
    # `banked` out to the other side of the minus sign instead -- so
    # RECOVERED would have read `K x to_max_loss`, the figure an
    # operator computes in their head (98.29 x 12.487% = 1,188 on
    # account 2) and the one they asked for. It is a true number and it
    # is the wrong denominator to divide by.
    #
    # Measured on account 35, 4 Nov, 8.99% down against a 9% line: the
    # hedge had already banked 1,146.76 of a 1,167.88 stake. Against
    # `sunk` that reads 1,161.26 / 1,167.88 = **99.4% covered**. Against
    # a stake netted of what the hedge has returned it reads 14.50 /
    # 21.12 = **68.7%** -- the same net to the cent, and a percentage
    # that is pure noise, because the denominator has collapsed to
    # nothing and one more cent of bleed divides by zero. A card has to
    # hold up at the moment it matters, and that moment is the one where
    # the account is about to die.
    #
    # So the arithmetic stays and the READING is fixed instead: the
    # gross figure is printed on the card in its own right, next to the
    # net one, because the operator's mental sum deserves to be on the
    # screen rather than contradicted by it.
    recovered_now = banked + unrealised + to_come
    # What was actually PAID, which is not the same as what has been sunk:
    # sunk also carries the friction each passed stage really cost. The edit
    # dialog corrects the price, so it has to show the price.
    fee_paid = float(conn.execute(
        "SELECT COALESCE(SUM(ABS(amount)),0) AS paid FROM cash_flow "
        "WHERE account_id=? AND kind='eval_fee'",
        (account["account_id"],)).fetchone()["paid"])
    header = {
        "account_id": account["account_id"], "firm_id": account["firm_id"],
        "label": account["label"], "stage": account["phase"],
        "status": account["status"],
        # **WHY NOTHING IS BEING ROUTED TO IT**, which no other figure
        # on this card can say. A held-back account and a quiet one
        # look identical. Matched against `safety.REFUSAL_LOCK_REASON`
        # and `TARGET_LOCK_REASON` rather than substring-searched, so
        # the opposite meanings -- a fault and a win -- stay apart.
        "routing_lock_reason": account["routing_lock_reason"],
        "broker_login": account["broker_login"],
        "broker_server": account["broker_server"],
        "fee_paid": fee_paid,
        "starting_balance": start,
        "balance": float(account["balance"] or 0), "equity": equity,
        "drawdown_pct": drawdown_points,
        # **THE DISTANCE TO THE TARGET THE ACCOUNT IS ACTUALLY HELD TO.**
        # `p.target_points` is the FIRM's number -- `funded_lock_pct`,
        # the same 5% for every funded lineage whatever it cost to get
        # there. What a funded account in this factory is working toward
        # is its own payout target: the climb at which taking the payout
        # clears the lineage, tracked off its own sunk cost by
        # `refresh_payout_target`, and the figure the payout button books
        # against.
        #
        # Measured on this box: account 2 was up 2.487% against a 2.31%
        # payout target -- it had passed -- and this field read 2.513%,
        # because 5.0 - 2.487 is what the firm's lock says. So
        # `hitTarget` stayed false, the card never said TARGET REACHED,
        # and `next_step` never glowed the payout button. **The operator
        # cleared the bar in the morning and the page did not mention
        # it.** Of everything wrong with that pairing this was the
        # expensive half: the bar being drawn at 50% is a cosmetic lie,
        # not being told the money is ready to take is a real one.
        #
        # Fixed HERE rather than in the renderer, on this file's own
        # rule: the badge, the glow and the sentence all read this one
        # field, and a light computed from one column while the sentence
        # beside it is computed from another is a fault this repository
        # has shipped more than once.
        "to_target_pct": max(0.0, _effective_target(plan, p) + drawdown_points),
        "to_max_loss_pct": remaining,
        "sunk_cost": sunk, "carried_in": carried, "k_per_percent": k,
        # NO `hedge_per_trade`, `risk_pct_points`, `rr` OR
        # `trades_to_fail`. All four were computed from a trades-to-fail
        # divisor the trader does not trade to, and the first of them was
        # the one on the card: "Hedge/Trade 215.10" on a lineage whose
        # next trade, at 4%, was worth 286.80 of cover. K IS the per-trade
        # answer -- it is dollars per percentage point of prop drawdown,
        # so a trade's cover is K times that trade's own size.
        "target_pct": p.target_points, "max_loss_pct": p.mll_points,
        # **WHAT THE PAYOUT HAS TO COVER, AND WHAT IT LEAVES.** Derived
        # live and never stored, so the suggestion cannot drift from the
        # ledger it is computed off. A projection before the funded stage
        # -- it books the open stage the way `close_stage` would -- and
        # exact once funded. See `hedger.payout_plan`.
        "payout": plan,
        "recovered_if_it_fails_now": recovered_now,
        # **THE GROSS GAIN ON THE FALL THAT IS LEFT**, which is the sum
        # an operator does in their head off the two figures already on
        # the card -- K times the distance to the line. It is NOT the
        # recovery (that is this plus what the stage has already banked,
        # which while the prop climbs is negative) and it is NOT the
        # denominator, for the reason above. It is printed because a
        # number the reader can derive and cannot find is a number they
        # assume the page got wrong.
        "gain_on_remaining_fall": round(to_come, 2),
        # THE THREE LEGS, because a figure nobody can take apart is a
        # figure nobody argues with -- and this one was wrong for months
        # while being quoted to the cent.
        "recovered_banked": banked,
        "recovered_unrealised": unrealised,
        "recovered_to_come": to_come,
        # The number the whole design is about. It should read ~0.
        "net_if_it_fails_now": recovered_now - sunk,
        # **WHAT THE CHAIN IS STILL DOWN, TODAY.** `_lineage_net`
        # negated: fee + carried_in + every exec cost, less everything
        # the hedge returned and every payout already banked. The
        # payout dialog subtracts the figure being banked from this
        # one, so the operator sees -- before pressing -- whether the
        # payout squares the lineage or leaves it short. It is the same
        # expression `outstanding_carry` sums over, so the dialog and
        # the carry cannot disagree about what is owed.
        "owed_now": round(max(0.0, -_lineage_net(
            conn, int(account["account_id"]))), 2),
        "friction_allowance": float(led["friction_allowance"]) if led else 0.0,
        "friction_accrued": float(led["friction_accrued"]) if led else 0.0,
        "lambda_exec": float(led["lambda_exec"]) if led else 0.0,
        "lambda_basis": float(led["lambda_basis"]) if led else 0.0,
        # THE TWO LAMBDAS ARE A PARTS LIST AND THIS IS THE BILL. The
        # fraction of what K promised that settled stages have actually
        # failed to return -- every cost there is, including the exit
        # spread and the slippage neither lambda can see. It is what the
        # allowance is built from once there is any stage history, so it
        # belongs next to them. See `hedger.Friction.observe_stage_result`.
        "shortfall": round(fr.shortfall, 6),
        "shortfall_samples": fr.shortfall_samples,
        "hedge_ratio": float(led["hedge_ratio"]) if led else pol["hedge_ratio"],
        "mandate_version": int(led["mandate_version"]) if led else 0,
        "revoked": bool(led["revoked"]) if led else False,
        "stage_trades": int(led["stage_trades"]) if led else 0,
        "stage_hedge_pnl": float(led["stage_hedge_pnl"]) if led else 0.0,
    }
    return header


def portfolio(conn: sqlite3.Connection) -> dict:
    """Every open account on one table, with the factory's totals under it.

    **THE SAME CARD, ONCE PER ACCOUNT.** Each row is `lineage_card` and
    `daily_room` -- exactly what the Now tab draws for the account in focus --
    plus a count of its trades and hedges, so the table and the card can
    never disagree about an account. Its own endpoint rather than a key on
    `/factory/state`: that is polled every few seconds and this is N cards.
    """
    pol = hedger.policy(conn)
    rows = []
    for account_id in hedger.open_lineages(conn):
        a = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                         (account_id,)).fetchone()
        led = hedger.read_ledger(conn, account_id)
        if a is None or led is None:
            continue
        card = lineage_card(conn, a, led, pol)
        day = daily_room(conn, a, pol, led) or {}
        t = conn.execute(
            """SELECT COUNT(*) n,
                      SUM(state='refused') refused,
                      SUM(state='closed' AND hedge_ticket IS NOT NULL) hedged,
                      SUM(state IN ('open','pending')) open_n,
                      COALESCE(SUM(CASE WHEN state='closed' THEN
                          realised_pnl - COALESCE(runon_pnl, 0) END), 0) mirror,
                      COALESCE(SUM(CASE WHEN state='closed' THEN
                          COALESCE(runon_pnl, 0) END), 0) runon,
                      COALESCE(SUM(exec_cost), 0) cost
                 FROM hedge_position WHERE account_id=?""",
            (account_id,)).fetchone()
        start = float(a["starting_balance"] or 0.0)
        bal = float(a["balance"] or start)
        eq = float(a["equity"] or bal)
        w = _where_it_stands(conn, a, conn.execute(
            "SELECT * FROM firm WHERE firm_id=?", (a["firm_id"],)).fetchone())
        rows.append({
            "account_id": account_id,
            "login": ("" if _login_is_unset(a["broker_login"])
                      else str(a["broker_login"])),
            "firm_id": a["firm_id"], "stage": a["phase"],
            "ended": w["ended"],
            "lock": a["routing_lock_reason"] or "",
            "risk_pct": float(_col_or(a, "risk_pct", 0.0) or 0.0),
            "start": start, "balance": bal, "equity": eq,
            "pnl": round(bal - start, 2),
            "pnl_pct": round((bal - start) / start * 100.0, 3) if start else 0.0,
            "target_pct": card.get("target_pct"),
            "to_target_pct": card.get("to_target_pct"),
            "max_loss_pct": card.get("max_loss_pct"),
            "to_fail_pct": card.get("to_max_loss_pct"),
            "daily_status": day.get("status"),
            "daily_used": day.get("used_share"),
            "daily_worst_pct": day.get("worst_pct"),
            "trades": int(t["n"] or 0), "hedged": int(t["hedged"] or 0),
            "refused": int(t["refused"] or 0), "open": int(t["open_n"] or 0),
            "hedge_pnl": round(float(t["mirror"] or 0.0), 2),
            "runon_pnl": round(float(t["runon"] or 0.0), 2),
            "hedge_cost": round(float(t["cost"] or 0.0), 2),
            "k": card.get("k_per_percent"),
            "fee": card.get("fee_paid"),
            "sunk": card.get("sunk_cost"),
            "recovered": card.get("recovered_if_it_fails_now"),
            "net_if_fails": card.get("net_if_it_fails_now"),
        })

    def total(key):
        return round(sum(float(r.get(key) or 0.0) for r in rows), 2)

    out = {
        "rows": rows,
        "totals": {
            "accounts": len(rows),
            "passed": sum(r["ended"] == "won" for r in rows),
            "failed": sum(r["ended"] == "lost" for r in rows),
            "held": sum(bool(r["lock"]) for r in rows),
            **{k: int(total(k)) for k in ("trades", "hedged", "refused")},
            **{k: total(k) for k in ("start", "balance", "equity",
                                     "pnl", "hedge_pnl", "runon_pnl", "hedge_cost",
                                     "fee", "sunk", "recovered",
                                     "net_if_fails")},
        },
        "bankroll": _factory_bankroll(conn),
    }
    t = out["totals"]
    # What is open right now: equity less balance. A closed P&L and a
    # floating one are different promises, so they are stated apart.
    t["floating"] = round(t["equity"] - t["balance"], 2)
    t["pnl_pct"] = (round(t["pnl"] / t["start"] * 100.0, 3)
                    if t["start"] else 0.0)
    return out


def state(conn: sqlite3.Connection, focus: int | None = None) -> dict:
    """Everything the Factory tab draws.

    Status is computed HERE, never in the browser -- one definition of "online"
    and it is `fleet.node_status`, the same one the fleet table answers with.

    **`focus` picks WHICH lineage the card describes**, and exists because
    the card is singular and the factory may no longer be. Without it the
    page would describe whichever lineage `active_lineage` returns -- the
    newest -- and silently ignore every other one. Unset keeps exactly the
    old behaviour, which is what every existing caller gets.

    A `focus` that is not open falls back to the active lineage rather
    than drawing an empty card: a stale id in a browser tab is a stale
    tab, not a reason to show nothing.
    """
    account = None
    if focus:
        account = conn.execute(
            """SELECT a.* FROM prop_account a JOIN hedge_ledger l
                      USING (account_id)
                WHERE a.account_id=? AND a.closed_at IS NULL
                  AND l.retired_at IS NULL""", (int(focus),)).fetchone()
    if account is None:
        account = active_lineage(conn)
    led = hedger.read_ledger(conn, account["account_id"]) if account else None
    pol = hedger.policy(conn)

    header = (lineage_card(conn, account, led, pol)
              if account is not None else None)

    q = ",".join("?" * len(LIVE_STATES))
    pairs = [dict(r) for r in conn.execute(
        f"SELECT * FROM hedge_position WHERE state IN ({q}) "
        f"ORDER BY prop_ticket DESC", LIVE_STATES).fetchall()]


    history = [dict(r) for r in conn.execute("""
        SELECT a.account_id, a.firm_id, a.phase, a.status, a.close_reason,
               a.closed_at,
               (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow c
                 WHERE c.account_id=a.account_id AND c.kind='eval_fee') AS fee,
               (SELECT COALESCE(SUM(amount),0) FROM cash_flow c
                 WHERE c.account_id=a.account_id AND c.kind='payout') AS payout,
               (SELECT COALESCE(SUM(realised_pnl),0) FROM hedge_position h
                 WHERE h.account_id=a.account_id) AS hedge_pnl,
               (SELECT COALESCE(SUM(exec_cost),0) FROM hedge_position h
                 WHERE h.account_id=a.account_id) AS exec_cost,
               (SELECT COUNT(*) FROM hedge_position h
                 WHERE h.account_id=a.account_id
                   AND h.hedge_ticket IS NOT NULL) AS hedge_trades,
               """ + _CARRIED_IN_SQL.format(acct="a.account_id") + """ AS carried_in
          FROM prop_account a JOIN hedge_ledger l USING (account_id)
         WHERE a.closed_at IS NOT NULL
         ORDER BY a.account_id DESC LIMIT 100
    """).fetchall()]
    for h in history:
        # Same definition as `_lineage_net`, which is what the lifecycle
        # endpoints return. Two spellings of "net" on one page is how a number
        # the operator reads as the answer stops being it.
        h["net_result"] = (h["hedge_pnl"] - h["exec_cost"]
                           + h["payout"] - h["fee"] - h["carried_in"])

    # The facts are parsed HERE. They arrive as JSON on every heartbeat and
    # carry what only the agent can see -- the login it is actually on, the
    # balance, the equity, whether the terminal will let it trade -- and the
    # Agents table was printing process health beside none of it. A browser
    # should not be parsing a database column.
    roles = []
    for r in conn.execute("SELECT * FROM factory_heartbeat ORDER BY role"):
        try:
            facts = json.loads(r["facts"] or "{}")
        except (ValueError, TypeError):
            facts = {}
        roles.append(dict(r) | {
            "status": fleet.node_status(r["last_ping"]),
            "broker_login": facts.get("broker_login"),
            "balance": facts.get("balance"),
            "equity": facts.get("equity"),
            "currency": facts.get("currency") or "USD",
            "trade_allowed": facts.get("trade_allowed"),
            "linked": facts.get("lineage"),
            "broker_server": facts.get("broker_server") or "",
            # Which OPEN challenge holds this login. None on a live prop agent
            # is a terminal waiting for a challenge to be linked to it.
            "claimed_by": (None if not facts.get("broker_login") else next(
                (int(x["account_id"]) for x in conn.execute(
                    "SELECT a.account_id FROM prop_account a "
                    "  JOIN hedge_ledger l USING (account_id) "
                    " WHERE a.broker_login=? AND a.closed_at IS NULL "
                    "   AND l.retired_at IS NULL",
                    (str(facts["broker_login"]),))), None)),
            "link_problem": facts.get("lineage_problem") or "",
        })

    stats = conn.execute("""
        SELECT COUNT(*) n, AVG(basis_points) avg_b,
               AVG(detect_latency_ms) avg_detect, AVG(fill_latency_ms) avg_fill
          FROM hedge_position WHERE basis_points IS NOT NULL""").fetchone()
    n_basis = int(stats["n"] or 0)
    # **THE MIDDLE OF AN EVEN SAMPLE IS BETWEEN THE TWO MIDDLE VALUES, not
    # the upper one.** `OFFSET n // 2` returns the larger of a pair, so at
    # the n=2 this box actually had, the "median" WAS the worst fill on
    # record -- 564 when the two readings were 350 and 564. On a gate that
    # decides whether the model's numbers are achievable, rounding the
    # sample toward its own worst case is not conservatism, it is a wrong
    # number that happens to point the safe way today.
    mid = conn.execute("""
        SELECT basis_points FROM hedge_position WHERE basis_points IS NOT NULL
         ORDER BY basis_points LIMIT 2 OFFSET ?""",
        (max(0, (n_basis - 1) // 2),)).fetchall()
    if not mid:
        median_basis = 0.0
    elif n_basis % 2:
        median_basis = float(mid[0]["basis_points"])
    else:
        median_basis = sum(float(m["basis_points"]) for m in mid) / len(mid)

    # A refusal means A PROP TRADE IS RUNNING UNHEDGED. It already travels here
    # and is already stored, and until now it was drawn nowhere -- visible only
    # in a console window on the trading PC. It is the most urgent state this
    # system has and it was the quietest.
    refusals = []
    for r in conn.execute("""
            SELECT e.prop_ticket, e.payload, e.received_at,
                   p.state AS pair_state, p.account_id
              FROM factory_event e
              LEFT JOIN hedge_position p ON p.prop_ticket = e.prop_ticket
                   AND COALESCE(NULLIF(json_extract(e.payload,
                                '$.lineage_id'), ''), p.account_id)
                       = CAST(p.account_id AS TEXT)
             WHERE e.kind = 'HEDGE_REFUSED'
             ORDER BY e.event_id DESC LIMIT 12""").fetchall():
        try:
            reason = (json.loads(r["payload"]) or {}).get("reason") or ""
        except (ValueError, TypeError):
            reason = ""
        refusals.append({
            "prop_ticket": r["prop_ticket"], "at": r["received_at"],
            "reason": reason,
            # The distinction that decides how urgent this is: a refusal on a
            # prop position that has since closed is history; one on a position
            # still open is exposure, right now.
            "account_id": r["account_id"],
            "prop_still_open": r["pair_state"] in LIVE_STATES,
        })

    eff = hedger.effectiveness(conn)
    # **THE GATE'S OWN THRESHOLD, NOT THE ALARM'S.** This read
    # `basis_alert_points`, which is the level a loose fill gets shouted about
    # and has been 400 on this box -- so "basis tight enough for the model's
    # numbers to be achievable" was satisfied by anything at all.
    #
    # The two cannot be one number: one is the level a single loose fill is
    # worth shouting about, the other is the level at which the model's
    # returns are achievable at all, and they sit on opposite sides of the
    # distribution.
    #
    # **THE GATE IS 300 POINTS AND THAT IS NOT THE PLAN'S "30 pts".** The
    # plan states the requirement economically -- 10% of a median $3.15
    # stop -- which is $0.315, and on the 3-decimal symbol being hedged
    # that is 315 points. The literal "30" in the prose is $0.03: the same
    # unit error as the hardcoded x100 this file threw out, written down
    # one layer up. 300 is that bound rounded and made slightly stricter.
    # See `hedger.POLICY_DEFAULTS` and schema V34/V38.
    #
    # Measured on this box 1 Dec 2026, over the complete population of
    # seven filled pairs: 4, 124, 174, 199, 263, 350, 564 -- median 199,
    # against an earlier note here of "160-180" taken from two of them.
    # So the gate passes on basis today and is held open by sample size.
    threshold = float(pol["basis_ready_points"])
    # Three things true at once, so Phase 0's exit is a fact and not a judgement
    # call: enough pairs to be a sample, basis tight enough for the model's
    # numbers to be achievable, and at least one lineage settled end to end.
    ready = n_basis >= 20 and median_basis <= threshold and eff["settled"] >= 1
    readiness = {
        "ready": ready, "pairs_observed": n_basis, "pairs_needed": 20,
        "median_basis": median_basis, "basis_threshold": threshold,
        "settled_lineages": eff["settled"],
        # **MULTI-HEDGE PHASE 1'S GATE, AS A NUMBER ON THE PAGE.** Phase 0
        # item 4 says the reconciliation "must run clean for two weeks
        # before Phase 1", which is only an answerable question if the
        # verdicts are kept and counted. A missing day breaks the streak
        # exactly as a drifting one does: a day the timer never fired is a
        # day nothing was checked.
        "recon_clean_days": clean_streak(conn),
        "recon_days_needed": 14,
        # The allocator's own verdict, beside the gate it is part of.
        "allocation": allocation(conn, pol),
        "why_not": "" if ready else
                   (f"{n_basis}/20 pairs, median basis {median_basis:.0f}/"
                    f"{threshold:.0f} pts, {eff['settled']} lineage(s) settled"),
    }

    # A SUMMARY, not the Hedge tab's payload. The badge on that sub-tab has to
    # be right while the operator is looking at a different one -- a warning
    # that only appears once you have already opened the panel it is about is
    # not a warning -- and this is the one number worth interrupting for: the
    # books and the broker disagreeing about the money.
    rec = reconcile(conn)
    hedge_badge = {
        "checked": bool(rec.get("checked")),
        "label": rec.get("label"),
        "agrees": rec.get("agrees"),
        "drift": rec.get("drift"),
        "funding_implied": rec.get("funding_implied"),
        "why": rec.get("why"),
        "accounts": conn.execute(
            "SELECT COUNT(*) n FROM hedge_account").fetchone()["n"],
    }
    _daily = daily_room(conn, account, pol, led)
    return {"lineage": header,
            # **EVERY OPEN LINEAGE, so the page can say there is another
            # one.** `lineage` above is the card and is singular by
            # construction; this is the list the switcher is drawn from
            # and the only thing that stops a second lineage being
            # invisible on a page built entirely around the first.
            "lineages": lineage_summaries(conn),
            "firms": int(conn.execute("SELECT COUNT(*) n FROM firm")
                         .fetchone()["n"]),
            "pairs": pairs, "history": history,
            "roles": roles, "policy": pol, "effectiveness": eff,
            # TODAY, on the same 4-second poll. No new endpoint and no second
            # clock: the daily limit is part of "what is on the line", and a
            # card fetched separately is a card that disagrees with the one
            # beside it for four seconds at a time.
            "daily": _daily,
            # **WHAT TO DO NEXT, FROM THE FIGURES ALREADY ON THIS PAYLOAD.**
            # Passed the header and the daily card rather than recomputing
            # them, so the advice and the cards cannot disagree -- a drift
            # this repository has shipped before, where a light read one
            # column and the sentence beside it read another.
            "next_step": next_step(
                conn, header, _daily, pol,
                _other_lineages(conn, header, pol) if header else ()),
            # **THE OPERATIONAL LIGHT, ON THE 4-SECOND POLL.** Not the same
            # question as `readiness`, which is Phase 0's exit gate -- that
            # asks whether the EXPERIMENT has run long enough, and this asks
            # whether the next prop trade in the next five seconds will be
            # hedged. Carried here rather than fetched separately so the
            # header never has a stale light next to fresh numbers.
            "hedge_gate": _hedge_gate(conn),
            # **THE ROOM, AND THE LAST THING THE ROUTER DECIDED.** Both were
            # computable here all along and neither was shown: the room only
            # ever existed to let the router refuse an order, and the verdict
            # only ever rendered in the Pipeline calendar. Once prop accounts
            # stop allowing algo trading, nothing refuses anything -- the
            # trader sizes by hand -- so these numbers have to be in front of
            # them BEFORE the trade rather than inside a gate afterwards.
            "sizing": _sizing_guidance(conn, account),
            "bankroll": _factory_bankroll(conn), "readiness": readiness,
            "refusals": refusals, "hedge": hedge_badge,
            "latency": {"n": n_basis,
                        "avg_basis": float(stats["avg_b"] or 0.0),
                        "median_basis": median_basis,
                        "avg_detect_ms": float(stats["avg_detect"] or 0.0),
                        "avg_fill_ms": float(stats["avg_fill"] or 0.0),
                        "p50_detect_ms": _percentile(conn, "detect_latency_ms", 0.50),
                        "p95_detect_ms": _percentile(conn, "detect_latency_ms", 0.95),
                        "p50_fill_ms": _percentile(conn, "fill_latency_ms", 0.50),
                        "p95_fill_ms": _percentile(conn, "fill_latency_ms", 0.95)}}


# ---------------------------------------------------------------------------
# The journey: every attempt, every stage inside it, and the bankroll walk
# ---------------------------------------------------------------------------

# A pair in one of these states never traded, so it is not a hedge result. It is
# still worth counting -- a refusal means a prop trade ran unhedged -- which is
# why `hedge_stage.refusals` is its own column rather than a filtered count of
# this list.
_NON_TRADING = ("refused", "pending")


#: The ladder, in order. A stage an attempt never reached is not a zero, it is
#: absent -- `_funnel` only counts stages that actually opened.
#: Was a third copy of the same three words. `hedger.STAGES` is
#: `schema.PHASES`, which is the one place they are written.
LADDER = hedger.STAGES

#: What ending a stage outcome means for the attempt as a whole.
_ENDINGS = {"blown": "blown", "paid_out": "paid out"}


def _funnel(attempts: list[dict], erased: int) -> dict:
    """How far each attempt got, stage by stage, and what each ending netted.

    **DERIVED FROM THE SAME ROWS THE LIST BELOW IT DRAWS**, not from a second
    set of queries. A summary that counts the attempts one way while the table
    under it lists them another is worse than no summary: both look
    authoritative and only one can be right.

    Three things it answers, which nothing on the page did:

      * HOW FAR. `reached` is the number of attempts that opened that stage,
        `cleared` the number that got through it, `blown` the number that died
        there. An attempt reaches phase 2 only by clearing phase 1, so the
        three rows are a funnel and the attrition is the gap between them.
      * HOW OFTEN. `clear_rate` is cleared / (cleared + blown) -- SETTLED ones
        only. A running attempt has not failed; counting it as one would make
        the rate fall every time a challenge is bought.
      * WHAT IT WAS WORTH. `net` on an ending is what those attempts came to
        after everything: fees out, payouts in, hedge net of its own costs. On
        a blow-up the whole design says that should read about zero, and this
        is the first place on the page it can be read off directly.

    `erased` attempts are counted apart and enter nothing else. They were
    deleted rather than settled -- a lineage opened against the wrong firm or
    as a rehearsal is not a loss, and recording it as one poisons exactly the
    rates this is for.
    """
    rows = {stage: {"stage": stage, "reached": 0, "cleared": 0, "blown": 0,
                    "running": 0, "hedge_net": 0.0, "pairs": 0}
            for stage in LADDER}
    endings: dict[str, dict] = {}
    traded = 0

    for a in attempts:
        if a["hedge_pnl"] or a["exec_cost"] or any(
                s["pairs"] for s in a["stages"]):
            traded += 1

        ending = None
        for s in a["stages"]:
            row = rows.get(s["stage"])
            if row is None:                 # a stage name this code predates
                continue
            row["reached"] += 1
            row["hedge_net"] += s["hedge_pnl"] - s["exec_cost"]
            row["pairs"] += s["pairs"]
            outcome = str(s["outcome"] or "")
            if outcome in ("passed", "paid_out"):
                row["cleared"] += 1
            elif outcome == "blown":
                row["blown"] += 1
            elif outcome == "running":
                row["running"] += 1
            if outcome in _ENDINGS:
                ending = (f"{_ENDINGS[outcome]} in {s['stage']}"
                          if outcome == "blown" else _ENDINGS[outcome])

        if ending is None:
            # No stage said how it ended. Either it is still running, or it
            # predates `hedge_stage` -- in which case the account's own
            # `close_reason` is the only thing that knows.
            ending = ("running" if not a["closed_at"]
                      else str(a["outcome"] or "closed").replace("_", " "))
        slot = endings.setdefault(ending, {"how": ending, "n": 0, "net": 0.0,
                                           "fee": 0.0, "payout": 0.0,
                                           "hedge_net": 0.0})
        slot["n"] += 1
        slot["net"] += a["net_result"]
        slot["fee"] += a["fee"]
        slot["payout"] += a["payout"]
        slot["hedge_net"] += a["hedge_pnl"] - a["exec_cost"]

    for row in rows.values():
        settled = row["cleared"] + row["blown"]
        # None, not 0.0: a stage nothing has settled in has no rate, and a
        # zero there reads as "everything that tried it failed".
        row["clear_rate"] = (row["cleared"] / settled) if settled else None
        row["hedge_net"] = round(row["hedge_net"], 2)
    for slot in endings.values():
        for k in ("net", "fee", "payout", "hedge_net"):
            slot[k] = round(slot[k], 2)

    order = {"running": 0}
    return {
        "bought": len(attempts),
        "traded": traded,
        "running": sum(1 for a in attempts if not a["closed_at"]),
        "erased": erased,
        "stages": [rows[stage] for stage in LADDER if rows[stage]["reached"]],
        # Worst first, so the thing that happens most is at the top -- except
        # `running`, which is not an ending at all and goes last.
        "endings": sorted(endings.values(),
                          key=lambda e: (order.get(e["how"], 1), -e["n"])),
    }


def journey(conn: sqlite3.Connection, limit: int = 40) -> dict:
    """Attempt -> stage -> money, for the whole history plus the live attempt.

    `state.history` answers the same question one level up and only for SETTLED
    attempts, which is why the panel it feeds was empty while attempt 12 was
    running. This includes the running one, with its open stage, because that is
    the attempt the operator is actually in.
    """
    attempts: list[dict] = []
    rows = conn.execute("""
        SELECT a.account_id, a.firm_id, a.label, a.phase, a.status,
               a.close_reason, a.starting_balance, a.balance, a.equity,
               a.activated_at, a.created_at,
               -- **WHEN THE FACTORY FINISHED WITH IT, not when the account
               -- did.** They were the same date until a graduated lineage
               -- started being handed back OPEN, for the ladder to seat; see
               -- V39. An attempt that paid out is settled history here even
               -- though its account is alive and trading somewhere else, and
               -- reading `a.closed_at` would file it for ever under
               -- "running".
               COALESCE(l.retired_at, a.closed_at) AS closed_at
          FROM prop_account a JOIN hedge_ledger l USING (account_id)
         ORDER BY a.account_id DESC LIMIT ?""", (max(1, min(int(limit), 200)),)
    ).fetchall()

    for a in rows:
        acct = int(a["account_id"])
        money = conn.execute("""
            SELECT (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow
                     WHERE account_id=? AND kind='eval_fee') AS fee,
                   (SELECT COALESCE(SUM(amount),0) FROM cash_flow
                     WHERE account_id=? AND kind='payout') AS payout,
                   (SELECT COALESCE(SUM(realised_pnl),0) FROM hedge_position
                     WHERE account_id=?) AS hedge_pnl,
                   (SELECT COALESCE(SUM(exec_cost),0) FROM hedge_position
                     WHERE account_id=?) AS exec_cost,
                   """ + _CARRIED_IN_SQL.format(acct="?") + """ AS carried
        """, (acct,) * 5).fetchone()

        stages = []
        for s in conn.execute(
                "SELECT * FROM hedge_stage WHERE account_id=? ORDER BY seq",
                (acct,)).fetchall():
            # Basis is per PAIR and lives on hedge_position, so it is measured
            # here from the rows attributed to this stage rather than duplicated
            # into a column that would then have to be kept in step.
            q = conn.execute(
                f"""SELECT COUNT(*) n, AVG(basis_points) basis,
                           COALESCE(SUM(realised_pnl),0) pnl,
                           AVG(fill_latency_ms) fill
                      FROM hedge_position
                     WHERE stage_id=? AND state NOT IN
                           ({','.join('?' * len(_NON_TRADING))})""",
                (s["stage_id"], *_NON_TRADING)).fetchone()
            stages.append({
                "stage_id": int(s["stage_id"]), "stage": s["stage"],
                "seq": int(s["seq"]), "outcome": s["outcome"],
                "sunk_at_entry": float(s["sunk_at_entry"] or 0.0),
                "sunk_at_exit": (None if s["sunk_at_exit"] is None
                                 else float(s["sunk_at_exit"])),
                "k_per_percent": float(s["k_per_percent"] or 0.0),
                "lots_per_prop_lot": float(s["lots_per_prop_lot"] or 0.0),
                "hedge_ratio": float(s["hedge_ratio"] or 0.0),
                "friction_allowance": float(s["friction_allowance"] or 0.0),
                "hedge_pnl": float(s["hedge_pnl"] or 0.0),
                "exec_cost": float(s["exec_cost"] or 0.0),
                "pairs": int(s["pairs"] or 0),
                "refusals": int(s["refusals"] or 0),
                "pairs_recorded": int(q["n"] or 0),
                "avg_basis": float(q["basis"] or 0.0),
                "avg_fill_ms": float(q["fill"] or 0.0),
                "booked_pass_cost": (None if s["booked_pass_cost"] is None
                                     else float(s["booked_pass_cost"])),
                "prop_balance_in": (None if s["prop_balance_in"] is None
                                    else float(s["prop_balance_in"])),
                "prop_balance_out": (None if s["prop_balance_out"] is None
                                     else float(s["prop_balance_out"])),
                "opened_at": s["opened_at"], "closed_at": s["closed_at"],
            })

        fee = float(money["fee"] or 0.0)
        payout = float(money["payout"] or 0.0)
        hedge_pnl = float(money["hedge_pnl"] or 0.0)
        exec_cost = float(money["exec_cost"] or 0.0)
        # What it was already owing when it walked in -- see `_CARRIED_IN_SQL`.
        # Reported beside the fee rather than folded silently into the net,
        # because a stake that never passed through a `cash_flow` row is the
        # one number on this row nothing else on the page can explain.
        carried = float(money["carried"] or 0.0)
        outcome = ("running" if a["closed_at"] is None
                   else (a["close_reason"] or a["status"] or "closed"))
        attempts.append({
            "account_id": acct, "firm_id": a["firm_id"], "label": a["label"],
            "stage": a["phase"], "status": a["status"], "outcome": outcome,
            "starting_balance": float(a["starting_balance"] or 0.0),
            "balance": float(a["balance"] or 0.0),
            "equity": float(a["equity"] or a["balance"] or 0.0),
            "fee": fee, "payout": payout, "hedge_pnl": hedge_pnl,
            "exec_cost": exec_cost, "carried_in": carried,
            "net_result": hedge_pnl - exec_cost + payout - fee - carried,
            "opened_at": a["activated_at"] or a["created_at"],
            "closed_at": a["closed_at"],
            "stages": stages,
            # A stage row only exists from v23 onward. Saying so beats a gap
            # that reads as a loading failure -- and attempts 6-11 on this box
            # were deleted outright, so there is nothing to recover for them.
            "stages_recorded": bool(stages),
        })

    totals = {
        "attempts": len(attempts),
        "settled": sum(1 for x in attempts if x["closed_at"]),
        "running": sum(1 for x in attempts if not x["closed_at"]),
        "fee": sum(x["fee"] for x in attempts),
        "carried_in": sum(x["carried_in"] for x in attempts),
        "payout": sum(x["payout"] for x in attempts),
        "hedge_pnl": sum(x["hedge_pnl"] for x in attempts),
        "net": sum(x["net_result"] for x in attempts),
        # Attempts that were erased rather than settled. They are not losses and
        # must not enter the pass rate, but a journey that did not mention them
        # would read as though the account ids had gaps for no reason.
        "deleted_attempts": int(conn.execute(
            "SELECT COUNT(*) n FROM audit_log "
            "WHERE action='factory.delete_lineage'").fetchone()["n"]),
    }
    # THE HEDGE ACCOUNT IS NOT PART OF A JOURNEY. It outlives every attempt and
    # is the thing they are all paid for out of, so it has its own tab and its
    # own endpoint -- `factory.hedge` -- and this one is attempts and stages.
    # That also took 80% of this payload with it, which is what lets the chart
    # over there carry enough points to be worth zooming.
    return {"attempts": attempts, "totals": totals,
            # ...and the shape of all of them at once. See `_funnel`: it reads
            # the list above rather than the database, so the summary and the
            # rows under it cannot disagree.
            "funnel": _funnel(attempts, totals["deleted_attempts"])}


def hedge_account(conn: sqlite3.Connection) -> dict:
    """The account the hedges are placed on now, as a record.

    Was an inference off the newest heartbeat; is now the active row of
    `hedge_account`, which the agent keeps current and nobody types into. The
    heartbeat freshness still comes from `factory_heartbeat`, because "the
    balance is 3,573.98" and "we last heard that an hour ago" are different
    facts and only one of them is in the registry.
    """
    row = active_hedge_account(conn)
    if row is None:
        return {"reporting": False}
    acct = _hedge_account_row(conn, row)
    hb = conn.execute("SELECT node_id, last_ping FROM factory_heartbeat "
                      "WHERE role='hedge' ORDER BY last_ping DESC LIMIT 1"
                      ).fetchone()
    age = _age(hb["last_ping"]) if hb else None
    acct.update({
        "reporting": True,
        "node_id": (hb["node_id"] if hb else None) or acct.get("node_id"),
        "last_ping": hb["last_ping"] if hb else None,
        "age_s": age,
        # STALE, not absent: a balance from an agent that stopped reporting an
        # hour ago is a recording, and saying so is the difference between a
        # number and a claim about now.
        "stale": bool(age is not None and age >= AGENT_STALE_SECONDS),
        # The name the chart's start line is drawn at, and what it means.
        "started_at_balance": acct["opening"],
    })
    return acct


def _equity_curve(conn: sqlite3.Connection, hedge_account_id: int | None = None,
                  role: str = "hedge", limit: int = 200_000) -> list[dict]:
    """One account's equity over time, as its agent reported it.

    BY ACCOUNT, not by role. The unfiltered series spanned every personal
    account the agent had ever been pointed at and drew a vertical cliff
    between the old account's closing balance and the new one's opening one,
    which `_chart_points` then dutifully marked as a settled trade of -660.72.

    **THE WHOLE LIFE OF THE ACCOUNT, NOT ITS LAST N READINGS.** The limit was
    4,000, taken from the newest end, from a time when the chart drew every
    reading and 4,000 of them was already more than a line could show. The
    account had 8,026, so the oldest 4,026 were dropped -- and with them the
    12 Oct funding and the 14 Oct withdrawals. The money table reads
    `cash_flow`, which is never pruned, so it listed five withdrawals against
    the chart's three and the two disagreed about the same money.

    The chart now draws EVENTS, of which 8,026 readings yield about forty, so
    there is nothing to be gained by truncating the readings and a whole
    history to be lost. `_record_equity` already thins on the way in -- a
    balance move, an equity move worth a pixel, or a five-minute keepalive --
    and `EQUITY_KEEP_DAYS` bounds it at 180 days. What is left here is a
    runaway guard, set above anything that retention can produce; if it ever
    bites, `hedge()` says so rather than quietly drawing half an account.
    """
    login = None
    if hedge_account_id:
        row = conn.execute("SELECT broker_login FROM hedge_account "
                           "WHERE hedge_account_id=?",
                           (hedge_account_id,)).fetchone()
        if row is None:
            return []
        login = row["broker_login"]
    else:
        row = conn.execute("SELECT broker_login FROM agent_equity WHERE role=? "
                           "ORDER BY id DESC LIMIT 1", (role,)).fetchone()
        if row is None:
            return []
        login = row["broker_login"]
    rows = conn.execute(
        "SELECT at_ts, balance, equity FROM agent_equity WHERE role=? "
        "AND broker_login IS ? ORDER BY id DESC LIMIT ?",
        (role, login, limit)).fetchall()
    # **THE CHART'S CLOCK IS THE DESK'S, AND IT HAS TO BE SHIFTED HERE.**
    #
    # These points go straight into Vega-Lite as `"type": "temporal"`, and
    # Vega parses a naive ISO string as the BROWSER's local time -- not as
    # UTC, which is what `at_ts` actually is. So the hedge curve's tooltips
    # and its day ticks were off by the viewer's own offset: three hours in
    # Riyadh, and a different three hours over RDP on the UTC VPS, where the
    # same chart disagreed with the laptop beside it.
    #
    # Shifted rather than suffixed with a Z on purpose. A `Z` would make Vega
    # render in the BROWSER's zone, which is right on the laptop and wrong on
    # the VPS; the page has already decided that every time it prints is
    # Riyadh regardless of where it is opened (see DISPLAY_TZ in
    # dashboard.html), and this is the same decision applied to the one
    # series the browser formats for itself. `_day_ticks` reads `at[:10]` for
    # its day label, so this also stops a 23:00 Riyadh reading being filed
    # under yesterday.
    #
    # Only this series. `curve_unplaced` beside it goes through `fmtWhen` on
    # the page, which converts for itself -- shifting that too would convert
    # it twice.
    return [{"at": db.local_stamp(r["at_ts"], seconds=True).replace(" ", "T"),
             "balance": float(r["balance"] or 0.0),
             "equity": float(r["equity"] or 0.0)}
            for r in reversed(rows)]


def _chart_points(points: list[dict], cap: int = 1500,
                  movements: list[dict] | None = None) -> list[dict]:
    """Enough points to show the shape, never more than can be drawn.

    A point where the BALANCE changed is always kept -- those are the only
    moments anything actually happened. The rest are an open position
    breathing, and beyond a few thousand of them a line chart turns into a
    smear.

    NOT EVERY BALANCE CHANGE IS A TRADE. Funding an account and taking profit
    out of it move the balance exactly as a settled hedge does, and drawing
    them the same way is how a 627.89 withdrawal comes to look like the worst
    loss on the chart. `movements` is the recorded money, so a step that one of
    them explains is marked a TRANSFER instead -- same point, different mark,
    and the tooltip says which. Matched on the AMOUNT, because a movement is
    recorded by hand hours after the money moved and only its figure is exact.

    EVERYTHING ELSE IS "a balance change", AND DELIBERATELY NOT FINER. A
    settled hedge and the commission on the next one are the same event to a
    broker: six pairs produced eleven steps here, and two attempts at telling
    them apart -- by amount, then by the close's own timestamp -- each got a
    different wrong answer, because the broker folds the charge into the same
    reading as the close it follows. The amount on every point is exact; the
    label does not claim more than the readings can support.

    The cap was 400 while this rode on the 4-second `/factory/state` poll. It
    now has its own endpoint, fetched when the Hedge tab is opened, so it can
    afford the detail -- which it has to, because the chart can be zoomed and
    zooming into a thinned series shows interpolation rather than data.
    """
    # Movements by amount, so a step can be matched to one. Signs as the chart
    # sees them: funding RAISES the balance and is negative in the ledger.
    moves = [{"at": m["at_ts"], "delta": round(-float(m["amount"]), 2),
              "kind": m["kind"], "note": m.get("note")}
             for m in (movements or [])
             if m["kind"] in ("hedge_funding", "hedge_withdrawal")]
    out = []
    prev_balance = None
    for q in points:
        moved = prev_balance is not None and abs(q["balance"] - prev_balance) >= 0.01
        delta = round(q["balance"] - prev_balance, 2) if moved else None
        transfer = None
        if moved:
            # Matched on the AMOUNT rather than the timestamp: the readings are
            # five seconds apart and a movement is recorded by hand, minutes or
            # hours after the money actually moved. The amount is exact.
            transfer = next((m for m in moves
                             if abs(m["delta"] - delta) < 0.01), None)
            if transfer is not None:
                moves.remove(transfer)      # one movement explains one step
        q = dict(q, trade=moved and transfer is None,
                 transfer=transfer is not None, delta=delta,
                 moved=moved,
                 # Only where something HAPPENED. Labelling every reading
                 # "balance change" made 1,386 of 1,387 points claim one.
                 note=(transfer["kind"].replace("hedge_", "") if transfer
                       else ("balance change" if moved else None)))
        out.append(q)
        prev_balance = q["balance"]
    if len(out) <= cap:
        return out
    every = len(out) // cap + 1
    kept = [q for i, q in enumerate(out)
            if q["moved"] or i % every == 0 or i in (0, len(out) - 1)]
    return kept


#: What each kind of event looks like. ON THE ROW, not in a Vega scale:
#: Vega-Lite merges colour scales across layers, so two layers each declaring
#: their own two-value domain -- up/down on the trades, withdrawal/funding on
#: the transfers -- were unioned into one four-value domain against a
#: two-value range, and every dot on the chart came out the wrong colour. A
#: literal cannot be merged with anything.
EVENT_COLOUR = {"up": "#5fd6a4", "down": "#e5556e",
                "withdrawal": "#e0b341", "funding": "#4fc3a1",
                "first": "#8a93a3", "now": "#5e81f4"}


def _chart_events(points: list[dict],
                  movements: list[dict] | None = None) -> list[dict]:
    """The readings, reduced to the moments something HAPPENED.

    `_chart_points` keeps every reading and marks the ones where the balance
    moved. That is the right series to reason about and the wrong one to draw:
    1,353 points, of which **24** were events and the rest an open position
    breathing at five-second intervals. Drawn against wall-clock time it was a
    smear with two overnight voids in it, and the two things worth seeing --
    what each settled trade did, and where money was taken out -- were four
    pixels wide.

    So the chart's series is the events, laid out one per step. There is no
    information in the gaps: nothing happened in them, by definition.

    Each row carries what it took to get there (`before` -> `balance`), so the
    step can be drawn in its own colour, and what KIND of thing it was, which
    is the distinction the old chart could not make visible: a withdrawal is
    the biggest drop on this account's history and it is not a loss.
    """
    series = _chart_points(points, movements=movements)
    if not series:
        return []

    out: list[dict] = []
    first = series[0]
    out.append({"i": 0, "at": first["at"], "balance": round(first["balance"], 2),
                "before": round(first["balance"], 2), "equity": round(first["equity"], 2),
                "delta": None, "kind": "first", "what": "first reading"})
    for q in series:
        if not q.get("moved"):
            continue
        prev = out[-1]["balance"]
        if q.get("transfer"):
            kind = "funding" if (q.get("delta") or 0) > 0 else "withdrawal"
            what = "money in" if kind == "funding" else "money out"
        else:
            kind = "up" if (q.get("delta") or 0) > 0 else "down"
            what = "balance change"
        out.append({"i": len(out), "at": q["at"],
                    "balance": round(q["balance"], 2), "before": round(prev, 2),
                    "equity": round(q["equity"], 2),
                    "delta": q.get("delta"), "kind": kind, "what": what})

    # WHERE IT IS NOW, so the line reaches the right-hand edge instead of
    # stopping at the last trade -- and so an open position is visible as the
    # one place equity and balance disagree.
    last = series[-1]
    if last["at"] != out[-1]["at"]:
        out.append({"i": len(out), "at": last["at"],
                    "balance": round(last["balance"], 2),
                    "before": out[-1]["balance"],
                    "equity": round(last["equity"], 2),
                    "delta": None, "kind": "now", "what": "now"})
    # WHAT IS OPEN RIGHT NOW, which is the one thing dropping the equity
    # series loses. It is a single number -- the gap between the balance and
    # the equity on the latest reading -- and it belongs on the chart as one
    # mark, not as a reading every five seconds for as long as a hedge runs.
    tail = out[-1]
    tail["floating"] = round(tail["equity"] - tail["balance"], 2)

    # THE FIRST READING IS USUALLY THE FUNDING, and calling it "first reading"
    # loses the one movement a person most expects to find. A deposit has no
    # step to be drawn as -- nothing preceded it -- so `_chart_points` cannot
    # see it, and the money table listed a funding the chart did not show.
    # Matched on the AMOUNT, exactly as every other movement is.
    opening = next((m for m in (movements or [])
                    if m["kind"] == "hedge_funding"
                    and abs(-float(m["amount"]) - out[0]["balance"]) < 0.01), None)
    if opening is not None and out[0]["kind"] == "first":
        out[0].update(kind="funding", what="money in",
                      delta=round(-float(opening["amount"]), 2))

    # THE CAPITAL STANDING IN THE ACCOUNT, event by event. The chart's
    # reference line used to be `hedge_account.opening`, which is every
    # funding row ever added together -- so the day a 2,635.81 top-up went in
    # to put the float back to 3,000 after a losing run, the line jumped to
    # 5,635.81 and sat a third of the plot above a curve that had never been
    # anywhere near it. A line nothing can reach is not a reference.
    #
    # What the line has to say is: HOW MUCH OF WHAT IS IN HERE IS MINE TO
    # LOSE. So it moves only when a transfer changes that, and a transfer
    # settles against the profit first:
    #
    #   * a WITHDRAWAL above the line is profit being swept to the bankroll
    #     and the capital is untouched -- `min` leaves it alone. One that
    #     digs below the line has taken capital out, and the line follows it
    #     down to where the balance now is.
    #   * a FUNDING only raises the line by what it adds ABOVE the higher of
    #     the line and the balance. Topping 364.04 back up to 3,000 replaces
    #     capital that trading lost: it restores the float, it does not
    #     double it. Paying 1,000 into an account already 500 ahead does add
    #     1,000, and the line rises by exactly that.
    #
    # A trading loss never moves it. The money is still committed; the
    # account is simply down, which is precisely what the band then shows.
    capital = out[0]["balance"]
    for e in out:
        if e["kind"] == "funding":
            capital += max(0.0, e["balance"] - max(e["before"], capital))
        elif e["kind"] == "withdrawal":
            capital = min(capital, e["balance"])
        e["capital"] = round(capital, 2)

    for e in out:
        e["colour"] = EVENT_COLOUR.get(e["kind"], "#5e81f4")
    return out


def _unplaced_movements(events: list[dict],
                        movements: list[dict] | None) -> list[dict]:
    """Recorded money the chart could not draw, which must never be silent.

    The chart is built from what the AGENT reported and the money table from
    `cash_flow`, and the two are different records of the same money. They
    agree when every funding and withdrawal lands on a balance step the agent
    saw -- and when one does not, the honest thing is to name it, not to leave
    the reader counting rows and finding three where there are five.

    A movement goes unplaced when its step is older than the telemetry, when
    the operator recorded a figure the broker never moved, or when two
    movements of the same amount landed on one step.
    """
    placed: dict[float, int] = {}
    for e in events:
        if e["kind"] in ("funding", "withdrawal") and e["delta"] is not None:
            amount = round(float(e["delta"]), 2)
            placed[amount] = placed.get(amount, 0) + 1
    out = []
    for m in (movements or []):
        if m["kind"] not in ("hedge_funding", "hedge_withdrawal"):
            continue
        amount = round(-float(m["amount"]), 2)
        if placed.get(amount):
            placed[amount] -= 1
        else:
            out.append({"at": m["at_ts"], "kind": m["kind"],
                        "amount": round(float(m["amount"]), 2),
                        "note": m.get("note")})
    return out


def _day_ticks(events: list[dict]) -> list[dict]:
    """One label per calendar day, at the index the day starts on.

    The x axis is an event counter, so it has no dates of its own. These are
    what stop a compressed series becoming unreadable: the reader still needs
    to know that the left half is Thursday.
    """
    ticks, seen = [], None
    for e in events:
        day = str(e["at"])[:10]
        if day == seen:
            continue
        seen = day
        try:
            when = datetime.fromisoformat(str(e["at"]))
        except ValueError:
            continue
        ticks.append({"i": e["i"], "label": when.strftime("%a %d %b")})
    return ticks


def _stage_login(conn: sqlite3.Connection, account_id: int,
                 opened_at: str, closed_at: str | None) -> str | None:
    """Which broker login this stage was actually played on.

    **A PASS ISSUES A NEW SET OF BOOKS, AND ONLY `account_id` SURVIVES IT.**
    `prop_account.broker_login` holds the CURRENT login, so on a lineage that
    has passed anything it names the latest books and nothing names the
    earlier ones. Measured here: account 2's eval2 was played on login
    14391326 with 3,300 readings behind it, and `prop_account` has only
    14433037, the funded books. Reading the curve off the account row would
    have drawn the funded stage three times and the evaluation never.

    Nothing records a login per stage -- `hedge_stage` has no such column --
    so it is resolved from the readings themselves: the prop login reporting
    inside this stage's own window is the one that played it. That is sound
    because a prop role watches exactly one account at a time (see
    `prop_hedge/roles/prop.py` -- a diff across two accounts emitted ELEVEN
    fabricated fills, which is why the rule exists), so two logins cannot be
    live in one window.

    The busiest login in the window, not merely a present one: the first
    readings of a new set of books can overlap the last of the old by a
    heartbeat or two while the terminal is being swapped.
    """
    # **SEVERAL PROP ROLES REPORT IN ONE WINDOW NOW**, and the busiest is
    # simply the one that was up longest -- another account's curve under
    # this one's name. So: never a login another account holds, and this
    # account's own whenever it was reporting.
    rows = conn.execute("""
        SELECT broker_login, COUNT(*) n FROM agent_equity
         WHERE role='prop' AND at_ts >= ?
           AND (? IS NULL OR at_ts <= ?)
         GROUP BY broker_login ORDER BY n DESC
    """, (opened_at, closed_at, closed_at)).fetchall()
    owners: dict[str, set[int]] = {}
    for r in conn.execute("SELECT account_id, broker_login FROM prop_account"):
        owners.setdefault(str(r["broker_login"]), set()).add(
            int(r["account_id"]))
    me = int(account_id)
    seen = [r["broker_login"] for r in rows
            if me in owners.get(str(r["broker_login"]), {me})]
    own = [x for x in seen if me in owners.get(str(x), set())]
    if own and closed_at is None:
        return own[0]
    return seen[0] if seen else None


def journey_curve(conn: sqlite3.Connection, account_id: int) -> dict:
    """One lineage's whole life: the prop's climb and the hedge's cost.

    **THE TWO CURVES SHARE ONE X AND IT IS AN EVENT COUNTER, NOT A CLOCK.**
    `_chart_events` established why for a single series -- a weekend with no
    trades is not two days of flat line, it is nothing. It cannot simply be
    applied twice here: event 5 on the prop is not event 5 on the hedge, so
    two independent counters would draw two curves that LOOK aligned and are
    not, which on a chart whose entire purpose is "when the prop did this,
    the hedge did that" is the one failure that matters. The series is the
    ordered UNION of both sides' events, and every row carries both levels,
    carried forward, so each step line is continuous across the other's
    events.

    What goes on it:

      * the prop, as a PERCENT of the stage it is in -- and measured from
        each stage's own base, because a pass resets the balance. A funded
        account carrying its evaluation's percentage would read as 248% of a
        target it had not been set yet, which is the bug `store/live.py`'s
        `RESET_TO` exists to avoid on the ladder's own curve.
      * the hedge, in DOLLARS, cumulative for this lineage, net of what it
        cost to run (`realised_pnl - exec_cost`, the convention
        `fleet.bankroll` and `hedge_position` already share).
      * the stage boundaries, as marks on both.

    A prop reading is kept only where the BALANCE MOVED. 5,496 readings
    across this lineage are an open position breathing at five-second
    intervals; the dozen that moved are the trades.
    """
    stages = conn.execute("""
        SELECT stage_id, stage, seq, outcome, prop_balance_in,
               prop_balance_out, opened_at, closed_at
          FROM hedge_stage WHERE account_id=? ORDER BY seq, stage_id
    """, (account_id,)).fetchall()
    if not stages:
        return {"ok": False, "reason": "this lineage has no recorded stages",
                "events": [], "spec": None}

    raw: list[dict] = []
    for s in stages:
        base = float(s["prop_balance_in"] or 0.0)
        if base <= 0:
            continue
        login = _stage_login(conn, account_id, s["opened_at"], s["closed_at"])
        if login is None:
            continue
        rows = conn.execute("""
            SELECT at_ts, balance FROM agent_equity
             WHERE role='prop' AND broker_login IS ? AND at_ts >= ?
               AND (? IS NULL OR at_ts <= ?)
             ORDER BY id
        """, (login, s["opened_at"], s["closed_at"], s["closed_at"])).fetchall()
        last = None
        for r in rows:
            bal = float(r["balance"] or 0.0)
            if bal <= 0:
                continue
            # Only the moves. A cent, not an epsilon -- the same threshold
            # `safety._record_reconciliation` uses, and for the same reason:
            # a balance arrives already rounded to the broker's precision.
            if last is not None and abs(bal - last) < 0.005:
                continue
            raw.append({"at": r["at_ts"], "kind": "prop",
                        "prop_pct": round((bal - base) / base * 100.0, 4),
                        "prop_balance": round(bal, 2), "stage": s["stage"],
                        "what": ("stage opened" if last is None else
                                 ("prop won" if bal > last else "prop lost")),
                        "delta": None if last is None else round(bal - last, 2)})
            last = bal
        raw.append({"at": s["opened_at"], "kind": "stage",
                    "stage": s["stage"], "prop_pct": 0.0,
                    "prop_balance": round(base, 2), "delta": None,
                    "what": s["stage"] + " opened"})
        if s["closed_at"]:
            raw.append({"at": s["closed_at"], "kind": "stage",
                        "stage": s["stage"], "delta": None,
                        "what": s["stage"] + " " + str(s["outcome"] or "closed")})

    # The hedge, cumulative and NET. `realised_pnl` is the broker's position
    # profit and excludes commission, so `exec_cost` comes off here -- the
    # same pairing `_lineage_net` and `_hedge_account_row` both use.
    run = 0.0
    for h in conn.execute("""
        SELECT closed_at, realised_pnl, exec_cost, symbol, prop_ticket
          FROM hedge_position
         WHERE account_id=? AND state='closed' AND closed_at IS NOT NULL
         ORDER BY closed_at, prop_ticket
    """, (account_id,)).fetchall():
        d = float(h["realised_pnl"] or 0.0) - float(h["exec_cost"] or 0.0)
        run += d
        raw.append({"at": h["closed_at"], "kind": "hedge",
                    "hedge_d": round(run, 2), "delta": round(d, 2),
                    "what": ("hedge gained" if d >= 0 else "hedge bled"),
                    "symbol": h["symbol"]})

    if not raw:
        return {"ok": False, "reason": "nothing recorded for this lineage yet",
                "events": [], "spec": None}

    raw.sort(key=lambda e: (str(e["at"]), e["kind"] != "stage"))

    # **BOTH LEVELS ON EVERY ROW.** A step line with a null in it stops, and
    # the hedge has six events against the prop's dozens -- so each series
    # carries its last known value across the other's events. Nulls before a
    # series has started are left as nulls on purpose: a hedge drawn at 0
    # before its first pair claims a measurement that had not been made.
    events, pp, hd, stage = [], None, None, None
    for i, e in enumerate(raw):
        if e.get("prop_pct") is not None:
            pp = e["prop_pct"]
        if e.get("hedge_d") is not None:
            hd = e["hedge_d"]
        if e.get("stage"):
            stage = e["stage"]
        events.append({**e, "i": i, "prop_pct": pp, "hedge_d": hd,
                       "stage": stage,
                       "at": db.local_stamp(e["at"], seconds=True)
                                .replace(" ", "T")})

    # **ONE PANEL PER STAGE, BECAUSE A PASS ISSUES A NEW SET OF BOOKS.**
    #
    # eval2 and funded are not two parts of one timeline, they are two
    # different broker accounts with two different bases and two different
    # targets -- account 2's eval2 ran 100,000 -> 105,066.45 on login
    # 14391326 and its funded stage started again from 100,000 on 14433037.
    # Drawn on one continuous axis, +5.07% and +2.49% sit on the same
    # gridline as though they were comparable readings of one quantity, and
    # the eleven days between them are an empty corridor nothing happened
    # in. Breaking the LINE was not enough: the axis still claimed they
    # belonged together.
    #
    # So each stage gets its own plot, titled with what it was and how it
    # ended. The y scales are SHARED across the panels -- computed once
    # below and handed to each -- so the stages stay comparable even though
    # their x axes are their own. That is the one thing faceting would have
    # given for free and it is cheap to do by hand, which buys robustness:
    # a facet whose inner layer needs its own y-resolve for the dual axis is
    # two resolution rules interacting, and this chart cannot afford to
    # render blank.
    pp = [e["prop_pct"] for e in events if e.get("prop_pct") is not None]
    hd = [e["hedge_d"] for e in events if e.get("hedge_d") is not None]
    if not pp:
        return {"ok": False, "reason": "no prop readings for this lineage",
                "panels": [], "events": events}
    dom_p, dom_h = _zero_aligned(min(pp), max(pp), min(hd or [0.0]),
                                 max(hd or [0.0]))

    by_stage: dict[str, list] = {}
    for e in events:
        by_stage.setdefault(e.get("stage") or "?", []).append(e)

    panels = []
    for s in stages:
        rows = by_stage.get(s["stage"])
        if not rows:
            continue
        # Re-indexed from 0 within the panel: `i` is this plot's own event
        # counter, and carrying the lineage-wide index would leave every
        # panel but the first starting at an arbitrary number.
        local = [{**r, "i": n} for n, r in enumerate(rows)]
        panels.append({
            "stage": s["stage"], "outcome": s["outcome"],
            "opened_at": s["opened_at"], "closed_at": s["closed_at"],
            "prop_in": s["prop_balance_in"], "prop_out": s["prop_balance_out"],
            "events": len(local),
            "spec": _journey_spec(local, dom_p, dom_h),
        })

    return {"ok": True, "account_id": account_id, "events": events,
            "stages": [dict(s) for s in stages], "panels": panels}


def _journey_spec(events: list[dict], dom_p: list | None = None,
                  dom_h: list | None = None) -> dict | None:
    """The prop and the hedge over one timeline, as a Vega-Lite spec.

    **A DUAL AXIS, WHICH IS A DELIBERATE DEPARTURE.** Percent on the left for
    the prop, dollars on the right for the hedge. Two y-scales are normally
    the wrong answer -- they can be slid against each other until any two
    lines appear to agree -- so this ships with the three guards that make
    one honest, and none of them is optional:

      1. **Both zeros are on the same gridline.** `_zero_aligned` derives the
         two domains so zero sits at the same fraction of the plot height on
         each, and it EXPANDS the looser scale rather than clipping either.
      2. **Each axis is coloured to its series**, so which line reads which
         scale is never a guess.
      3. **The domains are derived every render** from the data in hand, so
         they cannot be hand-tuned to tell a story.

    The x is the merged event counter from `journey_curve`, so the two series
    are aligned by construction rather than by matching timestamps.

    **SMOOTHED WITH `monotone`, WHICH IS SAFE, AND `basis` WOULD NOT BE.**
    `_equity_spec` draws its balance as a step and says a smooth curve
    invents levels the account never held. That is right for a BALANCE, a
    quantity that genuinely holds and then jumps -- and the note beside it
    that `monotone` "overshoots every corner" is the one part that is not:
    monotone cubic interpolation is shape-preserving by construction and
    cannot leave the interval between two neighbouring points. `basis` and
    `cardinal` are the ones that overshoot, and neither is used here.

    So this chart reads a journey rather than a ledger, and every real
    reading is still drawn as its own point on top of the line -- the curve
    is the shape, the dots are the data.

    The interval selection lives on a unit spec and not the layer root -- a
    param declared up there is not applied to the layers' own scales and the
    chart renders static with no error to say why.
    """
    if not events:
        return None
    ticks = _day_ticks(events)

    grid = "rgba(255,255,255,.05)"
    dim = "#8a93a3"
    # The two series' identities. Everything else on this chart is ink.
    prop_c = "#5e81f4"
    hedge_c = "#e2a03f"

    pp = [e["prop_pct"] for e in events if e.get("prop_pct") is not None]
    hd = [e["hedge_d"] for e in events if e.get("hedge_d") is not None]
    if not pp:
        return None
    # Handed in by `journey_curve` so every panel of one lineage shares a
    # scale; computed here only when a caller wants a single plot.
    if dom_p is None or dom_h is None:
        dom_p, dom_h = _zero_aligned(min(pp), max(pp),
                                     min(hd or [0.0]), max(hd or [0.0]))

    label_expr = ""
    if ticks:
        label_expr = (json.dumps([t["label"] for t in ticks])
                      + "[indexof(" + json.dumps([t["i"] for t in ticks])
                      + ", datum.value)]")
    x = {"field": "i", "type": "quantitative", "title": None,
         "scale": {"zero": False, "nice": False, "padding": 18},
         "axis": {"labelColor": dim, "titleColor": dim,
                  "gridColor": grid, "domainColor": "transparent",
                  "tickColor": "transparent", "labelFontSize": 11}}
    if ticks:
        x["axis"]["values"] = [t["i"] for t in ticks]
        x["axis"]["labelExpr"] = label_expr
    else:
        x["axis"]["labels"] = False

    def yaxis(colour, title, fmt, orient, domain):
        return {"type": "quantitative", "title": title,
                "scale": {"zero": False, "nice": False, "domain": domain},
                "axis": {"orient": orient, "labelColor": colour,
                         "titleColor": colour, "titleFontSize": 11,
                         "gridColor": grid if orient == "left" else None,
                         "grid": orient == "left",
                         "domainColor": "transparent",
                         "tickColor": "transparent",
                         "labelFontSize": 11, "format": fmt, "tickCount": 5}}

    y_p = {"field": "prop_pct",
           **yaxis(prop_c, "prop  %", "+.2f", "left", dom_p)}
    y_h = {"field": "hedge_d",
           **yaxis(hedge_c, "hedge  $", "+,.0f", "right", dom_h)}

    tip = [{"field": "what", "type": "nominal", "title": "what"},
           {"field": "stage", "type": "nominal", "title": "stage"},
           {"field": "delta", "type": "quantitative", "title": "move",
            "format": "+,.2f"},
           {"field": "prop_pct", "type": "quantitative", "title": "prop",
            "format": "+.2f"},
           {"field": "hedge_d", "type": "quantitative", "title": "hedge $",
            "format": "+,.2f"},
           {"field": "at", "type": "temporal", "title": "when",
            "format": "%a %d %b %H:%M"}]

    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "background": "transparent", "width": "container", "height": 260,
        "padding": {"top": 10, "right": 8, "bottom": 4, "left": 4},
        "data": {"values": events},
        "encoding": {"x": x},
        # THE ZERO BOTH AXES SHARE, drawn once. `_zero_aligned` guarantees
        # the two scales put their zero on this same line, so one rule says
        # it for both -- and a reference line needs `"x": None` explicitly
        # or Vega inherits the top-level x FIELD and draws one VERTICAL rule
        # per row. That is the white hatching `_equity_spec` had to fix.
        "layer": [
            {"mark": {"type": "rule", "color": "rgba(255,255,255,.22)",
                      "strokeDash": [3, 4], "strokeWidth": 1},
             "encoding": {"y": {"datum": 0, "type": "quantitative",
                                "scale": y_p["scale"], "axis": None},
                          "x": None}},
            # Stage boundaries, behind both series.
            {"transform": [{"filter": "datum.kind === 'stage'"}],
             "mark": {"type": "rule", "color": "rgba(255,255,255,.16)",
                      "strokeWidth": 1},
             "encoding": {"tooltip": tip}},
            # **A PASS IS NOT A FALL, AND THE LINE DREW IT AS ONE.**
            # The prop is measured from each stage's OWN base, because
            # passing resets the balance -- so account 2's eval2 ends at
            # +5.07% and its funded stage opens at 0.00%, and a single
            # connected line drops five points straight down on the day the
            # account SUCCEEDED. The worst reading a chart can offer: the
            # best thing that happened to this lineage drawn exactly like
            # the thing that kills one.
            #
            # `detail` on the stage splits it into one line per stage, so
            # there is no segment between them to misread. The stage rules
            # already mark where the break is. Same lesson as
            # `raw_balance_after` in the simulator's calendar -- "the cell
            # that earned the pass must show the number that earned it" --
            # and as `_phase_reset_is_not_a_loss` in the daily guard.
            {"mark": {"type": "line", "color": prop_c, "strokeWidth": 2.5,
                      "interpolate": "monotone",
                      "strokeJoin": "round", "strokeCap": "round"},
             "params": [{"name": "span",
                         "select": {"type": "interval",
                                    "encodings": ["x"]},
                         "bind": "scales"}],
             # No `detail` on the stage any more: a panel IS one stage, so
             # there is no boundary inside it for a line to cross.
             "encoding": {"y": y_p}},
            # The hedge is ONE line across the whole lineage, deliberately:
            # its money does not reset at a stage boundary, it accumulates,
            # which is the asymmetry the two series exist to show.
            {"mark": {"type": "line", "color": hedge_c, "strokeWidth": 2.5,
                      "interpolate": "monotone",
                      "strokeJoin": "round", "strokeCap": "round"},
             "encoding": {"y": y_h}},
            {"transform": [{"filter": "datum.kind === 'prop'"}],
             "mark": {"type": "point", "filled": True, "size": 46,
                      "color": prop_c, "stroke": "#0d1117",
                      "strokeWidth": 1.2},
             "encoding": {"y": y_p, "tooltip": tip}},
            {"transform": [{"filter": "datum.kind === 'hedge'"}],
             "mark": {"type": "point", "filled": True, "size": 46,
                      "color": hedge_c, "stroke": "#0d1117",
                      "strokeWidth": 1.2},
             "encoding": {"y": y_h, "tooltip": tip}},
        ],
        # Two scales, declared. Without this Vega merges them and the
        # dollars and the percent share one domain, which is the chart
        # silently becoming nonsense rather than failing.
        "resolve": {"scale": {"y": "independent"},
                    "axis": {"y": "independent"}},
    }


def _zero_aligned(lo_a: float, hi_a: float, lo_b: float,
                  hi_b: float) -> tuple[list, list]:
    """Two domains, each symmetric about zero, so their zeros coincide.

    **THE GUARD THAT MAKES A DUAL AXIS HONEST.** Two y-scales can be slid
    against each other until any two series appear to agree or to diverge,
    which is why one axis is the house rule, and why this chart -- which
    departs from it deliberately, percent for the prop against dollars for
    the hedge -- has to pin the one thing that could otherwise be fiddled.
    Each domain is `[-m, +m]` on its own largest excursion, so zero is the
    centre line of both and the reader can trust a crossing.

    **SYMMETRIC RATHER THAN TIGHT, AND THAT IS THE SECOND ATTEMPT.** The
    first version took the fraction of the height below zero that each
    series needed and used the larger -- tighter, and it collapsed on the
    commonest shape this chart has. Account 1 is the case: the prop fell to
    -9.93% and never rose, the hedge gained to +562.18 and never fell, so
    one series wanted zero at the very top and the other at the very bottom.
    The fraction came out at exactly 1.0, the fit then allowed the hedge no
    room ABOVE zero at all, and a domain of [-1e-9, +1e-9] silently put a
    562-dollar line off the top of the plot. A guard that hides data to keep
    its promise is worse than no guard, and clamping the fraction away from
    the ends only trades the clipping for squashing the same line into 5% of
    the height.

    A series living wholly on one side therefore uses half the plot. That is
    the honest cost of a shared zero, and it is the right trade here: both
    quantities genuinely can go either way, and a prop that is down while
    its hedge is up is the shape the reader is looking for.

    Derived on every render from the data in hand, so the scales cannot be
    chosen to tell a story.
    """
    span_a = max(abs(lo_a), abs(hi_a))
    span_b = max(abs(lo_b), abs(hi_b))
    # A lineage that has not moved yet still needs a drawable axis.
    span_a = span_a if span_a > 1e-9 else 1.0
    span_b = span_b if span_b > 1e-9 else 1.0
    pad_a = span_a * 0.08
    pad_b = span_b * 0.08
    return ([round(-span_a - pad_a, 4), round(span_a + pad_a, 4)],
            [round(-span_b - pad_b, 4), round(span_b + pad_b, 4)])


def _equity_spec(points: list[dict],
                 movements: list[dict] | None = None) -> dict | None:
    """The hedge account's history, as a Vega-Lite spec built here.

    **ONE STEP PER EVENT, NOT ONE POINT PER READING.** See `_chart_events`.
    The x axis is therefore an event counter and not a clock: a weekend with
    no trades in it is not two days of flat line, it is nothing, because
    nothing happened. Day labels keep it legible; every tooltip carries the
    real timestamp.

    What it shows:

      * the balance as a **step** line -- which is what a balance does. It
        holds a value and then jumps; drawing it as a smooth curve implied a
        continuous quantity that does not exist.
      * the dashed line is the CAPITAL STANDING IN THE ACCOUNT, as a step
        of its own -- see `_chart_events`. It was `hedge_account.opening`,
        every funding row ever added together, so a 2,635.81 top-up that put
        a drawn-down float back to 3,000 moved the line to 5,635.81 and left
        it hanging a third of the plot above a curve that had never been
        near it. The band between the two is now what it reads as: how far
        ahead of, or behind, the money committed this account is.
      * **a withdrawal is drawn in amber and a funding in teal**, as the
        coloured step itself and not merely a marker. It is the largest move
        on this account's history (-588.58 against trades of a few hundred)
        and drawn like a trade it is the worst-looking loss on the chart,
        which it is not: that money went to the bankroll on purpose.
      * trades are green up and red down, which the old all-green dot could
        not say.

    Three bugs it also fixes, all of them visible in the screenshot that
    prompted the rewrite:

      * the opening-balance `rule` inherited the top-level `x` FIELD, so Vega
        drew **one vertical dashed rule per data point** -- 1,353 of them,
        from the funding line down to the axis. That is the white hatching.
        A reference line needs `"x": null`, explicitly.
      * `interpolate: monotone` on a step series overshoots every corner and
        invents balances the account never held.
      * the y axis was equity, so an open hedge's floating loss dragged the
        line to 2,400 and back twice an hour.

    DRAG TO PAN, WHEEL TO ZOOM. The interval selection must live on a unit
    spec rather than the `layer` root -- a param declared up there is not
    applied to the layers' own scales and the chart renders static with no
    error to say why.
    """
    events = _chart_events(points, movements)
    if not events:
        return None
    ticks = _day_ticks(events)

    grid = "rgba(255,255,255,.05)"
    dim = "#8a93a3"
    blue = "#5e81f4"
    # Every colour encoding below says `"scale": None` and reads `colour`
    # off the row. See `EVENT_COLOUR`.

    # THE ACCOUNT'S OWN RANGE, with a margin, rather than whatever `nice`
    # rounds outward to. A series living between 2,296 and 3,588 was given an
    # axis from 2,000, so a sixth of the plot was empty.
    levels = ([e["balance"] for e in events]
              + [e["capital"] for e in events])
    lo, hi = min(levels), max(levels)
    margin = max(1.0, (hi - lo) * 0.09)

    label_expr = ""
    if ticks:
        label_expr = (json.dumps([t["label"] for t in ticks])
                      + "[indexof(" + json.dumps([t["i"] for t in ticks])
                      + ", datum.value)]")
    x = {"field": "i", "type": "quantitative", "title": None,
         "scale": {"zero": False, "nice": False, "padding": 18},
         "axis": {"labelColor": dim, "titleColor": dim,
                  # The day separators and their labels are the same
                  # mechanism, so they cannot drift apart.
                  "grid": True, "gridColor": "rgba(255,255,255,.07)",
                  "gridDash": [2, 4],
                  "domainColor": "rgba(255,255,255,.12)",
                  "tickColor": "transparent", "labelAngle": 0,
                  # The first and last labels sit ON the plot edges, so
                  # without this they hang off both sides of it.
                  "labelFlush": True,
                  "labelFontSize": 11, "labelPadding": 6}}
    if ticks:
        # Only when there ARE days to mark. `"values": None` is not the same
        # as leaving it out, and an empty axis is not the same as a default.
        x["axis"]["values"] = [t["i"] for t in ticks]
        x["axis"]["labelExpr"] = label_expr
    else:
        x["axis"]["labels"] = False
    y = {"field": "balance", "type": "quantitative", "title": None,
         "scale": {"zero": False, "nice": False,
                   "domain": [round(lo - margin, 2), round(hi + margin, 2)]},
         "axis": {"labelColor": dim, "titleColor": dim, "gridColor": grid,
                  "domainColor": "transparent", "tickColor": "transparent",
                  "labelFontSize": 11, "format": ",.0f", "tickCount": 5}}
    tip = [{"field": "what", "type": "nominal", "title": "what"},
           {"field": "delta", "type": "quantitative", "title": "amount",
            "format": "+,.2f"},
           {"field": "balance", "type": "quantitative", "title": "balance",
            "format": ",.2f"},
           # What the dashed line is AT THIS POINT, so the band can be read
           # off a single hover rather than measured against the axis.
           {"field": "capital", "type": "quantitative", "title": "capital in",
            "format": ",.2f"},
           {"field": "at", "type": "temporal", "title": "when",
            "format": "%a %d %b %H:%M"}]

    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "background": "transparent", "width": "container", "height": 300,
        "padding": {"top": 10, "right": 14, "bottom": 4, "left": 4},
        "data": {"values": events},
        "encoding": {"x": x},
        "layer": [
            # THE BAND, drawn first so everything else sits over it, and
            # filled between the balance and the capital line rather than
            # down to a fixed level.
            #
            # IT CARRIES THE Y AXIS, and it has to be the FIRST layer that
            # mentions y. Vega-Lite merges the y scale across layers and
            # then has several axis definitions to reconcile; the first one
            # wins and the rest are dropped. Putting the capital line ahead
            # of this took the styled axis with it -- and writing
            # `"axis": None` on that layer to say "this one has no axis of
            # its own" suppressed the merged axis entirely, so the chart
            # came out with no y labels at all.
            {"mark": {"type": "area", "color": blue, "opacity": 0.13,
                      "interpolate": "step-after", "line": False},
             "encoding": {"y": y,
                          "y2": {"field": "capital"}}},
            # THE CAPITAL STANDING IN THE ACCOUNT. A LINE, not a `rule`:
            # it is a quantity with a history, and the one thing it must be
            # able to do is step when money is paid in or taken out. As a
            # rule at a single `datum` it could only ever be the total of
            # every funding, which on an account that has been topped up is
            # a level the balance has never held.
            #
            # It is also why the old layer needed `"x": null` -- a `rule`
            # inherits the top-level x FIELD and becomes one VERTICAL line
            # per row, which on the live account was 1,353 dashed white
            # verticals hanging off the funding line. A line encodes x
            # properly and cannot take that shape at all.
            {"mark": {"type": "line", "color": "rgba(255,255,255,.28)",
                      "strokeDash": [4, 6], "strokeWidth": 1,
                      "interpolate": "step-after"},
             "encoding": {"y": {"field": "capital", "type": "quantitative",
                                "scale": y["scale"]}}},
            {"mark": {"type": "line", "color": blue, "strokeWidth": 2,
                      "interpolate": "step-after",
                      "strokeJoin": "round", "strokeCap": "round"},
             # HERE, not at the top level. See the docstring.
             "params": [{"name": "span",
                         "select": {"type": "interval",
                                    "encodings": ["x", "y"]},
                         "bind": "scales"}],
             "encoding": {"y": y}},
            # THE MOVE ITSELF, IN THE COLOUR OF WHAT CAUSED IT. Drawn over the
            # step the line already made, so the jump is the thing that
            # carries the meaning rather than a marker beside it.
            {"transform": [{"filter": "datum.kind === 'withdrawal' "
                                      "|| datum.kind === 'funding'"}],
             "mark": {"type": "rule", "strokeWidth": 3, "strokeCap": "round"},
             "encoding": {"y": {"field": "before", "type": "quantitative"},
                          "y2": {"field": "balance"},
                          "color": {"field": "colour", "type": "nominal",
                                    "scale": None, "legend": None},
                          "tooltip": tip}},
            # The balance rose, or it fell. Green and red say only that --
            # which is all the readings support, because a broker folds a
            # settled hedge and the commission on the next one into the same
            # move. The tooltip gives the exact amount and calls it what it
            # is: a balance change.
            {"transform": [{"filter": "datum.kind === 'up' "
                                      "|| datum.kind === 'down'"}],
             "mark": {"type": "point", "filled": True, "size": 60,
                      "stroke": "#0d1117", "strokeWidth": 1.5},
             "encoding": {"y": {"field": "balance", "type": "quantitative"},
                          "color": {"field": "colour", "type": "nominal",
                                    "scale": None, "legend": None},
                          "tooltip": tip}},
            {"transform": [{"filter": "datum.kind === 'withdrawal' "
                                      "|| datum.kind === 'funding'"}],
             "mark": {"type": "point", "filled": True, "size": 110,
                      "shape": "diamond", "stroke": "#0d1117",
                      "strokeWidth": 1.5},
             "encoding": {"y": {"field": "balance", "type": "quantitative"},
                          "color": {"field": "colour", "type": "nominal",
                                    "scale": None, "legend": None},
                          "tooltip": tip}},
            # WHERE IT IS RIGHT NOW, hollow, because nothing has settled it.
            # If a hedge is open its equity is somewhere else, and this is the
            # only place on the chart those two numbers differ.
            {"transform": [{"filter": "datum.kind === 'now'"}],
             "mark": {"type": "point", "filled": False, "size": 80,
                      "stroke": blue, "strokeWidth": 2},
             "encoding": {"y": {"field": "balance", "type": "quantitative"},
                          "tooltip": [
                              {"field": "balance", "type": "quantitative",
                               "title": "balance", "format": ",.2f"},
                              {"field": "equity", "type": "quantitative",
                               "title": "equity now", "format": ",.2f"},
                              {"field": "at", "type": "temporal",
                               "title": "as of", "format": "%a %d %b %H:%M"}]}},
            # AND WHAT IS OPEN RIGHT NOW: a dotted reach from the settled
            # balance to where equity actually is. Drawn only when they
            # differ, which is only when a hedge is running.
            {"transform": [{"filter": "datum.kind === 'now' "
                                      "&& abs(datum.floating) > 0.01"}],
             "mark": {"type": "rule", "color": "rgba(94,129,244,.55)",
                      "strokeDash": [2, 3], "strokeWidth": 1.5},
             "encoding": {"y": {"field": "balance", "type": "quantitative"},
                          "y2": {"field": "equity"}}},
            {"transform": [{"filter": "datum.kind === 'now' "
                                      "&& abs(datum.floating) > 0.01"}],
             "mark": {"type": "point", "filled": False, "size": 55,
                      "stroke": "rgba(94,129,244,.8)", "strokeWidth": 1.5,
                      "strokeDash": [2, 2]},
             "encoding": {"y": {"field": "equity", "type": "quantitative"},
                          "tooltip": [
                              {"field": "floating", "type": "quantitative",
                               "title": "open right now", "format": "+,.2f"},
                              {"field": "equity", "type": "quantitative",
                               "title": "equity", "format": ",.2f"},
                              {"field": "balance", "type": "quantitative",
                               "title": "settled balance", "format": ",.2f"}]}},
            # An invisible wide target, so the hover works between the dots.
            {"mark": {"type": "point", "opacity": 0, "size": 400},
             "encoding": {"y": y, "tooltip": tip}},
        ],
        "config": {"view": {"stroke": None},
                   "axis": {"labelFont": "inherit", "titleFont": "inherit"}},
    }


def hedge(conn: sqlite3.Connection, hedge_account_id: int | None = None) -> dict:
    """The Hedge tab: the accounts, and everything about one of them.

    Its own endpoint rather than a corner of `/factory/journey`, for two
    reasons. The hedge account is not part of an attempt's journey -- it
    outlives every attempt and is the thing they are all paid for out of -- and
    a chart that can be zoomed needs more points than a 4-second poll can
    carry.
    """
    accounts = hedge_accounts(conn)
    if not accounts:
        return {"accounts": [], "selected": None, "transfer_offer": None,
                "bankroll": _factory_bankroll(conn)}
    chosen = None
    if hedge_account_id:
        chosen = next((a for a in accounts
                       if a["hedge_account_id"] == int(hedge_account_id)), None)
    if chosen is None:
        chosen = accounts[0]            # active first, by hedge_accounts' order
    hid = chosen["hedge_account_id"]
    curve = _equity_curve(conn, hid)
    movements = hedge_movements(conn, hid)
    events = _chart_events(curve, movements)

    # WHAT IS STANDING IN THERE AS CAPITAL, which is a different question
    # from `opening` and was being answered with it. `opening` is every
    # funding row added together, because that is what `reconcile`'s book is
    # built from and it must stay that -- but as "what did I put in" it reads
    # 5,635.81 on an account whose float is 3,000, because 2,635.81 of it
    # replaced money trading had lost. The Profit card then showed -2,638.26
    # on an account that is up, and the Withdraw form, which prefills the
    # profit, offered nothing to take.
    #
    # Only the chart series knows: telling a top-up from new capital needs
    # the balance at the moment the money moved. See `_chart_events`.
    if events:
        chosen = dict(chosen)
        chosen["capital"] = events[-1]["capital"]
        bal = chosen["balance"]
        chosen["profit"] = (None if bal is None
                            else round(bal - chosen["capital"], 2))
        # AND WHAT THE FLOAT HAS MADE OVERALL -- the one figure that needs no
        # judgement about which transfer was what. Everything paid in, against
        # everything taken out plus what is still sitting there.
        chosen["net_profit"] = (
            None if bal is None
            else round(bal + chosen["withdrawn"] - chosen["funded"], 2))
    return {
        "accounts": accounts,
        "selected": chosen,
        "curve": curve,
        "curve_spec": _equity_spec(curve, movements),
        # MONEY THE MONEY TABLE LISTS AND THE CHART COULD NOT DRAW. Empty is
        # the ordinary answer and the one worth asserting; anything else is
        # the two records disagreeing, and the page says which rows.
        "curve_unplaced": _unplaced_movements(events, movements),
        "movements": movements,
        "reconciliation": reconcile(conn, hid),
        # **THE SHADOW ALLOCATOR, ON THE PAGE** (multi-hedge Phase 1 item
        # 6). Shadow numbers nobody can see are numbers nobody checks, and
        # checking them against what the system actually did is the whole
        # purpose of the phase -- and the gate in front of Phase 2.
        "allocation": allocation(conn),
        # **THE DRIFT, PHRASED AS A QUESTION RATHER THAN AN ACCUSATION.**
        # Same arithmetic as `reconciliation` above; see `transfer_offer`
        # for why that difference removes a whole class of error.
        "transfer_offer": transfer_offer(conn, hid),
        "bankroll": _factory_bankroll(conn),
        # Which attempts this account carried, so "what did it earn, and on
        # what" is one question rather than two tabs.
        # The attempts this account carried -- plus the one running on it now,
        # whose stage may predate the column (and whose first pair may not have
        # been placed yet). Leaving it out hid the live attempt from the tab
        # that is supposed to show what the money is doing.
        "attempts": [dict(r) for r in conn.execute("""
            SELECT s.account_id, s.stage, s.outcome, s.hedge_pnl, s.exec_cost,
                   s.pairs, s.opened_at, s.closed_at, a.close_reason
              FROM hedge_stage s JOIN prop_account a USING (account_id)
             WHERE s.hedge_account_id=?
                OR (s.hedge_account_id IS NULL AND s.outcome='running'
                    AND a.closed_at IS NULL AND ? = (
                        SELECT hedge_account_id FROM hedge_account
                         ORDER BY status='active' DESC, last_seen DESC LIMIT 1))
             ORDER BY s.stage_id DESC""", (hid, hid))],
    }


def hedge_account_create(conn: sqlite3.Connection, body: dict, *,
                         actor: str) -> dict:
    """Write a hedge account down before any agent has reported it.

    **THE NORMAL WAY IN IS STILL THE AGENT**, and this is deliberately the
    lesser path. A heartbeat carries the login, the balance, the equity, the
    free margin and the currency, all read off the terminal that will place the
    orders -- the one source that cannot be mistyped, and the one that proves
    something can actually trade there. `hedge_account_save` has refused to
    create since the registry existed, for a reason that has not gone away.

    What this is for is the gap that reason leaves: an account whose agent is
    not running, that you nevertheless need in the books now -- most often to
    record what it was funded with before the money is forgotten.

    **The row it writes is UNCLAIMED and the whole system can see it.**
    `node_id` and `last_seen` stay NULL until a heartbeat names this login, so
    `unclaimed` is derived from the fact rather than from a flag that could go
    stale. The status is `discovered`, never `active`: the active account is
    where hedges are SENT, and sending to a login no agent holds is the failure
    this guard exists to prevent. `hedge_account_save` can promote it once an
    agent has claimed it.

    When the agent does start, it reports this same login, `_hedge_account_for`
    matches on it, and the row is adopted -- balance, equity and `node_id`
    filled in on the first heartbeat. There is no second row and no merge.
    """
    login = str(body.get("broker_login") or "").strip()
    if not login:
        return _refuse("broker_login is required -- it is what the agent will "
                       "report, and what this row is matched on when it does")

    existing = conn.execute(
        "SELECT hedge_account_id, label, status, node_id FROM hedge_account "
        "WHERE broker_login=?", (login,)).fetchone()
    if existing is not None:
        return _refuse(
            f"login {login} is already here as "
            f"{existing['label'] or 'hedge account ' + str(existing['hedge_account_id'])}"
            + (" and an agent is reporting it" if existing["node_id"] else ""),
            hedge_account_id=existing["hedge_account_id"])

    stamp = now()
    conn.execute("""INSERT INTO hedge_account (label, broker, broker_login,
                        broker_server, currency, first_seen, status, note)
                    VALUES (?,?,?,?,?,?, 'discovered', ?)""",
                 (str(body.get("label") or "").strip() or None,
                  str(body.get("broker") or "").strip() or None,
                  login,
                  str(body.get("broker_server") or "").strip() or None,
                  (str(body.get("currency") or "").strip() or "USD").upper(),
                  stamp,
                  str(body.get("note") or "").strip()
                  or "added by hand; no agent has reported this login yet"))
    hid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    safety.audit(conn, actor, "factory.hedge_account_create", "hedge_account",
                 hid, after={"broker_login": login, "status": "discovered",
                             "unclaimed": True})
    return _ok(hedge_account_id=hid, broker_login=login, unclaimed=True)


def hedge_account_save(conn: sqlite3.Connection, body: dict, *,
                       actor: str) -> dict:
    """Label an account, or hand the active flag to a different one.

    Not a create -- `hedge_account_create` is, and it is deliberately separate
    so that the ordinary edit path cannot conjure a row by being handed an id
    that does not exist. An account normally arrives by the agent reporting a
    login this registry has not seen, which is the one source that cannot be
    mistyped, and what a human knows that a broker API does not is what to call
    it and which one is in use.
    """
    hid = body.get("hedge_account_id")
    if not hid:
        return _refuse("hedge_account_id is required")
    row = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                       (hid,)).fetchone()
    if row is None:
        return _refuse(f"no hedge account {hid}")

    before, after = {}, {}
    for field in ("label", "broker", "broker_server", "note"):
        if body.get(field) is None:
            continue
        value = str(body[field]).strip() or None
        if value != row[field]:
            before[field], after[field] = row[field], value
            conn.execute(f"UPDATE hedge_account SET {field}=? "
                         "WHERE hedge_account_id=?", (value, hid))

    want = str(body.get("status") or "").strip().lower()
    if want and want != row["status"]:
        if want not in ("discovered", "active", "retired"):
            return _refuse("status must be discovered, active or retired")
        if want == "active":
            if row["closed_at"] is not None:
                return _refuse(
                    f"{row['broker_login']} is retired. Reopen it by clearing "
                    f"its closing balance first - a retired account that comes "
                    f"back is a different thing from one that never left.")
            # **ACTIVE IS WHERE HEDGES ARE SENT.** A row written by hand that
            # no heartbeat has ever claimed has no terminal behind it, so
            # making it active would point the mandate at a login nothing can
            # place an order on -- and every prop position opened after that
            # would go unmirrored while the page showed a healthy active
            # account. `hedge_account_create` can write the row; only an agent
            # can make it the one in use.
            if row["node_id"] is None and row["last_seen"] is None:
                return _refuse(
                    f"no agent has ever reported {row['broker_login']}, so "
                    f"nothing can place a hedge there. Start the hedge agent "
                    f"against that login - it claims this row on its first "
                    f"heartbeat, and then it can be made active.")
            # ONE ACTIVE ACCOUNT. Hedges are placed by one agent on one
            # terminal, so two accounts marked active is a claim the system
            # cannot honour -- and whichever one `active_hedge_account` picked
            # would then be deciding the chart, the reconciliation and the
            # default fee source.
            conn.execute("UPDATE hedge_account SET status='discovered' "
                         "WHERE status='active' AND hedge_account_id<>?", (hid,))
        before["status"], after["status"] = row["status"], want
        conn.execute("UPDATE hedge_account SET status=? WHERE hedge_account_id=?",
                     (want, hid))

    if not after:
        return _ok(hedge_account_id=int(hid), changed=False)
    safety.audit(conn, actor, "factory.hedge_account_save", "hedge_account",
                 str(hid), before=before, after=after)
    return _ok(hedge_account_id=int(hid), changed=True, **after)


def hedge_movement(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Capital into a hedge account, or money out of it.

    Two directions and they are not symmetrical in meaning:

      * **funding** is the bankroll putting capital at a broker. It is not
        spent -- it is the same money, somewhere it can carry a hedge.
      * **a withdrawal** is that float coming back. Taking the profit off a
        blown attempt is this: the account goes 3,573.98 -> 3,000.00 and the
        bankroll gains 573.98, which is what pays for the next evaluation.

    RECORDING IS NOT OPTIONAL, even though withdrawing is. An unrecorded
    movement is indistinguishable from the ledger losing a pair's P&L, which is
    exactly the failure that cost attempt 13 its accuracy -- and with the
    movement on record the reconciliation clears itself instead of standing
    there accusing the books of something the operator did on purpose.
    """
    hid = body.get("hedge_account_id")
    if not hid:
        row = active_hedge_account(conn)
        if row is None:
            return _refuse("no hedge account has reported yet")
        hid = int(row["hedge_account_id"])
    row = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                       (hid,)).fetchone()
    if row is None:
        return _refuse(f"no hedge account {hid}")

    kind = str(body.get("kind") or "").strip().lower()
    aliases = {"funding": "hedge_funding", "deposit": "hedge_funding",
               "in": "hedge_funding", "hedge_funding": "hedge_funding",
               "withdrawal": "hedge_withdrawal", "out": "hedge_withdrawal",
               "profit": "hedge_withdrawal",
               "hedge_withdrawal": "hedge_withdrawal"}
    kind = aliases.get(kind, "")
    if not kind:
        return _refuse("kind must be 'funding' (money in) or 'withdrawal' "
                       "(money out)")
    try:
        amount = abs(float(body.get("amount")))
    except (TypeError, ValueError):
        return _refuse(f"amount {body.get('amount')!r} is not a number")
    if amount <= 0:
        return _refuse("amount must be more than zero")

    acct = _hedge_account_row(conn, row)
    if kind == "hedge_withdrawal":
        # The broker's balance is the ceiling, not the book: you cannot take out
        # money that is not there, whatever the books say -- and if the two
        # disagree, the reconciliation is the thing to look at first.
        held = acct["balance"]
        if held is not None and amount > held + 1e-9:
            return _refuse(
                f"{acct['label']} holds {held:,.2f}; {amount:,.2f} cannot come "
                f"out of it.")

    # **THE SAME MOVEMENT TWICE IS A CLICK, NOT A DECISION.**
    #
    # 4 Nov 2026, 00:40: two `hedge_withdrawal` rows of 571.14 on account 1,
    # fifteen seconds apart, both noted "pull", two minutes after funding the
    # float 571.14. Both went through, because each one on its own was
    # legitimate -- the float held the money, so the balance ceiling above
    # passed, and the books reconciled to the cent afterwards because the
    # money really had moved twice. **A correct ledger of a mistake is still
    # a mistake**, and this one drains the float, which is the account whose
    # thinness the capacity ceiling exists to shout about.
    #
    # Nothing is blocked outright: the operator says yes and it goes
    # through. What is refused is the SILENT repeat, which is the only form
    # the fault takes. Amounts are compared to the cent because a genuine
    # second pull of a different profit is a different number, and the
    # window is deliberately short -- two deliberate transfers of the same
    # size minutes apart are a real thing, a double-click is not.
    if not body.get("duplicate_ok"):
        prior = conn.execute(
            "SELECT flow_id, amount, at_ts, note FROM cash_flow "
            " WHERE hedge_account_id=? AND kind=? "
            "   AND ABS(ABS(amount) - ?) < 0.005 "
            " ORDER BY at_ts DESC, flow_id DESC LIMIT 1",
            (int(hid), kind, amount)).fetchone()
        if prior is not None:
            try:
                age = (datetime.fromisoformat(now())
                       - datetime.fromisoformat(str(prior["at_ts"]))
                       ).total_seconds()
            except (ValueError, TypeError):
                age = None
            if age is not None and 0 <= age <= DUPLICATE_TRANSFER_SECONDS:
                word = ("funded" if kind == "hedge_funding" else "withdrew")
                return _refuse(
                    f"{acct['label']} already {word} {amount:,.2f} "
                    f"{int(age)}s ago (#{prior['flow_id']}"
                    + (f", '{prior['note']}'" if prior["note"] else "")
                    + "). Two identical transfers a few seconds apart are "
                      "almost always one click counted twice, and this one "
                      "moves real money out of the float. Send it again to "
                      "record it deliberately.",
                    duplicate={"flow_id": int(prior["flow_id"]),
                               "amount": abs(float(prior["amount"])),
                               "at_ts": str(prior["at_ts"]),
                               "seconds_ago": int(age),
                               "note": prior["note"]})

    booked = control.cash_add(
        conn, kind=kind, amount=amount, hedge_account_id=int(hid),
        currency=row["currency"] or "USD", at_ts=body.get("at_ts"),
        reference=body.get("reference"), note=body.get("note"), actor=actor)
    if not booked.get("ok", True):
        return booked

    # The movement may be exactly what the drift was: ask again rather than
    # leave a warning standing about money the operator has just explained.
    _check_reconciliation(conn, int(hid))
    safety.audit(conn, actor, "factory.hedge_movement", "hedge_account",
                 str(hid), after={"kind": kind, "amount": amount,
                                  "note": body.get("note")})
    after = _hedge_account_row(conn, conn.execute(
        "SELECT * FROM hedge_account WHERE hedge_account_id=?", (hid,)).fetchone())
    return _ok(hedge_account_id=int(hid), kind=kind, amount=amount,
               funded=after["funded"], book=after["book"],
               balance=after["balance"], drift=after["drift"])


def hedge_retire(conn: sqlite3.Connection, body: dict, *, actor: str) -> dict:
    """Close an account's record, with the balance it finished on.

    Retiring is not deleting, and the row is not optional history: the attempts
    it carried are settled against it, and its funding rows are what explain
    where the bankroll went. What retiring does is stop it being the account
    the chart, the reconciliation and the default fee source all mean.
    """
    hid = body.get("hedge_account_id")
    if not hid:
        return _refuse("hedge_account_id is required")
    row = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                       (hid,)).fetchone()
    if row is None:
        return _refuse(f"no hedge account {hid}")
    if row["closed_at"] is not None:
        return _refuse(f"{row['broker_login']} is already retired")

    open_pairs = conn.execute(
        "SELECT COUNT(*) n FROM hedge_position "
        "WHERE hedge_account_id=? AND state IN ('open','pending','held')",
        (hid,)).fetchone()["n"]
    if open_pairs and not body.get("force"):
        return _refuse(
            f"{row['broker_login']} still carries {open_pairs} live hedge "
            f"pair(s). Retiring it would leave them attached to an account "
            f"nothing is watching.")

    acct = _hedge_account_row(conn, row)
    closing = body.get("closing_balance")
    closing = acct["balance"] if closing is None else abs(float(closing))
    conn.execute("""UPDATE hedge_account
                       SET status='retired', closed_at=?, closing_balance=?,
                           note=COALESCE(?, note)
                     WHERE hedge_account_id=?""",
                 (now(), closing, body.get("note"), hid))
    safety.clear_alert(conn, f"hedge_ledger_drift:{hid}")
    safety.audit(conn, actor, "factory.hedge_retire", "hedge_account", str(hid),
                 before={"status": row["status"]},
                 after={"status": "retired", "closing_balance": closing,
                        "book": acct["book"], "drift": acct["drift"]})
    return _ok(hedge_account_id=int(hid), closing_balance=closing,
               book=acct["book"], drift=acct["drift"])


# The firms whose money is the factory's, as opposed to the ladder's. Read from
# the attempts that have a hedge ledger rather than hardcoded, so adding a firm
# needs no change here.
def _factory_firms(conn: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(r["firm_id"] for r in conn.execute(
        "SELECT DISTINCT a.firm_id FROM prop_account a "
        "JOIN hedge_ledger l USING (account_id)"))


def _factory_bankroll(conn: sqlite3.Connection) -> dict:
    """The bankroll, the factory's half of it.

    `cash_flow` has always been shared with the ladder -- a $3,500 deposit and
    five August fees the hedge system never spent or earned -- so the unscoped
    figure described a different experiment. With no factory firms yet the
    answer is the whole table, which is correct: there is nothing to separate.
    """
    firms = _factory_firms(conn)
    # **NO LADDER, NOTHING TO SEPARATE.** Scoping drops untagged capital,
    # which is right only while a second experiment could own it. With every
    # account on the box a factory one, an untagged deposit is the factory's:
    # 9 Dec (fresh test DB) the $8,000 deposit was dropped while the fees and
    # the hedge funding it paid for were kept, and Economics read -8,000
    # available with 0 cash in.
    ladder = conn.execute(
        "SELECT 1 FROM prop_account a WHERE NOT EXISTS (SELECT 1 FROM "
        "hedge_ledger l WHERE l.account_id = a.account_id) LIMIT 1").fetchone()
    return fleet.bankroll(conn, firms if (firms and ladder) else None)


# ---------------------------------------------------------------------------

def _percentile(conn: sqlite3.Connection, column: str, pct: float) -> float:
    """Nearest-rank percentile, straight out of SQLite.

    Averages hide the thing that costs money: one 1,557ms fill cost more entry
    basis than the two trades either side of it combined, and an average over
    four trades barely moved. p95 is what shows that.
    """
    n = conn.execute(f"SELECT COUNT(*) c FROM hedge_position "
                     f"WHERE {column} IS NOT NULL").fetchone()["c"]
    if not n:
        return 0.0
    offset = min(n - 1, max(0, int(round(pct * (n - 1)))))
    row = conn.execute(
        f"SELECT {column} v FROM hedge_position WHERE {column} IS NOT NULL "
        f"ORDER BY {column} LIMIT 1 OFFSET ?", (offset,)).fetchone()
    return float(row["v"] or 0.0)


def _which_lineage(conn: sqlite3.Connection,
                   asked) -> tuple[int | None, str]:
    """The lineage an irreversible operation is about.

    **UNNAMED IS ONLY AN ANSWER WHILE THERE IS ONE.** It used to mean "the
    newest", so BLOWN pressed on the card of account 1 settled account 2.
    """
    if asked:
        return int(asked), ""
    ids = hedger.open_lineages(conn)
    if len(ids) == 1:
        return ids[0], ""
    if not ids:
        return None, "no active factory lineage"
    return None, (f"{len(ids)} lineages are open "
                  f"({', '.join(map(str, ids))}) -- say which account_id")


def _active_id(conn: sqlite3.Connection) -> int | None:
    row = active_lineage(conn)
    return int(row["account_id"]) if row else None


#: Defined in `hedger` -- see `hedger.CARRIED_IN_SQL` for what it is and
#: why it reads the FIRST stage rather than the ledger. Aliased here
#: because three queries in this module need it and `hedger.effectiveness`
#: needs the same one; two copies of this particular definition is exactly
#: how the bug it fixes would come back.
_CARRIED_IN_SQL = hedger.CARRIED_IN_SQL


def _lineage_net(conn: sqlite3.Connection, account_id: int) -> float:
    """Fee out, payouts in, hedge P&L less what the hedging cost. ~0 on a blow-up.

    `exec_cost` is subtracted because `realised_pnl` is the broker's position
    profit, which excludes commission and swap -- and because the model's own
    statement of the invariant is `gross - friction == sunk`
    (`checks/factorycheck.py`, "FAIL returns sunk NET of friction"). The whole
    purpose of the cost-aware K denominator is to gross K up so that identity
    holds, so a net that ignored friction would be measuring a different claim
    from the one the sizing makes.

    `carried` is the rest of the stake for a lineage that did not start at
    Phase 1 -- see `_CARRIED_IN_SQL`. Zero for every lineage bought fresh,
    which is why this read correctly for twenty-one attempts and then did not.
    """
    row = conn.execute("""
        SELECT (SELECT COALESCE(SUM(ABS(amount)),0) FROM cash_flow
                 WHERE account_id=? AND kind='eval_fee') AS fee,
               (SELECT COALESCE(SUM(amount),0) FROM cash_flow
                 WHERE account_id=? AND kind='payout') AS payout,
               (SELECT COALESCE(SUM(realised_pnl),0) FROM hedge_position
                 WHERE account_id=?) AS hedge,
               (SELECT COALESCE(SUM(exec_cost),0) FROM hedge_position
                 WHERE account_id=?) AS cost,
               """ + _CARRIED_IN_SQL.format(acct="?") + """ AS carried
    """, (account_id,) * 5).fetchone()
    return (float(row["hedge"]) - float(row["cost"])
            + float(row["payout"]) - float(row["fee"])
            - float(row["carried"]))
