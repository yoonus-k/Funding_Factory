"""Every fleet operation, once, as functions that return data.

**This file exists so the control centre and the CLI cannot drift.** Before it,
`fleetctl.py` held the only implementation of "add an account", "record a
promotion", "receive a payout" -- SQL interleaved with `print()`. Putting a
button on those meant either calling a function that writes to stdout and
returns an exit code, or writing the INSERT a second time in a request handler.
The second option is how this repository got a CLI with its own copy of the
model, and that copy drifted and manufactured the diversification the simulator
exists to measure. So: the operation lives here and returns a dict; `fleetctl`
formats that dict for a terminal; `api` returns it as JSON.

Three rules the functions here follow:

- **They take an open connection and do not commit.** The caller owns the
  transaction, so an API handler can do two things atomically -- `promote` is a
  stand-down, a seating and a `phase_transition` row, and a half-applied
  promotion leaves an account with no seat.
- **They return what happened, never what to say about it.** No `print`, no
  `sys.exit`, no argparse objects. A refusal is a `{"ok": False, "error": ...}`,
  not an exit code, because HTTP needs a status and a terminal needs a message
  and neither is the other.
- **They take an `actor`.** Every write is attributable -- `fleetctl` passes the
  shell user, `api` passes the API key's node id. `audit_log` is worth nothing
  if half its rows say "operator".

What is NOT here: reconciliation, routing verdicts, alert raising, seat
arithmetic. Those already had a home in `safety.py` and `router.py` before this
file existed, and moving them would be the same mistake in the other direction.
This is the operator's surface, not the machine's.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from tradesync.live.copier import fleet, router
from tradesync.live.guards import news, notify, safety
from tradesync.live import schema
from tradesync.live.db import now, read_risk, set_halt

# The live-only firm rules, and the type each is coerced to on the way in. A
# form posts strings; argparse gives typed values; the database wants one shape.
FIRM_SETTABLE: dict[str, type] = {
    "daily_loss_pct": float, "drawdown_is_trailing": int, "min_trading_days": int,
    # The hour the firm's trading day starts, UTC. `fleet.trading_day` reads it;
    # 0 is midnight UTC and is what every row had while nothing read the column.
    "daily_reset_hour_utc": int,
    "consistency_max_day_pct": float, "news_blackout_minutes": int,
    "weekend_holding_allowed": int, "payout_cycle_days": int,
    "eval_fee_refundable": int, "copy_trading_allowed": int,
    "max_funded_accounts": int, "max_funded_capital": float,
    "terms_url": str, "terms_reviewed_at": str,
    "notes": str, "label": str,
    # The shared ones too, so a box with no YAML on it is not stuck.
    "eval_fee": float, "eval_start_balance": float, "eval_p1_target_pct": float,
    "eval_p2_target_pct": float, "eval_fail_pct": float,
    # Phase 2's own fail line. Optional: NULL means "the same as phase 1",
    # which is what the two shared when there was one column.
    "eval2_fail_pct": float,
    "funded_start_balance": float, "funded_lock_pct": float,
    "funded_fail_pct": float, "funded_profit_split_pct": float,
    # v54. HOW each phase's fail line moves: static / eod / close / intraday.
    # The hedge re-strikes K when a trailing line moves (contract 4.2), so the
    # kind decides the arithmetic, not just the label.
    "eval1_dd_kind": str, "eval2_dd_kind": str, "funded_dd_kind": str,
    "dd_stops_at_start": int,
    # v55. The rules that fail accounts, per phase, and the payout terms.
    "eval_consistency_pct": float, "funded_consistency_pct": float,
    "consistency_basis": str, "funded_min_trading_days": int,
    "eval_max_days": int, "eval_max_risk_pct": float,
    "funded_max_risk_pct": float, "day_cap_pct": float,
    "payout_lag_days": int, "min_payout_pct": float, "max_payout_pct": float,
    "payout_keep_pct": float, "activation_fee": float,
}

#: The line types `hedger.dd_kind` understands.
DD_KINDS = ("static", "eod", "close", "intraday")

# NOT NULL in the schema, and rightly: these are the lines an evaluation lives
# between. A default here would be a fail line guessed on your behalf, and an
# account reads perfectly healthy right up until the firm closes it.
#: **`eval_p2_target_pct` IS NOT HERE, AND ITS ABSENCE IS THE FIRM'S
#: SHAPE.** A one-step firm has no second evaluation, so there is no
#: second target to type -- and requiring one made a 1-step firm
#: unaddable. The form refused to submit and the message was "Please
#: fill in this field", which tells you nothing about why.
#:
#: Empty means ONE STEP: `eval1` passes straight to `funded`. See
#: `firm_phase_next`, which is the one place that decides, and
#: `docs/plans/multi-hedge/phase_count_audit.md` for why faking it with
#: a zero target is worse than supporting it properly -- a zero target
#: passes instantly, and `start_stage` re-strikes K at every boundary,
#: so a phantom stage re-strikes it twice on a sunk cost that includes
#: a stage that never traded.
REQUIRED_FIRM_FIELDS = (
    "eval_fee", "eval_start_balance", "eval_p1_target_pct",
    "eval_fail_pct", "funded_start_balance", "funded_lock_pct", "funded_fail_pct",
)

# The columns that come from the SIMULATOR's `defaults.yaml`. `policy_import`
# requires every one of them, because a policy half-read from a file is worse
# than one that refused to load.
POLICY_COLUMNS = [
    "eval1_seats", "eval1_stagger_trades", "eval1_rotation_on_trades",
    "eval1_rotation_off_trades", "eval2_seats", "eval2_stagger_trades",
    "eval2_rotation_on_trades", "eval2_rotation_off_trades", "funded_seats",
    "funded_stagger_trades", "funded_rotation_on_trades", "funded_rotation_off_trades",
    "eval_p1_risk_pct", "eval_p2_risk_pct", "funded_risk_pct",
    "loss_risk_multiplier", "max_risk_pct",
]

# The columns the LIVE system owns, with the value to use when there is no
# policy to inherit from. They are deliberately NOT in `defaults.yaml`: the
# simulator has no terminals to go stale, no signal to expire and no take
# profit to trim, and a config field the engine never reads is the
# inert-parameter debt this repo has already paid off once.
#
# **They are carried forward on every supersede, and were not.** Both writers
# listed only `POLICY_COLUMNS` on the INSERT, so the new row took the schema
# DEFAULT for each of these -- changing a seat count from the browser silently
# reset the signal TTL, the fleet risk cap and the reconciliation tolerances,
# and nothing said so. `target_buffer_pct` would have been the eighth.
LIVE_POLICY_COLUMNS: dict[str, float] = {
    "fail_proximity_pct": 20.0,
    "daily_proximity_pct": 20.0,
    "signal_ttl_seconds": 120,
    "node_stale_seconds": 30,
    "max_fleet_risk_pct": 100.0,
    "recon_tolerance_abs": 5.0,
    "recon_tolerance_pct": 0.5,
    # How far past the profit target to aim an evaluation's trimmed take
    # profit, as a percent of its starting balance. 0.2 is $200 on a $100k
    # account. 0 sends the master's own TP to everyone.
    "target_buffer_pct": 0.2,
    # How much MORE than one full loss must be left in the day's allowance
    # before a trade is routed, as a percent of the account base. Same unit and
    # same reason as the one above: commission, swap and slippage make a "1R"
    # loss cost slightly more than 1R. `router.daily_floor` takes the stricter
    # of this and `daily_proximity_pct`.
    "daily_buffer_pct": 0.2,
    # The cushion on the FAIL line, in the same unit. The other two lines are
    # guarded by a refusal; this one CAPS -- the trade is sized so its stop
    # lands here, short of the max-loss line. 0 aims at the line itself, which
    # is the exact hedge: the account dies at the same price the mirror takes
    # profit. Anything above 0 trades a little of that exactness for the
    # certainty that the stop fills before the firm's line is crossed.
    "fail_buffer_pct": 0.2,
    # The news guard. `tradesync/live/news.py` owns what they mean and holds the same
    # eight defaults, because a policy row written before v18 has to answer for
    # them there too -- this dict is the way IN, that one is the way out.
    **news.DEFAULTS,
    # The channel, on the same terms and for the same reason: the simulator has
    # no Telegram, no clock and no group to post to. `tradesync/live/notify.py` owns
    # what they mean. Being here is what makes them survive a policy supersede,
    # which is the bug `LIVE_POLICY_COLUMNS` was created for.
    **notify.DEFAULTS,
}

# **The default's TYPE is the column's type.** These were cast by a suffix
# heuristic -- `int` for anything ending `_seconds`, `float` otherwise -- which
# was fine while every live column was a number and wrong the moment
# `news_instruments` arrived carrying a JSON array. Reading the type off the
# documented default cannot fall out of step with the documented default.
def _cast_live(raw, fallback):
    if isinstance(fallback, str):
        # The instrument filter arrives from the browser as a real list and
        # from the database as the JSON text of one. `str()` on a Python list
        # produces single quotes, which is not JSON and which `news.settings`
        # would then fall back out of -- silently restoring the shipped filter
        # over the one just chosen.
        if isinstance(raw, (list, tuple, dict)):
            return json.dumps(list(raw) if isinstance(raw, tuple) else raw)
        return str(raw)
    if isinstance(fallback, bool):
        return 1 if raw in (True, 1, "1", "true", "on", "yes") else 0
    if isinstance(fallback, int):
        return int(float(raw))
    return float(raw)

# These MUST match the CHECK constraint on `cash_flow.kind` -- and for one word
# they did not: this tuple said `refund` while the schema said `fee_refund`, so
# booking one passed every validation here and died on the INSERT. Schema v12
# added `deposit`/`withdrawal` and retired the phantom.
CASH_KINDS = ("deposit", "withdrawal", "eval_fee", "fee_refund", "payout",
              "chargeback", "adjustment", "hedge_funding", "hedge_withdrawal")
# Money the operator puts in and takes back out -- their own capital, not the
# strategy's result. `fleet.bankroll` keeps the two apart.
CAPITAL_KINDS = ("deposit", "withdrawal")
# Capital moving BETWEEN the bankroll and a broker account the hedges are placed
# on. Not income and not expenditure: the same money, somewhere else. Funding
# leaves the bankroll and becomes float; a withdrawal is that float coming back,
# which is how taking the profit off a hedge account is recorded.
HEDGE_TRANSFER_KINDS = ("hedge_funding", "hedge_withdrawal")
CLOSE_REASONS = ("blown", "passed", "paid_out", "retired")

# What one trade on an account may lose, in percent of its balance. 1% is the
# default a new account is created with and the value every account carried
# through the migration that added the column.
DEFAULT_RISK_PCT = 1.0
# Not a rule, a typo guard: this is the number that sizes real orders, and the
# difference between 2 and 20 is one keystroke. `fleet_policy.max_risk_pct` is
# the operator's actual ceiling and is applied at routing time.
MAX_SANE_RISK_PCT = 20.0


def _valid_risk(risk_pct) -> tuple[bool, str]:
    try:
        value = float(risk_pct)
    except (TypeError, ValueError):
        return False, f"risk must be a number, not {risk_pct!r}"
    if value <= 0:
        return False, "risk must be above 0 -- an account that risks nothing trades nothing"
    if value > MAX_SANE_RISK_PCT:
        return False, (f"{value}% per trade is past the {MAX_SANE_RISK_PCT}% guard. "
                       "If that is genuinely what you want, set it in the database.")
    return True, ""


def _fail(message: str, **extra) -> dict:
    return {"ok": False, "error": message, **extra}


def _ok(**fields) -> dict:
    return {"ok": True, **fields}


# ---------------------------------------------------------------------------
# firms
# ---------------------------------------------------------------------------

def firm_import(conn: sqlite3.Connection, directory: str | Path, *,
                only_missing: bool = False) -> dict:
    """Import the simulator's own firm YAML, so live rules and modelled rules
    cannot disagree about the numbers they share.

    A re-import deliberately leaves the live-only columns alone: `daily_loss_pct`
    and friends are not in the YAML (`presets._build` raises on a key
    `FirmRules` has no field for), so overwriting them with NULL on every import
    would silently disarm the rules that actually fail evaluations.
    """
    try:
        import yaml
    except ImportError:
        return _fail("pyyaml is not installed here -- use firm_set to enter the "
                     "numbers by hand")

    path = Path(directory)
    if not path.exists():
        return _fail(f"no such directory: {path}")
    files = sorted(path.glob("*.yaml"))
    if not files:
        return _fail(f"no *.yaml in {path}")

    imported, skipped = [], []
    for file in files:
        data = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
        missing = [f for f in fleet.YAML_FIRM_FIELDS
                   if f not in data and f != "funded_profit_split_pct"]
        if missing:
            skipped.append({"file": file.name, "missing": missing})
            continue
        values = {f: data.get(f, 100.0 if f == "funded_profit_split_pct" else None)
                  for f in fleet.YAML_FIRM_FIELDS}
        firm_id = data.get("name") or file.stem
        # The dashboard button promises existing firms do not move.
        if only_missing and conn.execute(
                "SELECT 1 FROM firm WHERE firm_id=?", (firm_id,)).fetchone():
            continue
        columns = ", ".join(fleet.YAML_FIRM_FIELDS)
        updates = ", ".join(f"{f}=excluded.{f}" for f in fleet.YAML_FIRM_FIELDS)
        conn.execute(f"""
            INSERT INTO firm (firm_id, label, {columns}, imported_from, updated_at)
            VALUES (?,?,{','.join('?' * len(fleet.YAML_FIRM_FIELDS))},?,?)
            ON CONFLICT(firm_id) DO UPDATE SET
                label=excluded.label, {updates},
                imported_from=excluded.imported_from, updated_at=excluded.updated_at
        """, [firm_id, data.get("label") or firm_id,
              *[values[f] for f in fleet.YAML_FIRM_FIELDS], str(file), now()])
        imported.append({"firm_id": firm_id, "file": file.name})
    return _ok(imported=imported, skipped=skipped)


def firm_set(conn: sqlite3.Connection, firm_id: str, changes: dict) -> dict:
    """Set the rules that are not in any YAML because the engine cannot read them."""
    clean = {}
    for key, value in changes.items():
        if key not in FIRM_SETTABLE or value is None or value == "":
            continue
        try:
            clean[key] = FIRM_SETTABLE[key](value)
        except (TypeError, ValueError):
            return _fail(f"{key}: {value!r} is not a {FIRM_SETTABLE[key].__name__}")
    if not clean:
        return _fail("nothing to set")
    if conn.execute("SELECT 1 FROM firm WHERE firm_id=?", (firm_id,)).fetchone() is None:
        return _fail(f"no firm {firm_id!r}")
    # **ONE HOME PER RULE.** Two older single-value columns are kept only so
    # old rows and old commands still read; they are written through to the
    # per-stage rules that everything reads, never stored as a second copy.
    if "consistency_max_day_pct" in clean:
        v = clean.pop("consistency_max_day_pct")
        clean.setdefault("eval_consistency_pct", v)
        clean.setdefault("funded_consistency_pct", v)
    if "drawdown_is_trailing" in clean and not any(
            k in clean for k in ("eval1_dd_kind", "eval2_dd_kind", "funded_dd_kind")):
        kind = "intraday" if clean["drawdown_is_trailing"] else "static"
        for k in ("eval1_dd_kind", "eval2_dd_kind", "funded_dd_kind"):
            clean[k] = kind
        clean.pop("drawdown_is_trailing")
    if "consistency_basis" in clean:
        clean["consistency_basis"] = str(clean["consistency_basis"]).strip().lower()
        if clean["consistency_basis"] not in ("day", "trade"):
            return _fail("consistency_basis: 'day' or 'trade'")
    kinds = [k for k in ("eval1_dd_kind", "eval2_dd_kind", "funded_dd_kind")
             if k in clean]
    for k in kinds:
        clean[k] = str(clean[k]).strip().lower()
        if clean[k] not in DD_KINDS:
            return _fail(f"{k}: {clean[k]!r} is not one of {', '.join(DD_KINDS)}")
    if kinds and "drawdown_is_trailing" not in clean:
        # ONE ANSWER TO "DOES IT TRAIL". `fleet.headroom` measures the fail
        # line from the peak when this flag is set, so a kind saying "eod"
        # beside a flag saying "static" would put the account's line in two
        # places. Any trailing phase sets it.
        merged = dict(conn.execute(
            "SELECT eval1_dd_kind, eval2_dd_kind, funded_dd_kind FROM firm "
            " WHERE firm_id=?", (firm_id,)).fetchone())
        merged.update({k: clean[k] for k in kinds})
        clean["drawdown_is_trailing"] = int(any(
            (v or "static") != "static" for v in merged.values()))
    before = conn.execute("SELECT daily_reset_hour_utc FROM firm WHERE firm_id=?",
                          (firm_id,)).fetchone()
    assignments = ", ".join(f"{k}=?" for k in clean)
    conn.execute(f"UPDATE firm SET {assignments}, updated_at=? WHERE firm_id=?",
                 [*clean.values(), now(), firm_id])

    # **MOVING THE ROLLOVER HOUR RE-KEYS THE DAY, so the day has to be opened
    # again in the same breath.** `prop_account.day_rollover_date` is the key
    # `fleet.trading_day` computes from this hour; change the hour and every
    # live account is suddenly carrying yesterday's key. The next snapshot
    # sees a rolled day and re-anchors `daily_start_balance` to whatever the
    # balance is at that instant -- which forgives every loss already taken
    # today, on the one line that fails an account in a single session.
    #
    # `fleet.open_a_fresh_day` is the one path that sets the anchor, the key,
    # the day's lows and the books stamp together, and it is called here with
    # the account's OWN balance rather than left to the next tick: the tick
    # after a books change may still be the previous account's.
    #
    # `fleet.rekey_the_day` does it without forgiving anything: an account
    # whose whole day is already inside the new window keeps its anchor and
    # its lows and only has the LABEL corrected, and one that has lost ground
    # from before the new window is left alone and named here rather than
    # quietly re-anchored.
    day = {}
    if ("daily_reset_hour_utc" in clean and before is not None
            and int(before["daily_reset_hour_utc"] or 0)
            != int(clean["daily_reset_hour_utc"])):
        for row in conn.execute(
                "SELECT account_id FROM prop_account "
                " WHERE firm_id=? AND closed_at IS NULL", (firm_id,)):
            account_id = int(row["account_id"])
            day[account_id] = fleet.rekey_the_day(conn, account_id)
    return _ok(firm_id=firm_id, changed=clean, day=day,
               left_alone=[a for a, outcome in day.items() if outcome == "left"])


def firm_list(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM firm ORDER BY firm_id").fetchall()
    out = []
    for row in rows:
        record = dict(row)
        record["unset"] = [f for f in fleet.LIVE_ONLY_FIRM_FIELDS if record.get(f) is None]
        record["accounts"] = conn.execute(
            "SELECT COUNT(*) FROM prop_account WHERE firm_id=?",
            (record["firm_id"],)).fetchone()[0]
        out.append(record)
    return out


def firm_add(conn: sqlite3.Connection, *, firm_id: str, label: str | None = None,
             actor: str = "operator", **rules) -> dict:
    """Add a firm — a rule set, which is what an evaluation is bought against.

    **A CHALLENGE WITH DIFFERENT NUMBERS IS A DIFFERENT FIRM ROW.** FTMO's 10%
    first stage and an 8% one are two rows here, not one row with a per-account
    override, because `fleet.headroom` computes every `to target` and `to fail`
    on the fleet table from this record. A target typed onto the account would be
    a second copy of a rule, free to disagree with the one the numbers come from.
    That is also why a firm cannot be renamed in place: `firm_id` is what every
    account points at.

    The nine numbers below have no defaults worth guessing -- a fail line assumed
    wrong is an account that reads healthy right up until the firm closes it --
    so they are required, and `firm_import` remains the way to seed them from
    `tradesync/config/firms/*.yaml` when the YAML is the source of truth.
    """
    firm_id = str(firm_id or "").strip()
    if not firm_id:
        return _fail("a firm needs an id")
    if conn.execute("SELECT 1 FROM firm WHERE firm_id=?", (firm_id,)).fetchone():
        return _fail(f"firm {firm_id!r} already exists -- edit it instead")

    values: dict = {}
    for field in REQUIRED_FIRM_FIELDS:
        raw = rules.get(field)
        if raw is None or raw == "":
            return _fail(f"{field} is required -- it is what an account is measured against")
        try:
            values[field] = float(raw)
        except (TypeError, ValueError):
            return _fail(f"{field}: {raw!r} is not a number")

    # **A ONE-STEP FIRM SAYS SO BY LEAVING PHASE 2 EMPTY**, and 0 is how
    # that absence is stored: the column is NOT NULL on every database
    # written before this, so OMITTING it is not an option -- it has to
    # be written, and written as the value the one reader understands.
    # `hedger.firm_phase_next` treats 0 and NULL alike: an evaluation you
    # can clear without making a dollar is not an evaluation.
    #
    # It sits here rather than in `REQUIRED_FIRM_FIELDS` because that
    # tuple is what the validation loop above REFUSES on, and this field
    # is optional. Taking it out of the tuple alone was the first fix and
    # it was wrong: `values` is built FROM that tuple, so the column
    # stopped reaching the INSERT at all and the live table rejected the
    # row for the NOT NULL it still carries.
    values["eval_p2_target_pct"] = float(
        rules.get("eval_p2_target_pct") or 0.0)

    stamp = now()
    columns = ["firm_id", "label", *values, "updated_at"]
    conn.execute(
        f"INSERT INTO firm ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        [firm_id, label or firm_id, *values.values(), stamp])

    # Anything else the form sent -- the live-only terms -- goes through the
    # same coercion the editor uses, so there is one place that knows the type
    # of each column.
    extra = {k: v for k, v in rules.items()
             if k in FIRM_SETTABLE and k not in values and v not in (None, "")}
    if extra:
        firm_set(conn, firm_id, extra)
    safety.audit(conn, actor, "firm_add", "firm", firm_id,
                 after={"label": label, **values, **extra})
    return _ok(firm_id=firm_id, label=label or firm_id)


def firm_delete(conn: sqlite3.Connection, firm_id: str,
                actor: str = "operator") -> dict:
    """Remove a firm nothing has been bought from.

    **Refused while any account still points at it, closed ones included.** A
    blown evaluation is evidence -- its fee is in the ROI denominator and its
    trades are in the calendar -- and its headroom, its target and its fail line
    are all read from this row. Deleting it would leave those accounts computing
    against nothing, which is worse than a firm you no longer use sitting in a
    list. Delete the accounts first if they genuinely never belonged here.
    """
    row = conn.execute("SELECT label FROM firm WHERE firm_id=?", (firm_id,)).fetchone()
    if row is None:
        return _fail(f"no firm {firm_id!r}")
    accounts = conn.execute("SELECT COUNT(*) FROM prop_account WHERE firm_id=?",
                            (firm_id,)).fetchone()[0]
    if accounts:
        return _fail(f"{accounts} account(s) are still held to {firm_id!r}'s rules. "
                     f"Their target, fail line and fee all read off this row -- "
                     f"close or delete them first.", accounts=accounts)
    flows = conn.execute("SELECT COUNT(*) FROM cash_flow WHERE firm_id=?",
                         (firm_id,)).fetchone()[0]
    if flows:
        return _fail(f"{flows} cash movement(s) are booked against {firm_id!r}. "
                     f"Money that moved is a fact -- it is not deleted to tidy a list.",
                     flows=flows)
    conn.execute("DELETE FROM firm WHERE firm_id=?", (firm_id,))
    safety.audit(conn, actor, "firm_delete", "firm", firm_id,
                 before={"label": row["label"]})
    return _ok(firm_id=firm_id, label=row["label"])


# ---------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------

def account_add(conn: sqlite3.Connection, *, firm_id: str, login: str, server: str,
                label: str | None = None, phase: str = "eval1",
                starting_balance: float | None = None, currency: str = "USD",
                external_ref: str | None = None, purchased_at: str | None = None,
                note: str | None = None, reference: str | None = None,
                charge_fee: bool = False, fee: float | None = None,
                risk_pct: float = DEFAULT_RISK_PCT,
                actor: str = "operator") -> dict:
    """Record an evaluation you have bought.

    **`fee` is what you actually paid, and it is asked for rather than looked
    up.** It books at PURCHASE, because that is when the money left -- a fee
    entered a week later is a bankroll that was wrong for a week, and the
    bankroll is what every ROI figure here is measured against. The firm's
    `eval_fee` is a list price: it does not know about the discount code, the
    reset you bought, or the account you got in a promotion, and charging the
    list price silently is how a budget drifts from the card statement.

    `charge_fee` is the older spelling and means "use the firm's list price". It
    survives for `fleetctl`, and an explicit `fee` beats it. A fee of 0 books
    nothing, which is the honest record of an account that cost nothing.

    `risk_pct` is what one trade on it may lose. It defaults to 1% rather than
    to anything derived, because the number that sizes real orders should be one
    you chose and can read back, not one that fell out of a policy import.
    """
    firm = conn.execute("SELECT * FROM firm WHERE firm_id=?", (firm_id,)).fetchone()
    if firm is None:
        return _fail(f"no firm {firm_id!r}")
    if phase not in schema.PHASES:
        return _fail(f"phase must be one of {', '.join(schema.PHASES)}, "
                     f"not {phase!r}")
    valid, error = _valid_risk(risk_pct)
    if not valid:
        return _fail(error)
    if fee is None and charge_fee:
        fee = firm["eval_fee"]
    if fee is not None:
        try:
            fee = abs(float(fee))
        except (TypeError, ValueError):
            return _fail(f"fee {fee!r} is not a number")

    start = starting_balance
    if start is None:
        start = (firm["funded_start_balance"] if phase == "funded"
                 else firm["eval_start_balance"])
    stamp = now()
    try:
        conn.execute("""
            INSERT INTO prop_account
                (firm_id, label, external_ref, broker_login, broker_server, currency,
                 phase, status, starting_balance, balance, peak_balance, trough_balance,
                 risk_pct, purchased_at, note, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (firm_id, label, external_ref, login, server, currency, phase, phase,
              start, start, start, start, float(risk_pct),
              purchased_at or stamp, note, stamp, stamp))
    except sqlite3.Error as error:
        return _fail(f"could not add: {error}")
    account_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    # THE DAY OPENS WHERE THE ACCOUNT DOES. Leaving `daily_start_balance` null
    # for `fleet.touch_account` to fill meant the day was anchored by the first
    # snapshot to arrive -- and for a factory lineage that snapshot is the
    # PREVIOUS account's, because the terminal has not been switched over yet.
    # It is the same mistake `factory.advance` made with a null rollover date,
    # and it is the same cure.
    fleet.open_a_fresh_day(conn, int(account_id), float(start), stamp=stamp)

    booked = None
    if fee:
        booked = -fee
        # **A FEE IS ALWAYS A BANKROLL EXPENSE**, so `hedge_account_id` is
        # NULL here and this function no longer takes an argument that could
        # make it anything else.
        #
        # It used to: `fee_from_hedge_account_id` wrote the fee against a hedge
        # account, and `fleet.bankroll` then counted it out of the float and
        # never out of the bankroll. The trouble is that nothing moved at the
        # broker. Measured on 16 Oct 2026: attempt 16 was bought that way, the
        # books said the float held 2,400.00, the broker held 3,000.00, and the
        # reconciliation reported a 600 drift it could not explain -- while the
        # operator had already withdrawn the money to the bankroll by hand
        # sixteen minutes earlier, which is the honest version of the same
        # intent.
        #
        # Money coming out of the float to buy a challenge is a WITHDRAWAL,
        # recorded as its own movement, and then this. Two rows, each true on
        # its own, and the broker's balance agrees with both.
        # `factory.open_lineage` does it in that order.
        conn.execute("""
            INSERT INTO cash_flow (account_id, hedge_account_id, firm_id, kind,
                                   amount, currency, at_ts, reference,
                                   entered_by)
            VALUES (?,NULL,?,'eval_fee',?,?,?,?,?)
        """, (account_id, firm_id, booked, currency,
              purchased_at or stamp, reference, actor))
    safety.audit(conn, actor, "account_add", "account", str(account_id),
                 after={"firm": firm_id, "login": login, "phase": phase,
                        "risk_pct": float(risk_pct), "fee": fee})
    # **THE FIRM'S CAPITAL CEILING, AS A WARNING ON THE WAY OUT.** It rides on
    # the success rather than gating it: the firm's own allocation page is the
    # authority and `max_funded_capital` is a copy typed by hand, so a copy
    # must not be able to refuse a purchase the firm has already approved.
    # None when the firm has no ceiling recorded, which is the shipped state.
    #
    # **`adding=0` BECAUSE THE ROW IS ALREADY IN.** The INSERT is above, so
    # `allocation` counts this account itself; passing `start` as well made the
    # fourth $100k account on a $400k ceiling warn about $500,000 -- it counted
    # the new one twice and fired one account early. The parameter is for a
    # caller asking BEFORE it inserts.
    warning = fleet.allocation_warning(conn, firm_id)
    return _ok(account_id=account_id, starting_balance=start, fee_booked=booked,
               risk_pct=float(risk_pct), warning=warning)


def account_list(conn: sqlite3.Connection, include_closed: bool = False) -> dict:
    return fleet.fleet_view(conn, include_closed=include_closed)


# THE LADDER'S CONTROLS DO NOT OPERATE THE FACTORY'S ACCOUNTS.
#
# `prop_account` is shared (see `fleet.FACTORY_OWNED_IDS`), so every function on
# this surface was reachable on a hedged lineage: the Fleet table offered one
# the same `...` menu as any other row. Seating it and binding a slave terminal
# -- two clicks, both offered, no warning -- would have put the copier on the
# account the hedge is sized against.
#
# Each refusal names the door that IS correct, because "no" without "go there
# instead" is how an operator ends up editing the database by hand.
def _not_the_factorys(conn: sqlite3.Connection, account_id: int,
                      instead: str) -> dict | None:
    """`_fail(...)` if this account belongs to the factory, else None."""
    if not fleet.is_factory_account(conn, account_id):
        return None
    return _fail(f"account {account_id} belongs to the Funding Factory. {instead}")


def account_credentials(conn: sqlite3.Connection, account_id: int,
                        login: str | None = None, server: str | None = None,
                        actor: str = "operator") -> dict:
    """Point an account at a different set of broker books.

    **A pass does not give you the same account at a higher level -- the firm
    issues a NEW one, with a new login.** The `account_id` is ours and never
    changes, which is the whole reason it exists: it is what carries a seat, a
    tenancy history and a balance curve across three sets of broker books. Only
    the login moves, and it has to be recorded or the terminal on that seat is
    reporting an account we are no longer trading.

    Also the repair path for a login typed wrong at purchase. The old value goes
    into the audit log, so "which account was that really?" stays answerable.
    """
    row = conn.execute("SELECT broker_login, broker_server FROM prop_account "
                       "WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")
    if not login and not server:
        return _fail("give a login, a server, or both")

    before = {"login": row["broker_login"], "server": row["broker_server"]}
    after = {"login": login or row["broker_login"],
             "server": server or row["broker_server"]}
    conn.execute("UPDATE prop_account SET broker_login=?, broker_server=?, updated_at=? "
                 "WHERE account_id=?",
                 (after["login"], after["server"], now(), account_id))
    safety.audit(conn, actor, "account_credentials", "account", str(account_id),
                 before=before, after=after)
    return _ok(account_id=account_id, **after)


# What `account_set` will change, and how to read each one on the way in. Named
# explicitly rather than "every column of prop_account": `balance`, `peak_balance`
# and the reconciliation baseline are things the fleet MEASURES, and a form that
# can type over a measurement is a form that can make the page agree with itself
# and disagree with the broker.
EDITABLE_ACCOUNT_FIELDS: dict[str, type] = {
    "firm_id": str, "label": str, "broker_login": str, "broker_server": str,
    "currency": str, "external_ref": str, "note": str,
    "phase": str, "starting_balance": float,
}


def account_set(conn: sqlite3.Connection, account_id: int, changes: dict,
                actor: str = "operator") -> dict:
    """Correct an account's details -- the edit that was missing.

    Everything typed at purchase can be typed wrong at purchase, and until this
    existed the only remedy for the wrong firm was to delete the account and add
    it again, which throws away its seat, its fee and its history to fix a
    spelling. The `account_id` never changes: it is what carries all of that.

    Two of these fields are not cosmetic and the caller should know it:

    - **`firm_id` moves the lines the account is judged on.** Target, fail,
      daily limit and list fee all come from the firm, so `to target` and
      `to fail` in the fleet table are recomputed the moment this changes. That
      is the point -- an account filed under the wrong firm is being measured
      against rules it is not held to -- but it is not a label edit.
    - **`phase` is a correction, not a promotion.** It moves the account without
      writing a `phase_transition`, so nothing appears on the calendar and no
      seat changes hands. Use `promote` for a pass the firm actually granted;
      use this for the level typed wrong on the way in.

    `risk_pct` and the broker credentials are deliberately NOT here. They have
    their own operations -- `account_risk` clips against the policy ceiling,
    `account_credentials` records the old login -- and a second path that skipped
    either would be the one people used.
    """
    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")

    updates: dict = {}
    for name, cast in EDITABLE_ACCOUNT_FIELDS.items():
        if name not in changes or changes[name] is None:
            continue
        value = changes[name]
        if cast is str:
            value = str(value).strip()
            # An empty string clears the optional fields and is refused on the
            # ones an account cannot be without.
            if not value:
                if name in ("firm_id", "broker_login", "broker_server", "phase"):
                    return _fail(f"{name} cannot be blank")
                value = None
        else:
            try:
                value = cast(value)
            except (TypeError, ValueError):
                return _fail(f"{name} must be a number")
        if value != row[name]:
            updates[name] = value

    if not updates:
        return _ok(account_id=account_id, changed={}, unchanged=True)

    # **A FACTORY ACCOUNT'S STAGE, BASE AND FIRM HAVE ONE HOME: THE FACTORY.**
    # Its hedge ledger -- the stage, K, the mandate the agent sizes from -- is
    # struck from exactly these three. Changing them here moved the account
    # and left the hedge on the old numbers, two records that disagree with
    # nothing to say so. They move with the Factory's own actions instead.
    tied = [n for n in ("phase", "starting_balance", "firm_id") if n in updates]
    if tied and conn.execute(
            "SELECT 1 FROM hedge_ledger WHERE account_id=?",
            (account_id,)).fetchone() is not None:
        return _fail(
            f"account {account_id} is run by the factory, so its "
            f"{', '.join(n.replace('_', ' ') for n in tied)} change"
            f"{'s' if len(tied) == 1 else ''} there: Factory → Now → ▲ passed "
            f"/ ▼ blown for the stage, ✎ for the fee. Its hedge is sized from "
            f"these, and changing them here would leave the hedge on the old ones.")

    if "firm_id" in updates:
        if conn.execute("SELECT 1 FROM firm WHERE firm_id=?",
                        (updates["firm_id"],)).fetchone() is None:
            return _fail(f"no firm '{updates['firm_id']}' — add it first")
    if "phase" in updates and updates["phase"] not in schema.PHASES:
        return _fail(f"phase must be one of {', '.join(schema.PHASES)}")
    if "starting_balance" in updates and updates["starting_balance"] <= 0:
        return _fail("starting balance must be above zero")

    sets = ", ".join(f"{name}=?" for name in updates)
    conn.execute(f"UPDATE prop_account SET {sets}, updated_at=? WHERE account_id=?",
                 (*updates.values(), now(), account_id))
    before = {name: row[name] for name in updates}
    safety.audit(conn, actor, "account_set", "account", str(account_id),
                 before=before, after=updates)
    return _ok(account_id=account_id, changed=updates, previous=before)


def account_payout_target(conn: sqlite3.Connection, account_id: int,
                          target_pct: float | None,
                          actor: str = "operator") -> dict:
    """Set, or clear, the profit this account accumulates before a payout.

    **FUNDED ONLY, and the refusal is the point.** An evaluation's target is
    the firm's rule: you do not get to decide when you pass, so a number here
    would have no authority behind it and would quietly disagree with the one
    the firm is actually holding the account to.

    `None` clears it and the firm's `funded_lock_pct` applies again. The
    suggestion it is usually set from is `hedger.payout_plan`, which is
    derived live and never stored -- one target, one place.
    """
    row = conn.execute("SELECT phase, firm_id FROM prop_account "
                       " WHERE account_id=? AND closed_at IS NULL",
                       (account_id,)).fetchone()
    if row is None:
        return _fail(f"no open account {account_id}")
    if str(row["phase"]) != "funded":
        return _fail(
            f"account {account_id} is at {row['phase']}, where the target is "
            f"the firm's rule rather than a choice -- you do not decide when "
            f"an evaluation passes. A payout target applies once it is funded.")
    if target_pct is not None:
        try:
            target_pct = float(target_pct)
        except (TypeError, ValueError):
            return _fail(f"{target_pct!r} is not a number")
        if target_pct <= 0:
            return _fail("a payout target must be above 0")
        if target_pct > 100:
            return _fail(f"{target_pct}% of the starting balance is not a "
                         f"payout target anybody is waiting for")
    before = conn.execute("SELECT payout_target_pct FROM prop_account "
                          " WHERE account_id=?", (account_id,)).fetchone()
    # **TYPING A NUMBER MEANS IT STOPS TRACKING.** The target follows the
    # suggestion by itself -- see `factory.refresh_payout_target` -- and an
    # operator who set one by hand did not mean "until something settles".
    # Clearing it hands the lineage back to the tracker.
    conn.execute("UPDATE prop_account SET payout_target_pct=?, "
                 "       payout_target_auto=?, updated_at=? "
                 " WHERE account_id=?",
                 (target_pct, 0 if target_pct is not None else 1,
                  now(), account_id))
    safety.audit(conn, actor, "account_payout_target", "account",
                 str(account_id),
                 before={"payout_target_pct": before["payout_target_pct"]},
                 after={"payout_target_pct": target_pct})
    return _ok(account_id=account_id, payout_target_pct=target_pct,
               cleared=target_pct is None)


def account_risk(conn: sqlite3.Connection, account_id: int, risk_pct: float,
                 actor: str = "operator") -> dict:
    """Set what one trade on this account may lose, in percent of its balance.

    Takes effect on the NEXT signal, not on open positions: a routing decision
    records the risk it was made under, and re-sizing a position that is already
    in the market is a second trade wearing the first one's ticket.

    The old value goes to the audit log. Changing what an account risks is the
    single most consequential edit in this system -- it is the one number that
    turns the master's trade into money at stake -- so it must be answerable
    after the fact.
    """
    row = conn.execute("SELECT risk_pct, label, broker_login FROM prop_account "
                       "WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")
    valid, error = _valid_risk(risk_pct)
    if not valid:
        return _fail(error)

    before = float(row["risk_pct"] or 0.0)
    after = float(risk_pct)
    conn.execute("UPDATE prop_account SET risk_pct=?, updated_at=? WHERE account_id=?",
                 (after, now(), account_id))
    safety.audit(conn, actor, "account_risk", "account", str(account_id),
                 before={"risk_pct": before}, after={"risk_pct": after})
    return _ok(account_id=account_id, risk_pct=after, previous=before,
               label=row["label"] or row["broker_login"])


def account_rebaseline(conn: sqlite3.Connection, account_id: int,
                       actor: str = "operator") -> dict:
    """Accept the current gap between our record and the broker as known.

    **This is the answer to an unclearable drift alert, and it is a confession
    rather than a repair.** `safety.expected_balance` builds our number from the
    trade record, so once that record has been emptied -- a reset, an import
    that only went back so far -- our number is short by exactly the profit whose
    rows went with it, and no future sync can ever close the gap. The alert
    would stand forever, and a warning that cannot be acted on is one the
    operator learns to scroll past, taking the orphan alerts next to it along.

    So the gap is measured once, written to `recon_baseline`, and drift is
    measured from there. What that buys is the ability to see the NEXT
    divergence: a close that was never recorded, a hand-placed trade, an EA
    sizing wrong. Those are the things this alert exists for, and they are
    invisible underneath a permanent one.

    Deliberately NOT folded into `starting_balance`. That number is what
    `fleet.headroom` measures the profit target and the fail line from; moving
    it to quiet an alert would move the two lines the firm judges the account
    on, and an evaluation would be marked passed or dead at the wrong balance.

    The broker's figure comes from the LAST RECONCILIATION rather than from
    `prop_account.balance`, because the cache is written by telemetry and
    baselining against it would be baselining the broker against itself. An
    account that has never reconciled is refused: there is nothing to accept.
    """
    row = conn.execute("SELECT label, broker_login, recon_baseline "
                       "FROM prop_account WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")

    latest = conn.execute(
        "SELECT broker_balance, at_ts FROM reconciliation "
        "WHERE account_id=? ORDER BY at_ts DESC LIMIT 1", (account_id,)).fetchone()
    if latest is None or latest["broker_balance"] is None:
        return _fail(f"account {account_id} has never reconciled -- there is no "
                     "broker balance to accept. Wait for its terminal to sync.")

    before = float(row["recon_baseline"] or 0.0)
    # Recompute at the current baseline, then shift by whatever is left over, so
    # this is idempotent: running it twice does not double the offset.
    ours = safety.expected_balance(conn, account_id)
    gap = round(float(latest["broker_balance"]) - float(ours), 2)
    after = round(before + gap, 2)

    conn.execute("UPDATE prop_account SET recon_baseline=?, updated_at=? "
                 "WHERE account_id=?", (after, now(), account_id))
    safety.clear_alert(conn, f"{safety.RECON_DRIFT}:{account_id}")
    safety.audit(conn, actor, "account_rebaseline", "account", str(account_id),
                 before={"recon_baseline": before},
                 after={"recon_baseline": after, "accepted": gap,
                        "broker_balance": float(latest["broker_balance"]),
                        "as_of": latest["at_ts"]})
    return _ok(account_id=account_id, recon_baseline=after, previous=before,
               accepted=gap, broker_balance=float(latest["broker_balance"]),
               as_of=latest["at_ts"], label=row["label"] or row["broker_login"])


def account_close(conn: sqlite3.Connection, account_id: int, reason: str,
                  actor: str = "operator", at_seq: int | None = None,
                  allow_factory: bool = False) -> dict:
    """Close an account and free its seat.

    `at_seq` is the signal it died on, inclusive -- the ✕ on the calendar is
    drawn at the tenancy's `to_seq`, so the same off-by-one that moved a
    promotion also moved a blow-up onto the trade after the one that killed it.
    Defaults to the last signal that has happened.

    **`allow_factory` is the factory's own key to this door.** `factory.advance`
    and `factory.graduate` settle a lineage and then close it here, which is
    correct -- closing is closing. What is not correct is the Fleet table
    closing one directly, because the settlement is what pays the hedge back
    into the sunk cost and ends the mandate; without it the lineage is shut
    while the hedge agent is still carrying its pairs.
    """
    if not allow_factory and (refusal := _not_the_factorys(
            conn, account_id,
            "Settle it from the Factory tab -- ▼ blown or 💰 payout -- which "
            "books what the hedge returned and revokes the agent's mandate. "
            "Closing it here would leave the hedge carrying open pairs for an "
            "account that no longer exists.")):
        return refusal
    if reason not in CLOSE_REASONS:
        return _fail(f"reason must be one of {', '.join(CLOSE_REASONS)}")
    stamp = now()
    changed = conn.execute(
        "UPDATE prop_account SET closed_at=?, close_reason=?, status=?, updated_at=? "
        "WHERE account_id=? AND closed_at IS NULL",
        (stamp, reason, "failed" if reason == "blown" else "completed",
         stamp, account_id)).rowcount
    if not changed:
        return _fail("no open account with that id")
    # A closed account must not keep a seat: the seat is the scarce thing, and
    # the account behind it in the buffer is waiting for exactly this.
    router.stand_account(conn, account_id, reason,
                         (router.current_seq(conn) - 1) if at_seq is None else int(at_seq))
    # AND IT RAISES NO MORE CONDITIONS. Every open alert on an account is about
    # something a RUNNING account is doing -- a breach, a drift, a refusal, a
    # target reached -- and none of those questions survives the account.
    # `factory_breach` was the one that showed it: raised on a max-loss breach,
    # keyed per account, cleared by nothing, so a lineage that had been settled,
    # closed and replaced days ago went on holding `/health` at `degraded` and
    # feeding the channel's escalation. The row survives with `cleared_at` set,
    # which is what every other condition in this codebase means by over, and
    # the closure itself is in `phase_transition` and the audit log besides.
    #
    # Cleared one key at a time rather than with one UPDATE, because clearing
    # is also a message: `safety.clear_alert` posts the resolution line under
    # the original and stops the escalation, and a bulk UPDATE would leave
    # `notify` escalating a condition the table says is finished.
    for live in conn.execute(
            "SELECT dedupe_key FROM alert WHERE account_id=? "
            "AND cleared_at IS NULL", (account_id,)).fetchall():
        safety.clear_alert(conn, live["dedupe_key"])
    safety.audit(conn, actor, "account_close", "account", str(account_id),
                 after={"reason": reason})
    return _ok(account_id=account_id, reason=reason)


# Every table that carries rows belonging to ONE account, with the column that
# says so and what a person loses when they go. Written out rather than
# discovered from `PRAGMA foreign_key_list`, because two of these are not
# foreign keys at all -- `execution_close` reaches its account through
# `execution`, and `node.account_id` is a binding to break rather than a row to
# destroy -- and a delete that silently skipped a table would leave rows
# pointing at an account id that no longer exists, which is exactly the state
# the calendar renders as a blank seat nobody can explain.
ACCOUNT_TABLES: tuple[tuple[str, str, str], ...] = (
    ("execution_close", "execution_id IN (SELECT execution_id FROM execution "
                        "WHERE account_id=?)", "how its copied trades ended"),
    ("execution", "account_id=?", "every order placed on it"),
    ("routing_decision", "account_id=?", "which signals it took, and why not"),
    ("occupancy", "account_id=?", "its seat tenancies — the calendar's rows"),
    ("seat", "occupant_id=?", "the seat it currently sits in"),
    ("phase_transition", "account_id=?", "its recorded passes"),
    ("payout_request", "account_id=?", "payouts asked for on it"),
    ("cash_flow", "account_id=?", "its fee, and any payout booked against it"),
    ("reconciliation", "account_id=?", "broker-versus-us comparisons"),
    ("alert", "account_id=?", "conditions raised about it"),
    ("account_snapshot", "account_id=?", "its balance/equity telemetry"),
    # v20. A factory lineage keeps its whole economic record in these two, and
    # they were added to the schema without being added here -- so deleting one
    # left its ledger and every hedge pair behind, attached to an account_id
    # that no longer existed, and the preview told the operator none of it was
    # at stake. `factory_event` and `factory_heartbeat` are deliberately absent:
    # the first is a fleet-wide log keyed by event, the second describes an
    # agent process rather than an account.
    ("hedge_position", "account_id=?", "every hedge pair it ever opened"),
    ("hedge_ledger", "account_id=?", "its sunk cost, K and friction history"),
    # v23, added in the same change as the table rather than the one after --
    # the v20 note above is what happens otherwise. This one fails louder than
    # it did then: `hedge_stage` has a foreign key to `prop_account`, so leaving
    # it out does not orphan rows quietly, it makes the DELETE raise and the
    # lineage undeletable.
    ("hedge_stage", "account_id=?", "its stage-by-stage journey"),
    # v25. `hedge_account` is DELIBERATELY ABSENT, like `factory_heartbeat`: a
    # hedge account outlives the attempts it carried and holds the operator's
    # own capital. Deleting attempt 14 must not delete the record of the $3,000
    # that hedged it. Its `cash_flow` rows survive too -- they carry only
    # `hedge_account_id`, so the `account_id=?` clause above does not see them,
    # which is the behaviour wanted and not an accident.
)


def account_delete_preview(conn: sqlite3.Connection, account_id: int) -> dict:
    """Exactly what deleting this account destroys, with row counts.

    Shown before the button does anything, for the same reason the system reset
    has a preview: "delete the account" means one thing to the person clicking
    and another to eleven tables, and the gap between them is where a real
    trading record dies.
    """
    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")
    rows = []
    for table, where, why in ACCOUNT_TABLES:
        try:
            count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}",
                                 (account_id,)).fetchone()[0]
        except sqlite3.OperationalError:
            continue                  # a table this build has not created yet
        if count:
            rows.append({"table": table, "rows": count, "why": why})
    node = conn.execute("SELECT node_id FROM node WHERE account_id=?",
                        (account_id,)).fetchone()
    return _ok(account_id=account_id,
               label=row["label"] or row["broker_login"],
               phase=row["phase"], balance=row["balance"],
               closed=row["closed_at"] is not None,
               node=node["node_id"] if node else None,
               destroys=rows,
               rows_affected=sum(r["rows"] for r in rows),
               confirm_with=str(account_id))


def account_delete(conn: sqlite3.Connection, account_id: int,
                   confirm: str | None = None, actor: str = "operator",
                   allow_factory: bool = False) -> dict:
    """Erase an account and everything that ever referenced it.

    **This is not `account_close`, and the difference is the whole point.**
    Closing records that an evaluation ended -- it keeps its trades, its seat
    history and its fee, because a blown account is evidence and the bankroll is
    measured against the fee you actually paid. Deleting says it never belonged
    here: an account added by mistake, a duplicate, a test row. Anything you
    would still want to look at later should be CLOSED.

    `confirm` must be the account id typed back. Not a modal that can be
    dismissed by pressing return -- the one destructive action on this page that
    cannot be undone should cost a keystroke that names its target.

    The audit entry survives it: `audit_log` is not in `ACCOUNT_TABLES`, so the
    record that the account existed and was deleted outlives the account.
    """
    row = conn.execute("SELECT * FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")
    # `hedge_ledger` IS in `ACCOUNT_TABLES`, so a delete reached from the Fleet
    # table would take the frozen K, the sunk cost and the friction history with
    # it -- silently, and for an account the hedge agent may still be mirroring.
    # `factory.delete_lineage` passes `allow_factory` because it refuses while
    # a hedge is still OPEN and detaches the settled ones rather than letting
    # this delete destroy them; this door does neither. (It said so before it
    # was true: nothing checked, and deleting a lineage that had hedged took
    # 453.92 of real money out of the books while it sat in the float.)
    if not allow_factory and (refusal := _not_the_factorys(
            conn, account_id,
            "Erase it with the 🗑 on the Factory tab, which refuses while the "
            "hedge still holds pairs against it. Deleting here would take the "
            "frozen K and the sunk cost with it.")):
        return refusal
    if str(confirm or "").strip() != str(account_id):
        return _fail(f"type the account id ({account_id}) to confirm the delete")

    deleted: dict[str, int] = {}
    for table, where, _ in ACCOUNT_TABLES:
        try:
            count = conn.execute(f"DELETE FROM {table} WHERE {where}",
                                 (account_id,)).rowcount
        except sqlite3.OperationalError:
            continue
        if count:
            deleted[table] = count
    # The terminal is not deleted -- it is a machine that exists whatever we do
    # with our records of it. It is unbound, so it shows as free to bind rather
    # than as trading an account that is gone.
    node = conn.execute("SELECT node_id FROM node WHERE account_id=?",
                        (account_id,)).fetchone()
    if node:
        conn.execute("UPDATE node SET account_id=NULL WHERE account_id=?", (account_id,))
    conn.execute("DELETE FROM prop_account WHERE account_id=?", (account_id,))
    safety.audit(conn, actor, "account_delete", "account", str(account_id),
                 before={"label": row["label"], "login": row["broker_login"],
                         "phase": row["phase"], "balance": row["balance"]},
                 after={"deleted": deleted,
                        "node_unbound": node["node_id"] if node else None})
    return _ok(account_id=account_id,
               label=row["label"] or row["broker_login"],
               deleted=deleted, rows_deleted=sum(deleted.values()),
               node_unbound=node["node_id"] if node else None)


def _natural_key(text: str | None) -> tuple:
    """Sort `#2` before `#10`. Plain string order puts it after."""
    parts = re.split(r"(\d+)", (text or "").lower())
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts)


def _reset_account_sequence(conn: sqlite3.Connection) -> int:
    """Park the AUTOINCREMENT counter on the highest id in the fleet.

    `prop_account.account_id` is `INTEGER PRIMARY KEY AUTOINCREMENT`, so SQLite
    keeps a high-water mark in `sqlite_sequence` and **never lowers it by
    itself** -- that is the guarantee AUTOINCREMENT exists to give. Compacting
    the ids to 1..5 therefore left the counter on 11, and the next account
    bought came back as **12**: a fleet renumbered specifically to read 1..N
    with a 12 at the bottom of it.

    So the counter is reset here and nowhere else. Everywhere else that
    guarantee is worth having -- an id freed by `account_delete` must not be
    handed to a different account while the old one is still named in the audit
    log. This one operation has already decided the opposite, out loud.
    """
    top = int(conn.execute(
        "SELECT COALESCE(MAX(account_id), 0) FROM prop_account").fetchone()[0])
    # sqlite_sequence has no unique index on `name`, so INSERT OR REPLACE would
    # append a second row rather than replace the first. Update, then insert
    # only if there was nothing to update (no account has ever been inserted).
    cur = conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='prop_account'",
                       (top,))
    if not cur.rowcount:
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('prop_account', ?)",
                     (top,))
    return top


def accounts_renumber(conn: sqlite3.Connection, order: list[int] | None = None,
                      force: bool = False, actor: str = "operator") -> dict:
    """Compact the account ids to 1..N, in the order the fleet table shows them.

    **This is the one operation that changes an `account_id`, and everywhere else
    in this system that id is treated as permanent** -- it is what carries a
    seat, a tenancy history and a balance curve across the three sets of broker
    books a passing account is issued. So this exists for exactly one situation:
    a fleet whose numbering has gaps because rows were added and deleted while it
    was being set up, and which has not traded yet.

    **It refuses once there is a trade record**, and `force` is the only way
    past. The id is not just a key by then -- it is in the audit log, in every
    screenshot taken of the calendar, and in whatever the operator wrote down.
    Renumbering there does not lose data, it silently changes what the existing
    record MEANS, which is worse.

    Everything that points at an account moves with it, in one transaction:
    every table in `ACCOUNT_TABLES`, the seat it occupies, its terminal binding,
    and `audit_log.target_id` -- that last one so the account's own history keeps
    naming it. The mapping is written to the audit log as one entry. The
    AUTOINCREMENT counter is parked on the last id, so the next account bought
    continues the run rather than resuming the old high-water mark.
    """
    accounts = conn.execute(
        "SELECT account_id, label, broker_login, firm_id FROM prop_account").fetchall()
    if not accounts:
        return _fail("no accounts to renumber")

    if not force:
        # A TRADE record, specifically. `cash_flow` is deliberately not in this
        # list: every account bought has a fee against it, so blocking on one
        # would refuse the exact situation this exists for -- a fleet still
        # being set up. Its rows move with the renumber like everything else.
        blockers = {}
        for table in ("execution", "routing_decision", "phase_transition",
                      "payout_request"):
            try:
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.OperationalError:
                continue
            if count:
                blockers[table] = count
        if blockers:
            detail = ", ".join(f"{n} {t} row(s)" for t, n in blockers.items())
            return _fail(
                f"this fleet has a record already ({detail}). Renumbering would "
                "change what every existing reference to an account means — "
                "including the audit log. Pass force to do it anyway.")

    if order:
        wanted = [int(a) for a in order]
        known = {int(r["account_id"]) for r in accounts}
        if set(wanted) != known:
            return _fail("the order must list every account exactly once")
        sequence = wanted
    else:
        # The default order is the order the fleet table draws in --
        # `fleet_view` sorts by `(firm_id, account_id)` -- so afterwards the id
        # column reads 1..N straight down the page. Sorting by label alone put
        # the numbering in an order nothing on screen was in, which is the
        # complaint this operation exists to answer.
        sequence = [int(r["account_id"]) for r in sorted(
            accounts, key=lambda r: (r["firm_id"] or "",
                                     _natural_key(r["label"] or r["broker_login"]),
                                     int(r["account_id"])))]

    mapping = {old: new for new, old in enumerate(sequence, start=1)}
    if all(old == new for old, new in mapping.items()):
        # Still reset the counter. Ids of 1..N with the next insert landing on
        # 12 is the same defect, and it is the half of it that is invisible
        # until an account is bought.
        return _ok(renumbered=0, mapping={}, unchanged=True,
                   next_id=_reset_account_sequence(conn) + 1)

    # Two passes through a scratch range, because a direct 8->6 collides with the
    # 6 that is still there. Offsetting past the highest id in play makes every
    # intermediate value free.
    #
    # And the passes are only legal with the foreign keys DEFERRED: the parent
    # row moves before its children do, so between the two statements every
    # `occupancy`, `execution` and `routing_decision` row points at an id that
    # does not exist yet. `defer_foreign_keys` holds the check to COMMIT, which
    # is the only moment the fleet is required to be consistent. It resets by
    # itself at the end of the transaction -- including on the rollback that
    # `_apply` does when a refusal comes back.
    conn.execute("PRAGMA defer_foreign_keys=ON")
    offset = max(max(mapping), max(mapping.values())) + 1000
    targets = [("prop_account", "account_id"), ("node", "account_id"),
               ("seat", "occupant_id"), ("audit_log", "target_id")]
    targets += [(table, "account_id") for table, where, _ in ACCOUNT_TABLES
                if where.startswith("account_id")]

    def shift(pairs: list[tuple[int, int]]) -> None:
        for table, column in targets:
            for old, new in pairs:
                where = (f"{column}=? AND target_type='account'"
                         if table == "audit_log" else f"{column}=?")
                params = (str(new), str(old)) if table == "audit_log" else (new, old)
                try:
                    conn.execute(f"UPDATE {table} SET {column}=? WHERE {where}", params)
                except sqlite3.OperationalError:
                    continue

    # `execution_close` reaches its account through `execution`, so it carries no
    # account column and needs no pass -- the same reason it is spelled out in
    # `ACCOUNT_TABLES` rather than discovered from the foreign keys.
    shift([(old, old + offset) for old in mapping])
    shift([(old + offset, new) for old, new in mapping.items()])
    top = _reset_account_sequence(conn)

    safety.audit(conn, actor, "accounts_renumber", "fleet", None,
                 before={"ids": sorted(mapping)},
                 after={"mapping": {str(k): v for k, v in mapping.items()},
                        "next_id": top + 1})
    moved = {old: new for old, new in mapping.items() if old != new}
    return _ok(renumbered=len(moved), mapping=mapping, moved=moved,
               next_id=top + 1, order=[mapping[a] for a in sequence])


# ---------------------------------------------------------------------------
# nodes
# ---------------------------------------------------------------------------

def node_list(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT n.*, a.label, a.firm_id FROM node n
        LEFT JOIN prop_account a USING (account_id) ORDER BY n.role, n.node_id
    """).fetchall()
    return [dict(r, status=fleet.node_status(r["last_ping"])) for r in rows]


def node_bind(conn: sqlite3.Connection, node_id: str, account_id: int,
              force: bool = False, actor: str = "operator") -> dict:
    """Attach a terminal to an account, and backfill what it already reported.

    Refuses a second terminal on one account unless forced, because two
    terminals on one account double every trade -- which shows up as a
    reconciliation breach hours later rather than as an error here.
    """
    if conn.execute("SELECT 1 FROM prop_account WHERE account_id=?",
                    (account_id,)).fetchone() is None:
        return _fail(f"no account {account_id}")
    if conn.execute("SELECT 1 FROM node WHERE node_id=?", (node_id,)).fetchone() is None:
        return _fail(f"no node {node_id!r} -- a terminal registers itself on its "
                     "first sync, so start the EA and look again")
    taken = conn.execute("SELECT node_id FROM node WHERE account_id=? AND node_id<>?",
                         (account_id, node_id)).fetchone()
    if taken and not force:
        return _fail(f"account {account_id} is already bound to {taken['node_id']!r}. "
                     "Two terminals on one account double every trade.",
                     needs_force=True, bound_to=taken["node_id"])
    # The master AND the factory's lineages are refused in `fleet.bind_node` --
    # the rule belongs next to the write it protects, since the API and the
    # rehearsal reach that function without coming through here. This turns the
    # exception into the same `{ok: False, error: ...}` shape every other
    # refusal on this surface has, so the CLI, the control API and the fleet
    # table all report it identically.
    try:
        result = fleet.bind_node(conn, node_id, account_id)
    except ValueError as error:
        return _fail(str(error))
    safety.audit(conn, actor, "node_bind", "account", str(account_id),
                 after={"node": node_id})
    return _ok(node_id=node_id, account_id=account_id, **result)


# **A NODE ROW IS A TERMINAL THAT ONCE REPORTED, AND IT NEVER LEFT ON ITS OWN.**
# `register_node` upserts on the id an EA sends in `X-Node-Id`, so every id ever
# used leaves a row behind forever -- rename a terminal, retire a laptop, or
# change `MASTER_ID` while editing inputs, and the old identity stays on the
# page looking like a second terminal.
#
# Measured: relocating the master onto the VPS produced `Master_01` (the laptop,
# first seen 2026-08-11) and `Master_VPS` (the box, first seen 2026-08-22) side
# by side, both drawn as SIGNAL SOURCE and both recently pinged, because the
# operator had toggled `MASTER_ID` between two EA reloads. Two masters on the
# page is exactly the alarming state this system is supposed to raise -- so the
# one that is NOT a real terminal has to be removable, or the alarm is noise.

# The live-state caches, keyed by node id, per role. These are "latest", so they
# go with the node. Everything else that carries a node id -- `execution`,
# `account_snapshot`, `routing_decision`, `alert` -- is the RECORD, and stays:
# a trade that happened, happened, whatever the terminal is called now. None of
# them is a foreign key to `node`, so nothing is orphaned by this.
NODE_CACHES = {
    "master": (("master_accounts", "master_id"), ("active_trades", "master_id")),
    "slave": (("slave_accounts", "slave_id"), ("slave_trades", "slave_id")),
}


def _node_or_fail(conn: sqlite3.Connection, node_id: str):
    row = conn.execute("SELECT * FROM node WHERE node_id=?", (node_id,)).fetchone()
    if row is None:
        return None, _fail(f"no node {node_id!r}")
    return row, None


def node_forget_preview(conn: sqlite3.Connection, node_id: str) -> dict:
    """What forgetting this terminal removes, and what it keeps."""
    row, refusal = _node_or_fail(conn, node_id)
    if refusal:
        return refusal
    clears, keeps = [], []
    for table, column in NODE_CACHES.get(row["role"], ()):
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column}=?",
                             (node_id,)).fetchone()[0]
        except sqlite3.OperationalError:
            continue
        clears.append({"table": table, "rows": n})
    for table, column, why in (
            ("execution", "slave_id", "trades this terminal actually placed"),
            ("account_snapshot", "node_id", "its balance/equity telemetry"),
            ("alert", "node_id", "what it raised")):
        try:
            n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column}=?",
                             (node_id,)).fetchone()[0]
        except sqlite3.OperationalError:
            continue
        if n:
            keeps.append({"table": table, "rows": n, "why": why})
    return _ok(node_id=node_id, role=row["role"], account_id=row["account_id"],
               status=fleet.node_status(row["last_ping"]), last_ping=row["last_ping"],
               clears=clears, keeps=keeps,
               rows_removed=sum(c["rows"] for c in clears) + 1)


def node_forget(conn: sqlite3.Connection, node_id: str, *, force: bool = False,
                actor: str = "operator") -> dict:
    """Remove a terminal that is not coming back. Two refusals, both earned.

    **A LIVE TERMINAL CANNOT BE FORGOTTEN, and forcing it is a no-op wearing a
    success toast.** `register_node` upserts on every sync, so a node deleted
    while its EA is polling is back within the poll interval -- the row returns
    with a new `first_seen`, which is strictly worse than not having pressed the
    button. Staleness is therefore not a warning here, it is the precondition:
    stop the EA, wait for the node to go stale, then forget it. `force` exists
    for a terminal that is stale by the policy's own clock but whose last ping
    is recent enough to trip the guard -- it does not make a running EA go away.

    **A BOUND NODE IS REFUSED OUTRIGHT.** The binding says which account this
    terminal trades; breaking it as a side effect of tidying the page is the
    compound action this repo argues against everywhere else. Unbind first, and
    see the account you are detaching while you do it.

    What goes is the node row and its live-state caches. What stays is the
    record -- executions, telemetry, alerts, routing decisions. They carry the
    id as TEXT and never as a foreign key, so a forgotten terminal's trades keep
    naming it and no join breaks.
    """
    row, refusal = _node_or_fail(conn, node_id)
    if refusal:
        return refusal
    if row["account_id"] is not None:
        return _fail(f"{node_id!r} is bound to account {row['account_id']}. Unbind it "
                     "first -- which account a terminal trades is a decision, not "
                     "housekeeping.", account_id=row["account_id"])

    status = fleet.node_status(row["last_ping"])
    if status == "online" and not force:
        return _fail(f"{node_id!r} pinged {row['last_ping']} and is still online. A "
                     "terminal registers itself on every sync, so this row would be "
                     "back within one poll. Stop the EA first.",
                     needs_force=True, status=status, last_ping=row["last_ping"])

    before = node_forget_preview(conn, node_id)
    emptied = {}
    for table, column in NODE_CACHES.get(row["role"], ()):
        try:
            n = conn.execute(f"DELETE FROM {table} WHERE {column}=?", (node_id,)).rowcount
        except sqlite3.OperationalError:
            continue
        if n:
            emptied[table] = n
    conn.execute("DELETE FROM node WHERE node_id=?", (node_id,))
    safety.audit(conn, actor, "node_forget", "node", node_id,
                 before={"role": row["role"], "first_seen": row["first_seen"],
                         "last_ping": row["last_ping"], "status": status,
                         "broker": row["broker"]},
                 after={"emptied": emptied, "forced": bool(force),
                        "kept": {k["table"]: k["rows"] for k in before.get("keeps", [])}})
    return _ok(node_id=node_id, role=row["role"], emptied=emptied,
               kept=before.get("keeps", []), forced=bool(force))


# ---------------------------------------------------------------------------
# cash
# ---------------------------------------------------------------------------

def cash_add(conn: sqlite3.Connection, *, kind: str, amount: float,
             account_id: int | None = None, firm_id: str | None = None,
             currency: str = "USD", at_ts: str | None = None,
             reference: str | None = None, note: str | None = None,
             hedge_account_id: int | None = None,
             actor: str = "operator") -> dict:
    """Book real money. Signs are enforced here, not trusted from the caller:
    fees leave, payouts arrive, and a bankroll with those the wrong way round is
    worse than one with no entries at all."""
    if kind not in CASH_KINDS:
        return _fail(f"kind must be one of {', '.join(CASH_KINDS)}")
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return _fail(f"amount {amount!r} is not a number")
    if kind == "adjustment":
        signed = amount                       # the one kind that may go either way
    elif kind in ("eval_fee", "chargeback", "withdrawal", "hedge_funding"):
        # `hedge_funding` joins the outgoings: capital leaving the bankroll to
        # sit at a broker is not spent, but it is not available either.
        signed = -abs(amount)
    else:
        signed = abs(amount)

    # A transfer has to name the account it moves money to or from, or it is a
    # movement with one end -- and `in_hedge_accounts` would then be a number
    # nobody could trace to a broker.
    if kind in HEDGE_TRANSFER_KINDS and not hedge_account_id:
        return _fail(f"{kind} must name a hedge account")
    if hedge_account_id:
        row = conn.execute("SELECT 1 FROM hedge_account WHERE hedge_account_id=?",
                           (hedge_account_id,)).fetchone()
        if row is None:
            return _fail(f"no hedge account {hedge_account_id}")

    if firm_id is None and account_id:
        row = conn.execute("SELECT firm_id FROM prop_account WHERE account_id=?",
                           (account_id,)).fetchone()
        firm_id = row["firm_id"] if row else None
    conn.execute("""
        INSERT INTO cash_flow (account_id, hedge_account_id, firm_id, kind,
                               amount, currency, at_ts, reference, entered_by,
                               note)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (account_id, hedge_account_id, firm_id, kind, signed, currency,
          at_ts or now(), reference, actor, note))
    if hedge_account_id:
        _refresh_hedge_funded(conn, int(hedge_account_id))
    # `cash_add` writes no audit row -- it IS the record -- so the channel is
    # hooked here rather than through `safety.audit` like everything else.
    notify.push_cash(conn, kind, signed, account_id, firm_id, note, actor)
    return _ok(kind=kind, amount=signed, account_id=account_id,
               hedge_account_id=hedge_account_id)


def _refresh_hedge_funded(conn: sqlite3.Connection, hedge_account_id: int) -> None:
    """Re-derive `hedge_account.funded` from the ledger.

    A cache, kept the way `prop_account.balance` is: the rows are the truth and
    this is what every view reads. Recomputed from them rather than incremented,
    so a correction to a funding row cannot leave the two disagreeing.

    GROSS FUNDING, not net of what came back out. `funded` answers one
    question -- how much capital did the operator put into this account -- and
    withdrawals and fees are reported next to it rather than folded into it. An
    account funded with 3,000 that has since paid out 3,000 of profit is still
    an account funded with 3,000, and netting them would show it as 0 and make
    the chart's opening line meaningless.

    This has to agree with `factory._hedge_account_row`, which recomputes the
    same figure for display: a cache that disagrees with the thing it caches is
    worse than no cache.
    """
    total = conn.execute(
        "SELECT COALESCE(SUM(-amount), 0) t FROM cash_flow "
        "WHERE hedge_account_id=? AND kind='hedge_funding'",
        (hedge_account_id,)).fetchone()["t"]
    conn.execute("UPDATE hedge_account SET funded=? WHERE hedge_account_id=?",
                 (round(float(total), 2), hedge_account_id))


def bankroll(conn: sqlite3.Connection) -> dict:
    return fleet.bankroll(conn)


# ---------------------------------------------------------------------------
# policy and seats
# ---------------------------------------------------------------------------

def policy_import(conn: sqlite3.Connection, file: str | Path,
                  actor: str = "operator") -> dict:
    """Make the simulator's `defaults.yaml` the live fleet policy.

    The nested `phases:` block flattens to `<phase>_<name>` here exactly as
    `presets.load_defaults` flattens it for `SimulationConfig`, so the fleet runs
    the seat counts, ladder rungs and duty cycles the model was measured at --
    rather than a set of numbers someone typed twice.
    """
    try:
        import yaml
    except ImportError:
        return _fail("pyyaml is not installed here")
    path = Path(file)
    if not path.exists():
        return _fail(f"no such file: {path}")

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    flat = dict(data)
    for phase, block in (data.get("phases") or {}).items():
        for key, value in (block or {}).items():
            flat[f"{phase}_{key}"] = value

    missing = [c for c in POLICY_COLUMNS if c not in flat]
    if missing:
        return _fail(f"{path.name} is missing {', '.join(missing)}")

    # Supersede rather than overwrite. Every routing decision stamps its
    # policy_id, so "why did A3 rest on trade 412" stays answerable after the
    # policy has moved on.
    try:
        current = dict(router.current_policy(conn))
    except router.NoPolicy:
        current = {}
    stamp = now()
    conn.execute("UPDATE fleet_policy SET effective_to=? WHERE effective_to IS NULL",
                 (stamp,))
    # The YAML has nothing to say about the live-only columns, so they come
    # from the policy being superseded rather than from the schema default --
    # importing a ladder must not reset the signal TTL or the TP buffer.
    live = _carry_live_columns(current)
    columns = ", ".join([*POLICY_COLUMNS, *live])
    values = [*[flat[c] for c in POLICY_COLUMNS], *live.values()]
    conn.execute(f"""
        INSERT INTO fleet_policy (effective_from, {columns}, created_by, imported_from)
        VALUES (?,{','.join('?' * len(values))},?,?)
    """, [stamp, *values, actor, str(path)])
    policy_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    safety.audit(conn, actor, "policy_import", "policy", str(policy_id),
                 after={"file": str(path)})
    return _ok(policy_id=policy_id, settings={c: flat[c] for c in POLICY_COLUMNS})


def _carry_live_columns(current: dict, settings: dict | None = None) -> dict:
    """The live-only policy values for a new row: what was asked, else what is
    in force, else the documented default. Never the schema default by accident.
    """
    out = {}
    for column, fallback in LIVE_POLICY_COLUMNS.items():
        raw = (settings or {}).get(column)
        if raw is None:
            raw = current.get(column)
        if raw is None:
            raw = fallback
        try:
            out[column] = _cast_live(raw, fallback)
        except (TypeError, ValueError):
            out[column] = fallback
    return out


def policy_set(conn: sqlite3.Connection, settings: dict, actor: str = "operator") -> dict:
    """Write a new fleet policy from explicit numbers, superseding the current one.

    The seat count, ladder rung and duty cycle are the three settings that decide
    what the fleet actually does, and until this existed the only way to change
    them was to edit `defaults.yaml` and re-import -- which is fine on a laptop
    and useless from a browser.

    It supersedes rather than edits, exactly as `policy_import` does: every
    routing decision stamps its `policy_id`, so "why did A3 rest on signal 412"
    stays answerable after the policy has moved on. Anything not supplied is
    carried forward from the policy in force.
    """
    try:
        current = dict(router.current_policy(conn))
    except router.NoPolicy:
        current = {}

    values = {}
    for column in POLICY_COLUMNS:
        raw = settings.get(column, current.get(column))
        if raw is None:
            return _fail(f"{column} has no value, and no current policy to inherit from")
        try:
            values[column] = int(raw) if column.endswith(
                ("_seats", "_trades")) else float(raw)
        except (TypeError, ValueError):
            return _fail(f"{column}: {raw!r} is not a number")
        if values[column] < 0:
            return _fail(f"{column} cannot be negative")

    # **SEATS MAY GO TO ZERO, BUT NOT OUT FROM UNDER SOMEBODY.** A band with no
    # seats is how the ladder is made funded-only, and how a level is retired
    # without dropping the columns that explain past decisions. What must never
    # happen is a seat count below the number of accounts sitting in that band:
    # the occupancy rows would outlive the seats they name, and `SeatingChart`
    # would rebuild a chart that cannot hold its own tenants.
    seated = {row["phase"]: int(row["n"]) for row in conn.execute(
        "SELECT phase, COUNT(*) AS n FROM occupancy "
        "WHERE to_seq IS NULL GROUP BY phase")}
    for phase in schema.PHASES:
        held = seated.get(phase, 0)
        if values[f"{phase}_seats"] < held:
            return _fail(
                f"{phase} has {held} account(s) seated -- unseat "
                f"{held - values[f'{phase}_seats']} of them before cutting it "
                f"to {values[f'{phase}_seats']} seat(s)")
        # A duty cycle with no ON block never trades; one with no OFF block
        # never rests, which is the copy-all arm wearing the fleet's clothes.
        # A band with no seats has nothing to rotate, so it is exempt.
        if values[f"{phase}_seats"] > 0 and values[f"{phase}_rotation_on_trades"] < 1:
            return _fail(f"{phase} rotation_on_trades must be at least 1 -- "
                         "a level that never trades is not a level")

    values.update(_carry_live_columns(current, settings))

    stamp = now()
    conn.execute("UPDATE fleet_policy SET effective_to=? WHERE effective_to IS NULL",
                 (stamp,))
    columns = list(values)
    conn.execute(f"""
        INSERT INTO fleet_policy (effective_from, {", ".join(columns)}, created_by, imported_from)
        VALUES (?,{','.join('?' * len(columns))},?,?)
    """, [stamp, *[values[c] for c in columns], actor, "control centre"])
    policy_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    changed = {k: v for k, v in values.items() if current.get(k) != v}
    safety.audit(conn, actor, "policy_set", "policy", str(policy_id),
                 before={k: current.get(k) for k in changed}, after=changed)
    return _ok(policy_id=policy_id, changed=changed, settings=values)


def reseat_all(conn: sqlite3.Connection, actor: str = "operator") -> list[dict]:
    """Re-apply the current policy's rungs to everyone already seated.

    Changing the ladder rung means nothing on its own: a seat's `start_seq` was
    written when the account was seated, under the old rung, and nothing
    re-reads it. Occupancy is rebuilt rather than edited because
    `start_step_for` reads the seats already claimed -- re-seating on top of
    stale rows would push every entrant a rung further out than intended.

    Accounts keep their phase; only where they sit and when they start moves.
    """
    sitting = conn.execute("""
        SELECT o.account_id, a.phase FROM occupancy o
        JOIN prop_account a USING (account_id)
        WHERE o.to_seq IS NULL AND a.closed_at IS NULL
        ORDER BY o.account_id
    """).fetchall()
    conn.execute("DELETE FROM occupancy WHERE to_seq IS NULL")

    out = []
    for row in sitting:
        result = router.seat_account(conn, row["account_id"], row["phase"])
        if result.get("seated"):
            out.append({"account_id": row["account_id"], "phase": row["phase"],
                        "seat": result["seat_index"], "start_seq": result["start_seq"]})
    safety.audit(conn, actor, "reseat_all", "fleet", None,
                 after={"reseated": len(out)})
    return out


def policy_show(conn: sqlite3.Connection) -> dict:
    """The seating chart the fleet will actually run, per level, plus who sits where."""
    try:
        policy = router.current_policy(conn)
    except router.NoPolicy as error:
        return _fail(str(error))

    from tradesync.live.copier.seating_bridge import Phase, rotation_offset
    levels = []
    for phase in Phase.ORDER:
        seats = policy[f"{phase}_seats"]
        on = policy[f"{phase}_rotation_on_trades"]
        off = policy[f"{phase}_rotation_off_trades"]
        levels.append({
            "phase": phase,
            "seats": seats,
            "stagger_trades": policy[f"{phase}_stagger_trades"],
            "rotation_on_trades": on,
            "rotation_off_trades": off,
            "offsets": [rotation_offset(k, on, off) for k in range(seats)],
        })

    seated = conn.execute("""
        SELECT o.phase, o.seat_index, o.account_id, o.start_seq, o.from_seq, a.label
          FROM occupancy o LEFT JOIN prop_account a USING (account_id)
         WHERE o.to_seq IS NULL ORDER BY o.phase, o.seat_index
    """).fetchall()
    return _ok(policy_id=policy["policy_id"],
               imported_from=policy["imported_from"],
               levels=levels,
               risk={"eval1": policy["eval_p1_risk_pct"],
                     "eval2": policy["eval_p2_risk_pct"],
                     "funded": policy["funded_risk_pct"],
                     "cap": policy["max_risk_pct"],
                     "fail_proximity_pct": policy["fail_proximity_pct"],
                     "daily_proximity_pct": policy["daily_proximity_pct"]},
               target_buffer_pct=policy["target_buffer_pct"],
               daily_buffer_pct=_carry_live_columns(dict(policy))["daily_buffer_pct"],
               # Editable since v41. Before that `router` applied its own
               # fallback, so the dashboard could not show the number it was
               # already using -- see the v41 migration.
               fail_buffer_pct=_carry_live_columns(dict(policy))["fail_buffer_pct"],
               news=news.settings(policy),
               # A seat held by an account that will never trade again is not
               # an available seat, and the count of occupied seats cannot tell
               # you that on its own. Read here rather than recomputed in the
               # page, so the number and the alert can never disagree.
               dead_seats=safety.check_dead_seats(conn),
               seated=[dict(r) for r in seated])


# ---------------------------------------------------------------------------
# the news guard
# ---------------------------------------------------------------------------

def news_refresh(conn: sqlite3.Connection, days: int = news.FEED_MAX_DAYS,
                 actor: str = "operator") -> dict:
    """Pull the economic calendar. **The only operation here that leaves the box.**

    A failure leaves the calendar exactly as it was and says why -- an empty
    calendar would be a guard that quietly stopped guarding, which is the one
    outcome a refresh must never produce.
    """
    result = news.refresh(conn, days, actor)
    if not result.get("ok"):
        return _fail(f"calendar refresh failed: {result.get('error')}")
    safety.audit(conn, actor, "news_refresh", "news", after=result)
    conn.commit()
    return _ok(**result)


def news_list(conn: sqlite3.Connection, days: int = news.FEED_MAX_DAYS) -> dict:
    """The calendar the tab draws, plus where the fleet stands against it."""
    policy = router.current_policy(conn)
    guard = news.guard(conn, policy)
    # The currency list is carried so the settings can be CHECKBOXES built
    # from what the calendar actually holds, rather than a text field somebody
    # has to spell a currency code into correctly.
    return _ok(state={**guard.describe(),
                      "options": news.calendar_options(conn)},
               events=news.upcoming(conn, policy, days),
               recent=_news_withdrawals(conn))


def _news_withdrawals(conn: sqlite3.Connection, limit: int = 25) -> list[dict]:
    """What the guard actually DID -- which tickets it took back, and when.

    A guard with no record of its own actions is one you have to take on faith
    the morning after a release.
    """
    rows = conn.execute("""
        SELECT d.withdrawn_at, d.account_id, a.label, d.node_id,
               s.master_ticket, s.symbol, s.seq
          FROM routing_decision d
          JOIN signal s USING (signal_id)
          LEFT JOIN prop_account a USING (account_id)
         WHERE d.withdrawn_reason = ?
         ORDER BY d.withdrawn_at DESC LIMIT ?
    """, (news.NEWS_REASON, limit)).fetchall()
    return [dict(r) for r in rows]


def news_ignore(conn: sqlite3.Connection, news_id: int, ignored: bool = True,
                note: str | None = None, actor: str = "operator") -> dict:
    """Mute one event, or un-mute it. **The operator's hand, and a refresh never
    overwrites it** -- every other column on the row belongs to the feed and is
    rewritten every half hour."""
    row = conn.execute("SELECT * FROM news_event WHERE news_id=?",
                       (news_id,)).fetchone()
    if row is None:
        return _fail(f"no news event {news_id}")
    conn.execute("UPDATE news_event SET ignored=?, ignore_note=? WHERE news_id=?",
                 (1 if ignored else 0, note, news_id))
    safety.audit(conn, actor, "news_ignore", "news", str(news_id),
                 before={"ignored": bool(row["ignored"])},
                 after={"ignored": bool(ignored), "note": note,
                        "title": row["title"], "at_utc": row["at_utc"]})
    conn.commit()
    return _ok(news_id=news_id, ignored=bool(ignored), title=row["title"])


def news_blackout(conn: sqlite3.Connection, from_utc: str, to_utc: str,
                  note: str = "manual blackout", actor: str = "operator") -> dict:
    """Black the fleet out over a window nobody published.

    **A row with `source='manual'`, not a second table.** It then reuses the
    filter, the window merge, the display, the audit trail and the flatten for
    nothing -- and, unlike a feed event, it takes no lead or tail: the operator
    typed the window they meant, so it is honoured exactly.
    """
    start, end = news._parse(from_utc), news._parse(to_utc)
    if start is None or end is None:
        return _fail("from and to must be ISO timestamps")
    if end <= start:
        return _fail("the window ends before it starts")
    stamp = now()
    conn.execute("""
        INSERT INTO news_event (source, at_utc, title, instrument, impact,
            restriction, event_type, until_utc, first_seen, last_seen)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source, at_utc, title, instrument) DO UPDATE
           SET until_utc=excluded.until_utc, last_seen=excluded.last_seen,
               withdrawn_at=NULL, ignored=0
    """, (news.SOURCE_MANUAL, news._iso(start), note, "All", "high", 1,
          "normal", news._iso(end), stamp, stamp))
    news_id = conn.execute(
        "SELECT news_id FROM news_event WHERE source=? AND at_utc=? AND title=? "
        "AND instrument='All'",
        (news.SOURCE_MANUAL, news._iso(start), note)).fetchone()["news_id"]
    safety.audit(conn, actor, "news_blackout", "news", str(news_id),
                 after={"from": news._iso(start), "to": news._iso(end),
                        "note": note})
    conn.commit()
    return _ok(news_id=news_id, **{"from": news._iso(start), "to": news._iso(end)})


def news_blackout_clear(conn: sqlite3.Connection, news_id: int,
                        actor: str = "operator") -> dict:
    """Lift a manual blackout. Feed events are muted with `news_ignore` instead
    -- deleting one would only have the next refresh put it straight back."""
    row = conn.execute("SELECT * FROM news_event WHERE news_id=? AND source=?",
                       (news_id, news.SOURCE_MANUAL)).fetchone()
    if row is None:
        return _fail(f"no manual blackout {news_id}")
    conn.execute("DELETE FROM news_event WHERE news_id=?", (news_id,))
    safety.audit(conn, actor, "news_blackout_clear", "news", str(news_id),
                 before={"from": row["at_utc"], "to": row["until_utc"],
                         "note": row["title"]})
    conn.commit()
    return _ok(news_id=news_id)


def seat(conn: sqlite3.Connection, account_id: int, phase: str,
         actor: str = "operator") -> dict:
    # `router.seat_account` refuses this too -- it has to, because `promote` and
    # `reseat_all` reach it without coming through here -- but the message an
    # operator gets should name the tab, and the router has no opinion about
    # tabs.
    if (refusal := _not_the_factorys(
            conn, account_id,
            "It runs on its own, hedged, and the ladder begins AFTER it "
            "graduates. Watch it on the Factory tab.")):
        return refusal
    try:
        result = router.seat_account(conn, account_id, phase)
    except router.NoPolicy as error:
        return _fail(str(error))
    if not result["seated"]:
        return _fail(result["error"])
    safety.audit(conn, actor, "seat", "account", str(account_id),
                 after={"phase": phase, "seat": result["seat_index"]})
    return _ok(**result)


def unseat(conn: sqlite3.Connection, account_id: int, reason: str,
           actor: str = "operator") -> dict:
    """Take the account out of the rotation and free the seat it held.

    **This is how you stop copying to one account without ending it.** An
    unseated account fails `evaluate`'s "not seated" gate, so no NEW signal
    reaches its terminal -- and the seat it vacates is immediately available to
    something else, which `lock` deliberately does not do. That is the
    difference and it is the reason both exist: swapping a live evaluation out
    for a demo terminal needs the seat back, while pausing one that is close to
    a fail line does not.

    Nothing is destroyed. The account, its trades, its fee, its balance and its
    tenancy history all stay, and the tenancy it just ended keeps its bar on the
    calendar with `reason` as the exit. Seat it again whenever you like.

    **A position it already has open is unaffected.** `routed_instructions`
    serves decisions already written, keyed on `node_id` -- so a trade in the
    market still takes the master's modifications and still closes with it.
    Dropping those would flatten live positions to change a seating chart.
    """
    if not router.stand_account(conn, account_id, reason):
        return _fail("that account holds no seat")
    safety.audit(conn, actor, "unseat", "account", str(account_id),
                 after={"reason": reason})
    return _ok(account_id=account_id, reason=reason)


def promote(conn: sqlite3.Connection, account_id: int, to_phase: str,
            reason: str = "passed", evidence: str | None = None,
            actor: str = "operator", at_seq: int | None = None,
            login: str | None = None, server: str | None = None) -> dict:
    """Move an account up a level, effective on the trade that earned it.

    `login`/`server` are the NEW broker credentials, because a pass is not the
    same account at a higher level -- the firm issues a fresh one. Ours keeps its
    `account_id`, its seat and its history; only the books underneath it change.
    Optional, since the email announcing the pass and the one carrying the
    credentials do not always arrive together; `account_credentials` sets them
    later.

    A pass is a FIRM decision, not a computed one -- it arrives by email, and
    this is where you record that it did. The account is stood down and re-seated,
    so it re-enters on the ladder rather than starting on the same trade as
    anything promoted alongside it.

    **`at_seq` is the signal the account passed ON, and it is inclusive.** The
    account held its old seat through that trade and traded on it, so the old
    tenancy ends there and the new one is taken from `at_seq + 1` -- it cannot
    trade the level it just left and the level it just entered on one signal.
    Pass it explicitly whenever the pass was caused by a trade you are in the
    middle of processing; `router.current_seq()` is the NEXT signal's number, so
    reading it there stamps the promotion one trade into the future. It did, and
    it put a "Passed to the next level" marker on the trade AFTER the winner
    while the account took one more trade at the level it had already cleared.

    The default is the last signal that has actually happened, which is right for
    the ordinary case: an email arrives between trades.
    """
    row = conn.execute("SELECT phase, balance, starting_balance "
                       "  FROM prop_account WHERE account_id=?",
                       (account_id,)).fetchone()
    if row is None:
        return _fail(f"no account {account_id}")
    # BEFORE `stand_account` below, which would otherwise unseat on the way to a
    # refusal. `factory.record_pass` is the only correct door: it books what the
    # hedge actually paid into the sunk cost and FREEZES A NEW K for the next
    # stage. A phase changed here leaves the hedge sized for a stage the account
    # has already left, which is a wrong number nothing downstream can detect.
    if (refusal := _not_the_factorys(
            conn, account_id,
            "Record its pass with the ▲ button on the Factory tab -- that is "
            "the call that books what the hedge paid and freezes a new K.")):
        return refusal
    if to_phase not in ("eval2", "funded"):
        return _fail("promote to eval2 or funded")

    at_seq = (router.current_seq(conn) - 1) if at_seq is None else int(at_seq)
    router.stand_account(conn, account_id, "promoted", at_seq)
    try:
        result = router.seat_account(conn, account_id, to_phase, at_seq + 1)
    except router.NoPolicy as error:
        return _fail(str(error))
    if not result["seated"]:
        return _fail(result["error"] + " -- the account is now unseated")

    stamp = now()
    conn.execute("""
        INSERT INTO phase_transition (account_id, from_phase, to_phase, reason,
                                      at_seq, at_ts, balance_at, confirmed_by,
                                      evidence_ref)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (account_id, row["phase"], to_phase, reason,
          at_seq if at_seq >= 0 else None, stamp,
          row["balance"], actor, evidence))

    # **A PASS IS A NEW SET OF BOOKS, AND THIS DID NOT SAY SO.**
    #
    # The firm does not hand back the same account at a higher level -- it
    # issues a fresh one, starting at the stage's own balance. This function
    # changed the phase, re-seated the account, and left `balance`, `equity`
    # and the daily window exactly where the PREVIOUS stage ended. So an
    # account promoted after passing at 107,900 read 107,900 at eval2 against
    # a `starting_balance` of 100,000, until whenever the new terminal
    # happened to report.
    #
    # Everything downstream reads those figures. `fleet.headroom` measured the
    # new stage's target and fail line from a balance belonging to the old
    # one; `daily_room` anchored the day on it; and `hedger.start_stage` would
    # freeze K against 17.9 points of fall that do not exist -- the one
    # direction the sizing must never drift in.
    #
    # `factory.advance` has always done this correctly for a factory lineage,
    # and says why in its own comment. These are the same three lines, so the
    # ladder path and the factory path now agree on what a pass IS.
    #
    # `open_a_fresh_day` rather than nulling the rollover date, because it
    # sets `books_opened_at` -- which is what makes `touch_account` FREEZE a
    # snapshot that contradicts freshly stated books until the account
    # trades. Without it the first tick after the promotion is the OLD
    # terminal's and the day is anchored on it: 16 Oct, account 16, a 9.25%
    # critical on a stage that had not placed a trade.
    start = float(row["starting_balance"] or 0.0)
    if start > 0:
        conn.execute("""UPDATE prop_account
                           SET balance=?, equity=?, peak_balance=?,
                               trough_balance=?, max_drawdown_pct=0,
                               activated_at=?, updated_at=?
                         WHERE account_id=?""",
                     (start, start, start, start, stamp, stamp, account_id))
        fleet.open_a_fresh_day(conn, int(account_id), start, stamp=stamp)
    if login or server:
        account_credentials(conn, account_id, login, server, actor)
    # An account that reached its target was LOCKED so the pass could not be
    # traded away (`safety.TARGET_LOCK_REASON`). Recording the pass is what that
    # lock was waiting for, and what comes back is a new set of broker books at
    # a new level -- so the lock is lifted here rather than left for the
    # operator to notice after a day of the fleet quietly running one seat down.
    # Any OTHER lock survives: a fail-line breach or a manual lock is about
    # something else entirely, and clearing it silently would be this function
    # deciding a question it was not asked.
    unlocked = False
    if conn.execute("SELECT routing_lock_reason FROM prop_account WHERE account_id=?",
                    (account_id,)).fetchone()["routing_lock_reason"] \
            == safety.TARGET_LOCK_REASON:
        unlocked = safety.unlock_account(conn, account_id, actor)
    # **THE ALERT IS KEYED BY THE STAGE, AND THIS CLEARED THE UNKEYED NAME.**
    # `check_limits` raises it as `target_reached:<id>:<phase>` so that each
    # level announces its own pass -- and cleared only the CURRENT phase's key.
    # Promoting therefore left the alert of the phase being LEFT raised with
    # nothing able to take it down ever again: the raise site only ever tries
    # the phase the account is on now, and the account is never on that one
    # again. A permanent warn on the page for a target two levels back, which
    # is the "alert you learn to scroll past" this system has paid for once.
    # It also made a FUNDED account read as awaiting a pass it is exempt from.
    # The unsuffixed name is cleared too, for rows written before the suffix.
    safety.clear_alert(conn, f"{safety.TARGET_REACHED}:{account_id}")
    safety.clear_alert(conn, f"{safety.TARGET_REACHED}:{account_id}:{row['phase']}")
    safety.audit(conn, actor, "promote", "account", str(account_id),
                 after={"from": row["phase"], "to": to_phase, "evidence": evidence,
                        "login": login, "unlocked": unlocked})
    return _ok(account_id=account_id, from_phase=row["phase"], to_phase=to_phase,
               login=login, unlocked=unlocked, **result)


def reset_fleet(conn: sqlite3.Connection, *, reseat: bool = False) -> dict:
    """Put every account back where it started: phase, balance, seat.

    Deleting the *trades* is not a reset. The trades are gone but the
    consequences are not -- an account that passed is still in eval2, on an
    eval2 seat, at a balance that came from trades which no longer exist. The
    first version of the rehearsal's `--clear` did exactly that and left a fleet
    that could not be rehearsed again meaningfully, which is the opposite of
    what "clear" says.

    So this walks it back: reopen anything closed, put it in eval1 at the firm's
    own starting balance, and drop every occupancy row.

    **IT DOES NOT SEAT ANYONE, and it used to seat everyone.** Re-seating in
    account order looked tidy -- the ladder opened on the same staircase it did
    the first time -- but a seat is what makes an account receive live orders,
    so the reset was quietly putting five real evaluations back on duty. The
    ordinary reason to press the button is that the fleet is being rebuilt: a
    terminal is being swapped, an account is being taken out, a demo is going in
    where a funded one was. Deciding who trades is the operator's act, and it
    already has three doors (the fleet table's 🪑, `POST /control/accounts/{id}/seat`,
    `fleetctl.py seat`). `reseat=True` is the old behaviour, and the rehearsal
    passes it because a rehearsal with an empty seating chart routes nothing and
    proves nothing.

    `risk_pct` is deliberately NOT reset. It is a setting the operator chose for
    that account, in the same class as the firm's rules and the fleet policy --
    not something the running system produced.
    """
    accounts = conn.execute("""
        SELECT a.account_id, f.eval_start_balance
          FROM prop_account a JOIN firm f USING (firm_id)
         ORDER BY a.account_id
    """).fetchall()

    stamp = now()
    for row in accounts:
        start = row["eval_start_balance"]
        conn.execute("""
            UPDATE prop_account
               SET phase='eval1', status='eval1', closed_at=NULL, close_reason=NULL,
                   balance=?, equity=?, starting_balance=?, peak_balance=?,
                   trough_balance=?, daily_start_balance=?, max_drawdown_pct=0,
                   routing_locked=0, routing_lock_reason=NULL, updated_at=?
             WHERE account_id=?
        """, (start, start, start, start, start, start, stamp, row["account_id"]))
        # The day starts again too. This one got the anchor right and left
        # `day_low_balance` / `day_low_equity` alone, so a fleet reset carried
        # the morning's worst point onto books that had just been zeroed --
        # `factory.daily_room` reads the lows for `worst_lost`, and the firm
        # judges the day on its worst point.
        fleet.open_a_fresh_day(conn, int(row["account_id"]), start, stamp=stamp)

    # Seats are rebuilt rather than edited: `start_step_for` reads the seats
    # that are already claimed, so re-seating on top of stale rows would push
    # every entrant a rung further out than it was.
    conn.execute("DELETE FROM occupancy")
    reseated = []
    for row in accounts if reseat else ():
        try:
            result = router.seat_account(conn, row["account_id"], "eval1")
        except router.NoPolicy:
            # No policy is a legitimate state -- a box that has not run
            # `policy import` yet. The accounts are still reset; they simply
            # hold no seat until there is a seating chart to give them one.
            break
        if result.get("seated"):
            reseated.append((row["account_id"], result["seat_index"], result["start_seq"]))
    return {"accounts": len(accounts), "reseated": reseated, "seated": reseat}


# ---------------------------------------------------------------------------
# the full system reset
# ---------------------------------------------------------------------------

# What has to be typed to mean it. A reset is one request away from wiping the
# record the ROI is measured against, and "are you sure?" is a dialog people
# dismiss.
RESET_CONFIRM = "RESET"

# **Every table in the live database, and what a reset does to it.** The order
# is the order it is safe to empty in -- children before parents, because
# `get_db` turns foreign keys ON and a delete in the wrong order raises rather
# than silently orphaning.
#
#   moving  emptied, always. Trades, routing decisions, telemetry, seats,
#           tenancies, alerts, reconciliations -- everything the system
#           PRODUCED while it ran. This is "the moving part".
#   money   emptied unless `keep_cash`. Card charges and payouts are records of
#           things that happened outside this system, so they are the one bucket
#           where a reset destroys evidence rather than state.
#   fleet   `prop_account`: put back to eval1 at the firm's starting balance and
#           re-seated, or deleted outright under `wipe_accounts`.
#   state   `risk_state`: the loss ladder is zeroed, the KILL SWITCH is not.
#   keep    never touched. Keys, firms, the fleet policy, the terminals and the
#           audit log -- what the system IS and what it was told, rather than
#           what it has done.
#
# A table missing from this list is left alone and reported as `unclassified`;
# `checks/controlcheck.py` asserts the list covers the whole schema, so a table
# added in a later migration fails a check here rather than quietly surviving a
# reset that claims to be full.
RESET_TABLES: tuple[tuple[str, str, str], ...] = (
    ("execution_close", "moving", "how every copied trade ended"),
    ("execution", "moving", "every order this system placed"),
    ("routing_decision", "moving", "who took which signal, and why not"),
    ("signal_event", "moving", "modifications and closes on the master's trades"),
    ("signal", "moving", "the master's trade stream — the live `step` counter"),
    ("occupancy", "moving", "seat tenancies: the ladder and the calendar's rows"),
    ("seat", "moving", "who currently sits where"),
    ("phase_transition", "moving", "recorded passes"),
    ("reconciliation", "moving", "broker-versus-us comparisons"),
    ("alert", "moving", "raised and cleared conditions"),
    ("account_snapshot", "moving", "balance/equity telemetry"),
    # **MOVING, and it has to be.** `dedupe_key` is `signal:{signal_id}` and
    # the ids restart with the record -- so an outbox left standing means the
    # first signal after a reset finds a row already marked `sent`, and the
    # channel EDITS a message about a trade that no longer exists into a
    # description of one that does. The announcements are not the record; the
    # record is `signal`, `execution` and `audit_log`, and this table goes
    # wherever they go.
    ("notification", "moving", "what the channel announced"),
    ("payout_request", "money", "payouts asked for and received"),
    ("cash_flow", "money", "the bankroll: fees out, payouts in"),
    # v25. MONEY, not moving. A hedge account is where the operator's own
    # capital sits, and a reset that says nothing about the money has to leave
    # it exactly as it leaves `cash_flow` -- the funding rows that explain it
    # are in there. Classifying it as `moving` would wipe the registry and
    # strand every one of those rows pointing at an account that no longer
    # exists.
    ("hedge_account", "money", "the accounts the hedges are placed on"),
    ("slave_trades", "moving", "the open-position cache each slave rewrites"),
    ("master_live_trades", "moving", "the master's open positions, as reported"),
    ("active_trades", "moving", "the master's live trade cache"),
    ("pending_orders", "moving", "the master's working orders"),
    ("slave_accounts", "moving", "slave terminal telemetry"),
    ("master_accounts", "moving", "master terminal telemetry"),
    # ---- the funding factory -------------------------------------------
    # MOVING, all of it, and `hedge_ledger` especially: it holds the frozen K and
    # the sunk-cost figure for a lineage. Left standing across a reset, the next
    # lineage would inherit a K sized against fees and premiums that no longer
    # exist anywhere in the record.
    ("hedge_position", "moving", "prop trades and their mirrors"),
    ("hedge_ledger", "moving", "sunk cost and the frozen K per lineage"),
    # MOVING with the pairs it summarises. It is tempting to keep -- it is the
    # only record of what each attempt cost -- but a stage row left standing
    # after a reset points at an `account_id` that `prop_account` has either
    # renumbered or deleted, and the journey would then draw one attempt's
    # stages under another attempt's name. `audit_log` is the record that
    # outlives a reset; this is a reporting table built from rows that do not.
    ("hedge_stage", "moving", "each attempt's stage-by-stage journey"),
    # MOVING for the same reason as `hedge_stage`, and both were missed when
    # they were added (v48, v49) -- the check that every table the schema
    # creates has a place in this plan is exactly what caught them.
    #
    # `factory_recon` is one verdict per day RECOMPUTED from the pair rows:
    # keep it across a reset and the two-week clean streak that gates Phase 1
    # would be counting days whose evidence has been deleted, which is the
    # one thing a readiness gate must not do.
    ("factory_recon", "moving", "the daily ledger reconciliation verdicts"),
    # `hedge_allocation` is the allocator's own snapshots -- reservations
    # against a float, per lineage. Every one of them names an `account_id`
    # and a K that the reset removes.
    ("hedge_allocation", "moving", "what the allocator reserved, per lineage"),
    # v54. All three name an `account_id` the reset removes, like the
    # allocator's snapshots above.
    ("factory_route_state", "moving", "who had the last factory signal"),
    ("factory_missed", "moving", "signals no factory account could take"),
    ("hedge_restrike", "moving", "every dynamic-K re-strike"),
    # Same dedupe argument as `notification`: keys are `HEDGE_PLACED:{ticket}` and
    # tickets restart with the record, so rows left behind would make the first
    # event after a reset look like one already applied -- and the hedge for it
    # would never be placed.
    ("factory_event", "moving", "what the hedge agents reported"),
    ("factory_friction", "moving", "the measured lambda and trades-per-stage"),
    ("factory_heartbeat", "moving", "hedge agent telemetry"),
    # v24. Telemetry, so it goes where the rest of the telemetry goes. It is
    # also the only history of the hedge account's equity, so a reset throws
    # away the one curve the Factory tab draws -- which is correct: a reset
    # says this record is not the one we are keeping.
    ("agent_equity", "moving", "each agent's account balance over time"),
    ("prop_account", "fleet", "the evaluations you bought"),
    ("risk_state", "state", "the loss ladder and the kill switch"),
    ("node", "keep", "the terminals and which account each one trades"),
    ("firm", "keep", "the firms' rules"),
    ("firm_profile", "keep", "the products you judged in Firm Lab"),
    ("fleet_policy", "keep", "seats, ladder rungs and duty cycles"),
    ("factory_policy", "keep", "hedge ratio, cost model and the factory knobs"),
    # Kept for the same reason `cash_flow` is. The feed rows are one command away
    # from being re-fetched, but the 🔕 flags on them are the operator's own
    # judgement about which releases do not matter here, and nothing outside this
    # box remembers those. Under this reset's own rule -- what it was TOLD stays,
    # what it MADE goes -- a calendar it was told is not in scope.
    ("news_event", "keep", "the economic calendar and your muted events"),
    ("audit_log", "keep", "who did what, including this reset"),
    ("meta", "keep", "schema bookkeeping"),
)

# SQLite's own AUTOINCREMENT counters. Not part of the schema anyone wrote, and
# the reason ids carry on from 895 after a "reset to initial state".
RESET_INTERNAL = ("sqlite_sequence",)


def _reset_disposition(keep_cash: bool, wipe_accounts: bool) -> dict[str, str]:
    """What actually happens to each table under these options."""
    plan = {}
    for table, bucket, _ in RESET_TABLES:
        if bucket == "money":
            plan[table] = "clear" if not keep_cash else "keep"
        elif bucket == "moving":
            plan[table] = "clear"
        elif bucket == "fleet":
            plan[table] = "delete" if wipe_accounts else "reset"
        else:
            plan[table] = bucket if bucket == "keep" else "reset"
    return plan


def _table_count(conn: sqlite3.Connection, table: str) -> int:
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    except sqlite3.OperationalError:
        return 0                      # a table this build has not created yet


def system_reset_preview(conn: sqlite3.Connection, *, keep_cash: bool = True,
                         wipe_accounts: bool = False) -> dict:
    """Exactly what a reset would destroy, with row counts. Changes nothing.

    The page shows this before the button does anything, because "reset the
    system" means different things to the person pressing it and to the schema,
    and the gap between those two is where a real trading record dies.
    """
    plan = _reset_disposition(keep_cash, wipe_accounts)
    known = {t for t, _, _ in RESET_TABLES} | set(RESET_INTERNAL)
    present = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}

    clears, keeps = [], []
    for table, bucket, why in RESET_TABLES:
        entry = {"table": table, "rows": _table_count(conn, table),
                 "why": why, "bucket": bucket, "action": plan[table]}
        (keeps if plan[table] == "keep" else clears).append(entry)

    book = fleet.bankroll(conn)
    return _ok(confirm_with=RESET_CONFIRM,
               clears=clears, keeps=keeps,
               rows_affected=sum(c["rows"] for c in clears),
               accounts=_table_count(conn, "prop_account"),
               signals=_table_count(conn, "signal"),
               money={"fees_paid": book["fees_paid"], "received": book["received"],
                      "kept": keep_cash},
               unclassified=sorted(present - known))


def system_reset(conn: sqlite3.Connection, *, confirm: str | None = None,
                 keep_cash: bool = True, wipe_accounts: bool = False,
                 reseat: bool = False, actor: str = "operator") -> dict:
    """Put the whole live system back to the state it was in before it ran.

    **What this is not.** The rehearsal's own reset takes back exactly the rows
    tagged `rehearsal` and leaves real trading history standing -- that is a
    surgical undo of a test. This is the other thing: it empties the record
    itself. Everything the system PRODUCED goes; everything it WAS TOLD stays.
    Keys, firms, the fleet policy, the terminals and their bindings, and the
    audit log all survive, so the fleet comes back up on the same seats and the
    same rules with nothing behind it.

    **`keep_cash` defaults to TRUE, and it used to default to false.** The
    dialog around it always said the right thing -- *"fees and payouts happened
    outside this system"* -- while the checkbox under that sentence started
    unticked, so the ordinary press of the button destroyed the ledger. A
    deposit is capital the operator typed in; an eval fee is a charge on a card
    that a reset here cannot un-charge. Neither is something this system
    *produced*, so under this function's own stated rule -- what it was told
    stays, what it made goes -- neither was ever in scope. Measured: one press
    took $3,500 of deposits and $2,836.24 of fees against five live
    evaluations, recoverable only because the audit entry below records the
    counts and a file copy happened to be four minutes old.

    Clearing the ledger is still available, and `wipe_accounts` still requires
    it -- deleting the accounts takes their fees with them either way. It is
    now a thing you ask for rather than a thing you forget to prevent.

    Three deliberate refusals to be tidy:

    - **The kill switch is not cleared.** A halt is a decision an operator made
      about the world, not machinery this reset owns; `db.set_halt` exists
      precisely because a halt that clears itself is worse than no halt. The
      loss ladder underneath it *is* zeroed, because that is a count of trades
      that no longer exist.
    - **The audit log survives, and the reset writes itself into it** with the
      row counts it destroyed. A wipe that also wipes the record of the wipe is
      indistinguishable from data loss.
    - **Nothing routes until every terminal reconciles again.** The boot guard
      reads `reconciliation` rows, and they have just gone -- so the fleet has
      to re-prove itself against the broker before it is trusted with a signal.
      That is the correct posture after the record has been emptied.
    - **Nobody is seated.** The accounts come back at eval1 holding no seat, so
      the fleet routes to nothing until the operator seats it. `reseat=True`
      restores the old behaviour; see `reset_fleet` for why it is not the
      default.
    """
    if (confirm or "").strip().upper() != RESET_CONFIRM:
        return _fail(f"type {RESET_CONFIRM} to confirm -- this empties the live record",
                     confirm_with=RESET_CONFIRM)
    if wipe_accounts and keep_cash:
        # cash_flow and payout_request both point at prop_account. Keeping the
        # ledger while deleting what it refers to is a foreign key error at
        # best and an unreadable bankroll at worst.
        return _fail("deleting the accounts takes their fees and payouts with them -- "
                     "either keep the accounts, or let the cash ledger go too")

    before = system_reset_preview(conn, keep_cash=keep_cash, wipe_accounts=wipe_accounts)
    plan = _reset_disposition(keep_cash, wipe_accounts)

    # THE BROKER IS NOT RESET BY THIS BUTTON, and pretending otherwise is what
    # produced four permanent drift alerts on the live fleet. Emptying the trade
    # record puts our expected balance back to the starting figure while the
    # terminals go on holding the profit those trades actually made -- a gap no
    # later sync can close, on an alert with no way to say "known". So the last
    # thing the brokers told us is read HERE, before `reconciliation` is
    # deleted, and becomes each account's baseline once the wipe is done.
    last_seen = {}
    if not wipe_accounts:
        last_seen = {r["account_id"]: r["broker_balance"] for r in conn.execute("""
            SELECT account_id, broker_balance FROM reconciliation
             WHERE broker_balance IS NOT NULL
             GROUP BY account_id HAVING at_ts = MAX(at_ts)
        """)}

    emptied: dict[str, int] = {}
    for table, bucket, _ in RESET_TABLES:
        if plan[table] != "clear":
            continue
        try:
            emptied[table] = conn.execute(f"DELETE FROM {table}").rowcount
        except sqlite3.OperationalError:
            continue                  # not created on this build; nothing to empty

    if wipe_accounts:
        # A node outlives the account it was trading -- the terminal is still
        # there and still syncing -- so it is unbound rather than deleted.
        conn.execute("UPDATE node SET account_id=NULL")
        emptied["prop_account"] = conn.execute("DELETE FROM prop_account").rowcount
        reset = {"accounts": 0, "reseated": []}
    else:
        reset = reset_fleet(conn, reseat=reseat)

    # Now that `starting_balance` is back at the firm's figure, the gap to what
    # the broker last reported IS the record we just destroyed. Recorded rather
    # than left to alert forever. Zeroed where we have no broker figure at all,
    # since a stale baseline against an empty record is worse than none.
    rebaselined = {}
    for row in conn.execute("SELECT account_id, starting_balance FROM prop_account"):
        gap = round(float(last_seen.get(row["account_id"], row["starting_balance"]))
                    - float(row["starting_balance"]), 2)
        conn.execute("UPDATE prop_account SET recon_baseline=? WHERE account_id=?",
                     (gap, row["account_id"]))
        if gap:
            rebaselined[row["account_id"]] = gap

    # The loss ladder counted trades that no longer exist. The halt does not.
    conn.execute("UPDATE risk_state SET consecutive_losses=0, updated_at=? WHERE id=1",
                 (now(),))
    halted = conn.execute("SELECT is_halted, halt_reason FROM risk_state "
                          "WHERE id=1").fetchone()

    # AUTOINCREMENT counters, so ids start at 1 again rather than carrying on
    # from the run that was just deleted. Only for tables actually emptied --
    # `prop_account` keeps its counter when its rows survive.
    for table in emptied:
        conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))

    safety.audit(conn, actor, "system_reset", "system", None,
                 before={"rows": {c["table"]: c["rows"] for c in before["clears"]
                                  if c["rows"]},
                         "fees_paid": before["money"]["fees_paid"],
                         "received": before["money"]["received"]},
                 after={"kept_cash": keep_cash, "wiped_accounts": wipe_accounts,
                        "accounts_reset": reset["accounts"],
                        "reseated": len(reset["reseated"]), "seated": reseat,
                        "rebaselined": rebaselined})
    return _ok(emptied={k: v for k, v in emptied.items() if v},
               rows_deleted=sum(emptied.values()),
               accounts_reset=reset["accounts"],
               rebaselined=rebaselined,
               accounts_wiped=wipe_accounts,
               reseated=[{"account_id": a, "seat": s, "start_seq": q}
                         for a, s, q in reset["reseated"]],
               seated=reseat,
               kept=[k["table"] for k in before["keeps"]],
               still_halted=bool(halted["is_halted"]) if halted else False,
               halt_reason=halted["halt_reason"] if halted else None,
               note="every terminal must reconcile again before anything is routed to it")


# ---------------------------------------------------------------------------
# the trade record
# ---------------------------------------------------------------------------

# MT5's order types, as the terminal reports them. Here rather than in the page
# because the CLI prints them too, and two spellings of "SELL STOP" is how a
# record stops being greppable.
ORDER_TYPES = {0: "BUY", 1: "SELL", 2: "BUY LIMIT", 3: "SELL LIMIT",
               4: "BUY STOP", 5: "SELL STOP", 6: "BUY STOP LIMIT",
               7: "SELL STOP LIMIT"}

# How many signals one page of the record may carry. A page is a screen, and a
# screen of master trades pulls every account's decision and execution with it.
TRADES_PAGE_MAX = 500


def _rows(cursor) -> list[dict]:
    return [dict(row) for row in cursor]


#: **A TRADE PLACED TO TICK OFF A TRADING DAY, NOT TO MAKE MONEY.** Every
#: firm here requires a minimum number of distinct trading days before a phase
#: can be claimed, so an account sitting on its target still has to put
#: something in the market on the remaining days. The way that is done is
#: `prop_account.risk_pct` turned down to 0.001 -- far below anything that can
#: fill, so the slave sizes to the broker's minimum lot and the day is counted
#: for a couple of dollars of spread. See `risk-pct-near-zero-is-deliberate`.
#:
#: These trades then sit in the record looking exactly like real ones and drag
#: the win rate, the average R and the trade count with them, which is the
#: question this constant exists to answer: a routed risk at or under 0.01% of
#: balance cannot be a sized position. The real settings on this fleet are
#: 0.95-1.0%, two orders of magnitude above the line, and the day-counters are
#: 0.001% -- a factor of ten below it. Nothing lands in between by accident.
#:
#: It is measured on what was ROUTED (`routing_decision.computed_risk_pct`)
#: rather than on the account's setting today, because the setting is turned
#: back up the moment the days are ticked off and the trade stays in the
#: record for ever. The decision carries what was true when it was made.
DAY_COUNT_RISK_PCT = 0.01


def trade_history(conn: sqlite3.Connection, *, limit: int = 50, offset: int = 0,
                  account_id: int | None = None, symbol: str | None = None,
                  status: str | None = None) -> dict:
    """The master's trades, each with what every seated account did about it.

    **One master trade is one row, and the fleet's answer to it hangs off that
    row.** The copier's tables are shaped the other way round -- `execution` is
    per terminal, `routing_decision` is per (signal x account) -- so reading
    "what happened to the trade I placed at 14:32" meant three queries and a
    join done by eye. That is the question an operator actually asks, and the
    reason a trade that was copied and won could sit on the calendar as a skip
    for a day without anyone noticing.

    Three joins carry the whole thing, and each is load-bearing:

    - `routing_decision` on `signal_id` -- every seated account's verdict,
      skips included. An account that was resting is part of the record of that
      trade, not an absence from it.
    - `execution` on `(account_id, master_ticket)` -- **the only thing joining a
      decision to its outcome.** Miss it and a copied winner reads as a skip.
    - `execution_close` on `execution_id` -- the money, and whether it was
      `reported` by the terminal or `inferred` from a position that stopped
      appearing. An inferred close carries no commission and no swap, so the
      page says which it is rather than presenting a guess as a measurement.

    `signal_event` rides along as the trade's own timeline: every SL/TP move and
    the close, in the order the master issued them.
    """
    limit = max(1, min(int(limit), TRADES_PAGE_MAX))
    offset = max(0, int(offset))

    where, params = [], []
    if symbol:
        where.append("s.symbol = ?")
        params.append(symbol)
    if status:
        where.append("s.status = ?")
        params.append(status)
    if account_id is not None:
        # "trades this account was part of" -- which includes the ones it sat
        # out. Filtering to `decision='copy'` would hide exactly the rows that
        # answer "why is this account not making money".
        where.append("EXISTS (SELECT 1 FROM routing_decision d "
                     "WHERE d.signal_id = s.signal_id AND d.account_id = ?)")
        params.append(int(account_id))
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(f"SELECT COUNT(*) FROM signal s{clause}", params).fetchone()[0]
    signals = _rows(conn.execute(
        f"SELECT * FROM signal s{clause} ORDER BY s.signal_id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset]))

    by_id = {}
    for signal in signals:
        signal["side"] = ORDER_TYPES.get(signal["order_type"], str(signal["order_type"]))
        signal["legs"] = []
        signal["events"] = []
        signal["totals"] = {"copied": 0, "skipped": 0, "executed": 0, "open": 0,
                            "closed": 0, "net_pnl": 0.0, "floating": 0.0,
                            "delivered": 0, "pulled": 0,
                            # What the accounts that took this trade are worth,
                            # and the P&L as a share of it. See `_share_of_base`.
                            "base": 0.0, "net_pct": None,
                            "float_base": 0.0, "floating_pct": None,
                            # How many of the legs below were sized to tick off
                            # a trading day rather than to trade. See
                            # DAY_COUNT_RISK_PCT. Counted per signal as well as
                            # per leg so the TABLE can mark the row without the
                            # reader having to open it: a master trade every
                            # account day-counted is not a result, and reading
                            # it as one is how a -0.17R row gets taken for a
                            # strategy that is losing.
                            "day_count": 0}
        by_id[signal["signal_id"]] = signal

    if by_id:
        marks = ",".join("?" * len(by_id))
        ids = list(by_id)
        # **THE DENOMINATOR COUNTS AN ACCOUNT ONCE, NOT A LEG ONCE.** One
        # account can hold two legs of one master trade -- that is what the
        # master placing two orders looks like from here, and it happened live
        # on 2026-08-26 -- so summing `starting_balance` per leg would double
        # the capital and halve the percentage. Sets, keyed by signal.
        bases: dict[int, dict[str, set]] = {
            sid: {"closed": set(), "open": set()} for sid in by_id}
        account_base: dict[int, float] = {}

        # Orders placed for this signal and pulled before they ever filled.
        # Excluded from the legs above -- they are not entries and must not be
        # counted, drawn or measured as trades -- but counted HERE, because
        # placing an order the market never came back to is a real thing that
        # happened and the operator should not have to read a log to learn it.
        for row in conn.execute(f"""
            SELECT s.signal_id, COUNT(*) AS n
              FROM signal s JOIN execution e ON e.master_ticket = s.master_ticket
             WHERE s.signal_id IN ({marks}) AND e.status = 'cancelled'
             GROUP BY s.signal_id
        """, ids):
            by_id[row["signal_id"]]["totals"]["pulled"] = int(row["n"])
        for leg in _rows(conn.execute(f"""
            SELECT d.decision_id, d.signal_id, d.account_id, d.node_id, d.decision,
                   d.reason, d.phase, d.seat_index, d.rotation_offset,
                   d.computed_volume, d.computed_risk_pct, d.tp_override,
                   d.policy_id, d.decided_at, d.delivered_at,
                   a.label, a.broker_login, a.phase AS account_phase,
                   a.starting_balance,
                   e.execution_id, e.slave_id, e.slave_ticket, e.order_type AS exec_type,
                   e.volume AS exec_volume, e.open_price AS exec_price,
                   e.sl AS exec_sl, e.tp AS exec_tp, e.risk_amount,
                   e.opened_at, e.status AS exec_status, e.last_profit,
                   e.last_seen_at, e.missing_since,
                   c.closed_at, c.close_price, c.gross_pnl, c.commission, c.swap,
                   c.net_pnl, c.r_multiple, c.close_reason, c.close_source
              FROM routing_decision d
              JOIN signal s USING (signal_id)
              LEFT JOIN prop_account a ON a.account_id = d.account_id
              LEFT JOIN execution e ON e.account_id = d.account_id
                                   AND e.master_ticket = s.master_ticket
                                   -- Not a trade: see the note on `cancelled`
                                   -- in schema V14. It shares the master ticket
                                   -- with the entry that really happened.
                                   AND e.status <> 'cancelled'
              LEFT JOIN execution_close c USING (execution_id)
             WHERE d.signal_id IN ({marks})
             ORDER BY d.signal_id DESC, d.account_id
        """, ids)):
            signal = by_id[leg["signal_id"]]
            leg["exec_side"] = (ORDER_TYPES.get(leg["exec_type"])
                                if leg["exec_type"] is not None else None)
            totals = signal["totals"]
            leg["day_count"] = bool(
                leg["decision"] == "copy"
                and leg["computed_risk_pct"] is not None
                and leg["computed_risk_pct"] <= DAY_COUNT_RISK_PCT)
            totals["copied" if leg["decision"] == "copy" else "skipped"] += 1
            if leg["day_count"]:
                totals["day_count"] += 1
            if leg["delivered_at"]:
                totals["delivered"] += 1
            if leg["starting_balance"]:
                account_base[leg["account_id"]] = float(leg["starting_balance"])
            if leg["execution_id"]:
                totals["executed"] += 1
                if leg["closed_at"]:
                    totals["closed"] += 1
                    totals["net_pnl"] += leg["net_pnl"] or 0.0
                    bases[leg["signal_id"]]["closed"].add(leg["account_id"])
                elif leg["exec_status"] == "open":
                    totals["open"] += 1
                    bases[leg["signal_id"]]["open"].add(leg["account_id"])
                    # An open position's P&L floats. It is kept apart from the
                    # realised total on purpose: adding them gives a number that
                    # moves on every tick and cannot be reconciled against
                    # anything the broker will ever pay.
                    totals["floating"] += leg["last_profit"] or 0.0
            signal["legs"].append(leg)

        # A TRADE'S RESULT IN DOLLARS SAYS NOTHING ABOUT ITS SIZE. -$3,776 is a
        # rout on one $100k evaluation and a scratch across five of them, and
        # the trade log had no column that could tell the two apart. The share
        # is against the capital the accounts that ACTUALLY TOOK IT are worth,
        # so a trade four accounts copied is measured against four accounts.
        #
        # Realised and floating keep separate denominators for the same reason
        # they keep separate totals: adding them gives a number that moves on
        # every tick and reconciles against nothing the broker will ever pay.
        for signal_id, seen in bases.items():
            totals = by_id[signal_id]["totals"]
            for key, base_field, pnl_field, pct_field in (
                    ("closed", "base", "net_pnl", "net_pct"),
                    ("open", "float_base", "floating", "floating_pct")):
                base_total = sum(account_base.get(a, 0.0) for a in seen[key])
                totals[base_field] = round(base_total, 2)
                if base_total:
                    totals[pct_field] = round(
                        totals[pnl_field] / base_total * 100.0, 3)

        # The trade's own timeline. `signal_event` predates `signal_id` and older
        # rows carry only the ticket, so both are looked up -- and a ticket can
        # legitimately be reused after a close, so a ticket-only event goes to
        # the newest signal that wore it rather than to all of them.
        tickets = [s["master_ticket"] for s in signals if s["master_ticket"]]
        by_ticket: dict[int, dict] = {}
        for signal in signals:                       # newest first
            by_ticket.setdefault(signal["master_ticket"], signal)
        ticket_marks = ",".join("?" * len(tickets)) or "NULL"
        for event in _rows(conn.execute(f"""
            SELECT * FROM signal_event
             WHERE signal_id IN ({marks}) OR master_ticket IN ({ticket_marks})
             ORDER BY at_ts, event_id
        """, [*ids, *tickets])):
            target = by_id.get(event["signal_id"]) or by_ticket.get(event["master_ticket"])
            if target is not None:
                target["events"].append(event)

    # NOT an f-string: `{day_count_risk}` is substituted by `.format` below,
    # together with `{clause}`, so the threshold is written once in
    # DAY_COUNT_RISK_PCT instead of being inlined here as a literal that can
    # drift from the per-leg test above it.
    stats = dict(conn.execute("""
        SELECT COUNT(*)                                             AS decisions,
               SUM(d.decision = 'copy')                             AS copied,
               SUM(d.decision = 'skip')                             AS skipped,
               SUM(e.execution_id IS NOT NULL)                      AS executed,
               SUM(e.status = 'open')                               AS still_open,
               SUM(c.net_pnl)                                       AS net_pnl,
               SUM(c.gross_pnl)                                     AS gross_pnl,
               SUM(c.commission)                                    AS commission,
               SUM(c.swap)                                          AS swap,
               AVG(c.r_multiple)                                    AS avg_r,
               SUM(CASE WHEN c.net_pnl > 0  THEN 1 ELSE 0 END)      AS winners,
               SUM(CASE WHEN c.net_pnl <= 0 THEN 1 ELSE 0 END)      AS losers,
               SUM(CASE WHEN c.close_source = 'inferred' THEN 1 ELSE 0 END) AS inferred,
               -- **WHAT THE WINNERS AND THE LOSERS ARE EACH WORTH.** A win
               -- rate on its own decides nothing: 22% is a working system if
               -- the winners are four times the losers and a dead one if they
               -- are not, and the page carried the rate with no way to tell
               -- which. These two sums are what the ratio is built from, kept
               -- separate so the card can show the average of each as well.
               SUM(CASE WHEN c.net_pnl > 0  THEN c.net_pnl ELSE 0 END) AS gross_win,
               SUM(CASE WHEN c.net_pnl <= 0 THEN c.net_pnl ELSE 0 END) AS gross_loss,
               -- Trades placed to tick off a trading day. See
               -- DAY_COUNT_RISK_PCT: minimum-lot orders on a near-zero risk
               -- setting, which are in every figure above and belong to none
               -- of them.
               SUM(CASE WHEN d.decision = 'copy'
                         AND d.computed_risk_pct IS NOT NULL
                         AND d.computed_risk_pct <= {day_count_risk}
                        THEN 1 ELSE 0 END)                           AS day_count,
               SUM(CASE WHEN d.computed_risk_pct IS NOT NULL
                         AND d.computed_risk_pct <= {day_count_risk}
                        THEN c.net_pnl ELSE 0 END)                   AS day_count_pnl
          FROM signal s
          JOIN routing_decision d ON d.signal_id = s.signal_id
          LEFT JOIN execution e ON e.account_id = d.account_id
                               AND e.master_ticket = s.master_ticket
                               AND e.status <> 'cancelled'
          LEFT JOIN execution_close c USING (execution_id)
        {clause}
    """.format(clause=clause, day_count_risk=DAY_COUNT_RISK_PCT), params).fetchone())

    # **A RATE AND A RATIO ARE TWO HALVES OF ONE QUESTION.** `profit_factor` is
    # what the winners are worth against what the losers cost, so 22% winners
    # and a factor over 1 is a system that works and 22% with a factor under 1
    # is one that does not -- and the card could not say which. None rather
    # than infinity when nothing has lost yet: a number the arithmetic cannot
    # produce is not a result to display.
    won, lost = stats.get("gross_win") or 0.0, stats.get("gross_loss") or 0.0
    stats["avg_win"] = round(won / stats["winners"], 2) if stats.get("winners") else None
    stats["avg_loss"] = round(lost / stats["losers"], 2) if stats.get("losers") else None
    stats["profit_factor"] = round(won / abs(lost), 2) if lost else None

    # **THE HEADLINE P&L HAD NO SCALE.** -$5,836 is a rounding error on a
    # twenty-account fleet and a third of a month's allowance on this one, and
    # the card said only the dollars. The denominator is the capital of the
    # accounts that actually PUT SOME AT RISK under this filter -- distinct, and
    # from `starting_balance` rather than the live balance, so the percentage
    # measures the same base all day instead of shrinking as the fleet loses.
    #
    # **IT IS SCOPED EXACTLY AS `net_pnl` ABOVE IT IS, and that is the only
    # property that matters.** Note what the account filter actually does: it
    # narrows the SIGNALS to the ones that account was part of, and the stats
    # then span every account that traded them -- so the numerator is not one
    # account's P&L either. A denominator scoped any differently from its
    # numerator produces a percentage of nothing in particular, which is worse
    # than no percentage at all.
    stats["capital_base"] = round(conn.execute(f"""
        SELECT COALESCE(SUM(a.starting_balance), 0)
          FROM prop_account a
         WHERE a.account_id IN (
               SELECT DISTINCT d.account_id
                 FROM signal s
                 JOIN routing_decision d ON d.signal_id = s.signal_id
                 JOIN execution e ON e.account_id = d.account_id
                                 AND e.master_ticket = s.master_ticket
                                 AND e.status <> 'cancelled'
               {clause})
    """, params).fetchone()[0] or 0.0, 2)
    stats["net_pct"] = (round(stats["net_pnl"] / stats["capital_base"] * 100.0, 3)
                        if stats["capital_base"] and stats["net_pnl"] is not None
                        else None)

    # **THE CARD AND THE FLEET BALANCE DESCRIBED ONE FLEET AND DID NOT AGREE.**
    # `net_pnl` is what the TRADE RECORD says; Fleet Balance is what the brokers
    # say. Money that left an account without leaving a row sits in the gap
    # between them -- on this fleet, $128.25 of entry-leg commission the slave EA
    # never read -- and the page showed both figures with nothing saying why they
    # differed by it. A reader doing the obvious subtraction lands on a number the
    # page cannot explain, which is how you learn not to trust either one.
    #
    # `recon_baseline` is exactly that gap, already measured and accepted, so the
    # reconciled figure is one addition away and it ties to Fleet Balance to the
    # cent. It is reported ALONGSIDE `net_pnl` rather than folded into it: the
    # record figure is what every other caller means by net P&L, and silently
    # redefining it would make this the second number on the page that is not
    # what it says.
    #
    # **Scoped over the same distinct accounts as `capital_base`**, which is the
    # precedent directly above and the only one that keeps a numerator and its
    # denominator talking about the same set. A symbol or status filter is the
    # case that breaks it -- the baseline is a lifetime, whole-account figure and
    # cannot be attributed to one symbol's trades -- so it is omitted there
    # rather than apportioned by a guess.
    sliced = symbol is not None or status is not None
    stats["unrecorded"] = 0.0 if sliced else round(conn.execute(f"""
        SELECT COALESCE(SUM(a.recon_baseline), 0)
          FROM prop_account a
         WHERE a.account_id IN (
               SELECT DISTINCT d.account_id
                 FROM signal s
                 JOIN routing_decision d ON d.signal_id = s.signal_id
                 JOIN execution e ON e.account_id = d.account_id
                                 AND e.master_ticket = s.master_ticket
                                 AND e.status <> 'cancelled'
               {clause})
    """, params).fetchone()[0] or 0.0, 2)
    stats["net_reconciled"] = (
        None if stats["net_pnl"] is None
        else round(stats["net_pnl"] + stats["unrecorded"], 2))
    stats["net_reconciled_pct"] = (
        round(stats["net_reconciled"] / stats["capital_base"] * 100.0, 3)
        if stats["capital_base"] and stats["net_reconciled"] is not None else None)

    # **An execution that matches no signal is the failure this view exists to
    # make visible.** It means the copier opened a position it cannot attribute
    # to a master trade -- a lost mapping, or a `master_ticket` still sitting at
    # 0 -- and on the calendar that account draws a skip on a trade it took.
    orphans = _rows(conn.execute("""
        SELECT e.execution_id, e.slave_id, e.account_id, e.master_ticket,
               e.slave_ticket, e.symbol, e.order_type, e.volume, e.open_price,
               e.opened_at, e.status
          FROM execution e
         WHERE e.status <> 'cancelled'
           AND NOT EXISTS (SELECT 1 FROM signal s
                            WHERE s.master_ticket = e.master_ticket
                              AND s.master_ticket IS NOT NULL)
         ORDER BY e.execution_id DESC LIMIT 25
    """))
    for orphan in orphans:
        orphan["side"] = ORDER_TYPES.get(orphan["order_type"], str(orphan["order_type"]))

    return _ok(trades=signals, total=total, limit=limit, offset=offset,
               stats=stats, orphans=orphans,
               symbols=[r[0] for r in conn.execute(
                   "SELECT DISTINCT symbol FROM signal ORDER BY symbol")],
               accounts=_rows(conn.execute(
                   "SELECT account_id, label, broker_login FROM prop_account "
                   "ORDER BY account_id")))


def overlap(conn: sqlite3.Connection) -> dict:
    """The number the whole architecture exists to hold down.

    Copy-all measures ~23% in the simulator; the Revolving Door ~10%. A rise
    means the fleet is collapsing into one account regardless of how many
    accounts are open.
    """
    stats = router.overlap(conn)
    reasons = conn.execute(
        "SELECT decision, reason, COUNT(*) AS n FROM routing_decision "
        "GROUP BY decision, reason ORDER BY n DESC").fetchall()
    return {**stats, "verdicts": [dict(r) for r in reasons]}


# ---------------------------------------------------------------------------
# safety
# ---------------------------------------------------------------------------

def alerts(conn: sqlite3.Connection, severity: str | None = None) -> list[dict]:
    return safety.open_alerts(conn, severity)


def alert_clear(conn: sqlite3.Connection, dedupe_key: str,
                actor: str = "operator") -> dict:
    """Dismiss one open alert.

    **DISMISSING IS NOT SUPPRESSING, and that is what makes it safe to put a
    button on.** `safety.raise_alert` dedupes only against rows with no
    `cleared_at`, so a condition that is STILL TRUE raises a fresh row on its
    next check -- seconds, for anything the agents watch. Clearing a live
    breach buys silence until the next poll and nothing else; there is no way
    for this door to hide a running problem.

    What it does fix is the other half of the table. `routing_skipped`,
    `routing_capped`, `signal_uncopied` and their kind describe a MOMENT -- a
    signal that was not copied at 08:17 on the 17th -- rather than a condition,
    so nothing will ever clear them on their own. Five of those from the 12th
    and 13th were still sitting on top of the one raised today, which is how a
    real alert gets missed.

    Refuses an unknown or already-cleared key rather than reporting a silent
    success, because "it is gone" and "it was never there" are different
    answers and the caller is a person clicking a button.
    """
    key = (dedupe_key or "").strip()
    if not key:
        return _fail("no alert key given")
    row = conn.execute(
        "SELECT alert_id, kind, severity, raised_at, seen_count FROM alert "
        "WHERE dedupe_key=? AND cleared_at IS NULL", (key,)).fetchone()
    if row is None:
        return _fail(f"no open alert with key {key!r} -- it may have cleared "
                     "itself already; reload the page")
    safety.clear_alert(conn, key)
    safety.audit(conn, actor, "alert_clear", "alert", str(row["alert_id"]),
                 before={"kind": row["kind"], "severity": row["severity"],
                         "dedupe_key": key, "raised_at": row["raised_at"],
                         "seen_count": row["seen_count"]})
    return _ok(cleared=1, kind=row["kind"], severity=row["severity"],
               dedupe_key=key)


def alert_clear_all(conn: sqlite3.Connection, actor: str = "operator",
                    severity: str | None = None) -> dict:
    """Dismiss every open alert, or every one of a given severity.

    **CLEARED ONE KEY AT A TIME, never with a single UPDATE.** Clearing is
    also a message: `safety.clear_alert` posts the resolution line under the
    original and calls `notify.stop_escalating`, so a bulk UPDATE would leave
    the channel escalating conditions the table says are finished. This is the
    same reason `account_close` does it the slow way.

    The whole list is written into the audit entry, not just the count -- the
    one question afterwards is "what did I just dismiss", and a number cannot
    answer it.
    """
    query = ("SELECT alert_id, kind, severity, dedupe_key, raised_at "
             "FROM alert WHERE cleared_at IS NULL")
    params: list = []
    if severity:
        query += " AND severity=?"
        params.append(severity)
    rows = conn.execute(query + " ORDER BY alert_id", params).fetchall()
    for row in rows:
        safety.clear_alert(conn, row["dedupe_key"])
    if rows:
        safety.audit(
            conn, actor, "alert_clear_all", "alert", None,
            before={"cleared": [dict(r) for r in rows]},
            after={"count": len(rows), "severity": severity or "all"})
    return _ok(cleared=len(rows),
               kinds=sorted({str(r["kind"]) for r in rows}),
               critical=len([r for r in rows if r["severity"] == "critical"]))


def reconciliations(conn: sqlite3.Connection, account_id: int | None = None,
                    limit: int = 20) -> list[dict]:
    query, params = "SELECT * FROM reconciliation", []
    if account_id:
        query += " WHERE account_id = ?"
        params.append(account_id)
    query += " ORDER BY recon_id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(query, params).fetchall()]


def lock(conn: sqlite3.Connection, account_id: int, reason: str,
         actor: str = "operator") -> dict:
    safety.lock_account(conn, account_id, reason, actor)
    return _ok(account_id=account_id, reason=reason)


def unlock(conn: sqlite3.Connection, account_id: int, actor: str = "operator") -> dict:
    return _ok(account_id=account_id, was_locked=safety.unlock_account(conn, account_id, actor))


#: Distinct actions are shown as a filter, so the list has to be bounded:
#: an unbounded DISTINCT over a table that grows for the life of the fleet
#: is a dropdown nobody can use and a query nobody notices getting slow.
AUDIT_FACET_LIMIT = 60


def audit_log(conn: sqlite3.Connection, limit: int = 50, *,
              offset: int = 0, actor: str | None = None,
              action: str | None = None, subject_id: str | None = None,
              subject_type: str | None = None, q: str | None = None) -> dict:
    """The record of who did what, filtered and paged.

    **THIS IS THE ONLY RECORD THAT OUTLIVES A `system_reset`**, and until
    now the only way to read one was `fleetctl audit` over SSH -- at the
    moment you are least able to open a terminal. `safety.audit` is the
    chokepoint every consequential operation passes through, so the rows
    are complete; what was missing was the reading.

    It returns a dict rather than a bare list because the page needs
    three things the list cannot carry: the total behind the page, so
    "showing 1-50" can say of how many; and the distinct actors and
    actions, so the filters offer what is actually IN the log rather
    than a hardcoded vocabulary that drifts the moment an operation is
    added.

    `q` searches the before/after JSON as well as the subject, because
    the question is usually "what happened to account 2" and the id
    appears in several shapes.
    """
    where, args = [], []
    if actor:
        where.append("actor = ?")
        args.append(str(actor))
    if action:
        where.append("action = ?")
        args.append(str(action))
    if subject_type:
        where.append("subject_type = ?")
        args.append(str(subject_type))
    if subject_id:
        where.append("subject_id = ?")
        args.append(str(subject_id))
    if q:
        like = f"%{q}%"
        where.append("(subject_id LIKE ? OR action LIKE ? OR actor LIKE ?"
                     " OR COALESCE(before_json,'') LIKE ?"
                     " OR COALESCE(after_json,'') LIKE ?)")
        args.extend([like] * 5)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) n FROM audit_log{clause}", args).fetchone()["n"]
    rows = conn.execute(
        f"SELECT * FROM audit_log{clause} ORDER BY audit_id DESC "
        f"LIMIT ? OFFSET ?", (*args, max(1, int(limit)), max(0, int(offset)))
    ).fetchall()

    # The facets are computed over the WHOLE log, not the filtered slice:
    # a filter that can only offer what the current filter already shows
    # is a dead end -- you could never get back to the other actor.
    actors = [r["actor"] for r in conn.execute(
        "SELECT DISTINCT actor FROM audit_log WHERE actor IS NOT NULL "
        "ORDER BY actor LIMIT ?", (AUDIT_FACET_LIMIT,)).fetchall()]
    actions = [r["action"] for r in conn.execute(
        "SELECT DISTINCT action FROM audit_log WHERE action IS NOT NULL "
        "ORDER BY action LIMIT ?", (AUDIT_FACET_LIMIT,)).fetchall()]
    return {"audit": [dict(r) for r in rows], "total": int(total),
            "limit": int(limit), "offset": int(offset),
            "actors": actors, "actions": actions}


# ---------------------------------------------------------------------------
# the kill switch
# ---------------------------------------------------------------------------
#
# **STOPPING IS AN ENTRY GATE. IT IS NOT AN EXIT.** This is the same line the
# news guard draws, and this repository has shipped the wrong side of it twice
# -- the signal TTL dropping delivered tickets, and the pending-order race
# reading absence as a close -- so it is worth writing down a third time. A
# master close, a master SL/TP modification, a stop-out and a closed-deal report
# all pass through a halt untouched. The switch stops the fleet TAKING trades;
# getting out of one it already has is the master's job, or yours, by hand.
#
# `db.set_halt` was reachable from `POST /admin/halt` and from nowhere else --
# not the page, not `fleetctl`. A kill switch you need `curl` to press is a kill
# switch you do not have at the moment you need it.

# What the switch writes into `routing_decision.withdrawn_reason`, so the record
# says which guard pulled a ticket and the News tab's own list stays about news.
HALT_REASON = "kill_switch"


def halt_state(conn: sqlite3.Connection) -> dict:
    """Is the fleet stopped -- since when, by whom, and why."""
    row = read_risk(conn)
    return {"halted": bool(row["is_halted"]), "reason": row["halt_reason"],
            "at": row["halted_at"], "by": row["halted_by"]}


def _unentered_copies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Live copy instructions for trades that are NOT in the market yet.

    **The halt flag alone does not stop the next entry, and that is the gap this
    closes.** `router.evaluate` gates on `halted` first, so no NEW signal is ever
    routed -- but a decision written a second before the switch was pressed is
    already in `routing_decision`, and `routed_instructions` serves it for as
    long as the signal's TTL runs. The slave's next poll opens the position. So
    the press has to take those instructions back, or "stop" means "stop, after
    one more".

    Two shapes qualify, and both are entry rather than exit:

      * **not collected yet** -- no terminal has seen it, so withdrawing it is
        the difference between a trade and no trade.
      * **collected, and the order is still resting** -- the slave placed a
        pending order that has not filled. Pulling it costs nothing on the
        record (`execution.status = 'cancelled'`, live schema v14, already means
        exactly "placed, never filled": no cell, no P&L, no duplicate-entry
        banner) and it is the case that would otherwise fill AFTER you stopped
        the fleet, which is precisely the thing being stopped.

    **A filled position is excluded, and the discriminator is `order_type`.**
    `executions.observe` rewrites it to 0/1 the instant a position answers to the
    ticket, which can only happen on a fill -- the same test live schema v14
    relies on. An execution row still carrying a pending type never entered the
    market. Withdrawing a decision under an OPEN position would drop its ticket
    from both poll lists, and the slave reads that as "the master closed it":
    the switch would flatten the fleet at market. That is a different act, with
    a different risk, and it is not this button.
    """
    return conn.execute("""
        SELECT d.decision_id, d.account_id, d.node_id, d.delivered_at,
               a.label, s.master_ticket, s.symbol
          FROM routing_decision d
          JOIN signal s USING (signal_id)
          LEFT JOIN prop_account a USING (account_id)
         WHERE d.decision = 'copy'
           AND d.withdrawn_at IS NULL
           AND s.status = 'open'
           AND NOT EXISTS (
                 SELECT 1 FROM execution e
                  WHERE e.account_id = d.account_id
                    AND e.master_ticket = s.master_ticket
                    AND e.status = 'open'
                    AND e.order_type IN (0, 1))
         ORDER BY d.decision_id
    """).fetchall()


def _open_positions(conn: sqlite3.Connection) -> list[dict]:
    """What a halt leaves in the market. The other half of the preview.

    An operator pressing this needs both numbers: what stops, and what does not.
    Reporting only the first would let "the system is halted" be read as "I am
    flat", which is the most expensive misreading this page could offer.
    """
    rows = conn.execute("""
        SELECT e.account_id, a.label, e.slave_id, e.master_ticket, e.symbol,
               e.volume, e.last_profit
          FROM execution e
          LEFT JOIN prop_account a USING (account_id)
         WHERE e.status = 'open' AND e.order_type IN (0, 1)
         ORDER BY e.execution_id
    """).fetchall()
    return [dict(r) for r in rows]


def _withdraw(conn: sqlite3.Connection, rows) -> list[dict]:
    """Take back the instructions in `rows`. Idempotent -- `withdrawn_at IS NULL`
    is in the WHERE clause, so pressing the switch twice pulls each ticket once."""
    stamp = now()
    done: list[dict] = []
    for row in rows:
        conn.execute(
            "UPDATE routing_decision SET withdrawn_at=?, withdrawn_reason=? "
            "WHERE decision_id=? AND withdrawn_at IS NULL",
            (stamp, HALT_REASON, row["decision_id"]))
        done.append({"account_id": row["account_id"], "label": row["label"],
                     "node_id": row["node_id"], "master_ticket": row["master_ticket"],
                     "symbol": row["symbol"],
                     "delivered": row["delivered_at"] is not None})
    return done


def halt_preview(conn: sqlite3.Connection) -> dict:
    """What pressing the switch would stop, and what it would leave alone."""
    return {**halt_state(conn),
            "would_withdraw": [
                {"account_id": r["account_id"], "label": r["label"],
                 "node_id": r["node_id"], "master_ticket": r["master_ticket"],
                 "symbol": r["symbol"], "delivered": r["delivered_at"] is not None}
                for r in _unentered_copies(conn)],
            "stay_open": _open_positions(conn)}


def halt(conn: sqlite3.Connection, reason: str = "manual",
         actor: str = "operator") -> dict:
    """Stop the fleet copying. Persisted, so a restart does not clear it.

    **Pressing it while already halted is not an error and is not a no-op.** The
    flag is left as it is -- including who first pressed it and why, which is the
    thing you go back to the audit log for -- but the withdrawal runs again. That
    is the ordinary second press: something slipped through, or a signal was
    mid-flight when the first one landed, and the operator hits it again. Making
    that a refusal would leave the ticket sitting there.
    """
    reason = (reason or "").strip() or "manual"
    before = halt_state(conn)
    if not before["halted"]:
        set_halt(conn, True, reason, actor)          # commits itself
    withdrawn = _withdraw(conn, _unentered_copies(conn))
    safety.audit(conn, actor, "halt", "fleet", None,
                 before=before if before["halted"] else None,
                 after={"reason": before["reason"] if before["halted"] else reason,
                        "already_halted": before["halted"],
                        "withdrawn": withdrawn,
                        "left_open": len(_open_positions(conn))})
    stay_open = _open_positions(conn)
    # Its own format, and the only pinned message there is. Posted here rather
    # than through `safety.audit` because both lists exist here and nowhere
    # else, and the second one -- what a halt does NOT close -- is the point.
    notify.push_halt(conn, halt_state(conn), withdrawn, stay_open, actor,
                     before["halted"])
    return _ok(**halt_state(conn), already=before["halted"], withdrawn=withdrawn,
               stay_open=stay_open)


def unhalt(conn: sqlite3.Connection, actor: str = "operator") -> dict:
    """Let the fleet trade again.

    **It does not give back what the halt withdrew, and must not.** A withdrawal
    is final for that signal -- the same rule the news guard keeps, for the same
    reason: re-entering would buy back at a price the stop was not computed
    against, sized off a balance that has since moved, wearing the master's old
    ticket. The fleet comes back on the master's NEXT signal.
    """
    before = halt_state(conn)
    if not before["halted"]:
        return _ok(**halt_state(conn), already=True)
    set_halt(conn, False, None, actor)               # commits itself
    safety.audit(conn, actor, "unhalt", "fleet", None, before=before)
    notify.push_unhalt(conn, before, actor)
    return _ok(**halt_state(conn), already=False, cleared=before)



# ---------------------------------------------------------------------------
# the channel
# ---------------------------------------------------------------------------
#
# **This repo has a rule against CLI-only shipping**, and a channel you can
# only configure by editing `tradesync.env` and restarting is that same
# half-shipping one layer down -- it is exactly how `TRADESYNC_NOTIFY_MIN_SEVERITY`
# ended up unchangeable. The six settings live on `fleet_policy`, so they get
# the policy's own supersede-and-audit behaviour for free.

# The settings the page and the CLI may write. Named explicitly rather than
# "every column starting notify_", because the secrets are NOT settings: the
# bot token, the chat id and the alert thread live in `tradesync.env` on the
# box that holds the trading keys, and a form that could write them would be a
# credential surface with the weakest auth model in the system behind it.
NOTIFY_SETTINGS = tuple(notify.DEFAULTS)


def notify_state(conn: sqlite3.Connection, limit: int = 50) -> dict:
    """What the channel is doing: its settings, its health, and its last N rows."""
    cfg = notify._policy_settings(conn)
    rows = conn.execute("""
        SELECT notification_id, kind, dedupe_key, topic, severity, state,
               attempts, created_at, sent_at, edited_at, escalate_at, error
          FROM notification ORDER BY notification_id DESC LIMIT ?
    """, (int(limit),)).fetchall()
    return _ok(
        settings={k: cfg[k] for k in NOTIFY_SETTINGS},
        escalate_minutes=cfg["escalate_minutes"],
        effective_digest_hour=notify.digest_hour(conn),
        health=notify.health(conn),
        # The secrets are REPORTED, never returned. "Is it set" is the question
        # the page has to answer; "what is it" is not.
        transport={
            "configured": notify.configured(),
            "alert_topic": bool(notify.ALERT_THREAD),
            "activity_topic": bool(notify.ACTIVITY_THREAD),
            "dashboard_url": bool(notify.DASHBOARD_URL),
        },
        recent=[dict(r) for r in rows])


def notify_set(conn: sqlite3.Connection, settings: dict,
               actor: str = "operator") -> dict:
    """Change one or more channel settings, superseding the policy."""
    changes: dict = {}
    for key, value in (settings or {}).items():
        if key not in NOTIFY_SETTINGS:
            return _fail(f"{key} is not a channel setting")
        changes[key] = value
    if not changes:
        return _fail("nothing to change")

    severity = changes.get("notify_min_severity")
    if severity is not None and str(severity) not in ("info", "warn", "critical"):
        return _fail("min severity must be info, warn or critical")
    escalate = changes.get("notify_escalate_minutes")
    if escalate is not None and not isinstance(escalate, str):
        try:
            changes["notify_escalate_minutes"] = json.dumps(
                sorted(int(x) for x in escalate))
        except (TypeError, ValueError):
            return _fail("escalate must be a list of minutes")
    hour = changes.get("notify_digest_hour_utc")
    if hour is not None and not (-1 <= int(hour) <= 23):
        return _fail("digest hour must be 0-23, or -1 to follow the firm")

    result = policy_set(conn, changes, actor=actor)
    if not result.get("ok"):
        return result
    return _ok(**notify_state(conn))


def notify_test(conn: sqlite3.Connection, actor: str = "operator") -> dict:
    """Send one message and report what happened to it.

    Delivered INLINE rather than left to the worker, because the whole value of
    a test button is that the answer arrives while you are still looking at it.
    """
    if not notify.configured():
        return _fail("no bot token or chat id on this box -- set "
                     "TRADESYNC_TELEGRAM_BOT_TOKEN and TRADESYNC_TELEGRAM_CHAT_ID "
                     "in tradesync.env")
    key = f"test:{now()}"
    row = notify.enqueue(
        conn, "test", key, notify.TOPIC_ALERTS, "info",
        notify.block("the reference architecture channel test", [
            notify.RULE,
            "If you can read this, the bot token, the chat",
            "id and the topic are all correct.",
            "",
            f"sent by {actor}",
        ], notify.link_to()))
    if row is None:
        return _fail("could not write the outbox row -- see the service log")
    conn.commit()
    notify.drain(conn)
    conn.commit()
    state = conn.execute(
        "SELECT state, error, message_id FROM notification WHERE notification_id=?",
        (row,)).fetchone()
    if state["state"] not in ("sent", "edited"):
        return _fail(state["error"] or f"the message is {state['state']}")
    return _ok(message_id=state["message_id"], state=state["state"])


def notify_retry(conn: sqlite3.Connection, actor: str = "operator") -> dict:
    """Put every failed row back in the queue and drain.

    A `failed` row is deliberately left alone by the worker -- retrying a 403
    for ever is how a removed bot becomes a busy loop -- so getting them moving
    again after the cause is fixed has to be an act, and this is it.
    """
    moved = conn.execute(
        "UPDATE notification SET state='queued', attempts=0, error=NULL, "
        "queued_at=? WHERE state='failed'", (now(),)).rowcount
    safety.audit(conn, actor, "notify_retry", "notify", None,
                 after={"requeued": moved})
    conn.commit()
    sent = notify.drain(conn)
    conn.commit()
    return _ok(requeued=moved, delivered=sent, **notify_state(conn))

# ---------------------------------------------------------------------------
# payouts
# ---------------------------------------------------------------------------

def payout_request(conn: sqlite3.Connection, account_id: int, amount: float,
                   note: str | None = None, actor: str = "operator",
                   at_seq: int | None = None) -> dict:
    """Ask for money. This does NOT move the bankroll.

    The simulator locks profit the instant the balance clears the threshold;
    reality has a firm reviewing it for a fortnight and sometimes saying no.
    `payout_receive` is what books the cash, when it is real.

    `at_seq` is the signal the lock was earned on. A lock resets the account's
    balance, and a reset has to land ON a trade or the calendar's balance curve
    runs straight through it. Left NULL when a payout is entered by hand long
    after the fact -- there is no trade to put it on, and the calendar draws no
    diamond rather than inventing one.
    """
    conn.execute("""
        INSERT INTO payout_request (account_id, requested_at, requested_amount,
                                    status, note, at_seq)
        VALUES (?,?,?,'requested',?,?)
    """, (account_id, now(), float(amount), note,
          None if at_seq is None else int(at_seq)))
    payout_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    safety.audit(conn, actor, "payout_request", "account", str(account_id),
                 after={"payout_id": payout_id, "amount": amount})
    return _ok(payout_id=payout_id, amount=float(amount))


def payout_receive(conn: sqlite3.Connection, payout_id: int, amount: float | None = None,
                   fee: float | None = None, reference: str | None = None,
                   actor: str = "operator") -> dict:
    row = conn.execute("SELECT * FROM payout_request WHERE payout_id=?",
                       (payout_id,)).fetchone()
    if row is None:
        return _fail(f"no payout {payout_id}")
    received = float(amount) if amount is not None else row["requested_amount"]
    status = "paid" if received >= row["requested_amount"] else "partial"
    conn.execute("""
        UPDATE payout_request SET status=?, received_at=?, received_amount=?,
                                  firm_fee=?, reference=? WHERE payout_id=?
    """, (status, now(), received, fee, reference, payout_id))
    conn.execute("""
        INSERT INTO cash_flow (account_id, kind, amount, at_ts, reference,
                               entered_by, note)
        VALUES (?, 'payout', ?, ?, ?, ?, ?)
    """, (row["account_id"], received - (fee or 0.0), now(), reference, actor,
          f"payout {payout_id}"))
    safety.audit(conn, actor, "payout_receive", "account", str(row["account_id"]),
                 after={"payout_id": payout_id, "received": received, "fee": fee})
    return _ok(payout_id=payout_id, status=status, received=received, fee=fee)


def payout_deny(conn: sqlite3.Connection, payout_id: int, reason: str,
                actor: str = "operator") -> dict:
    changed = conn.execute(
        "UPDATE payout_request SET status='denied', denial_reason=? WHERE payout_id=?",
        (reason, payout_id)).rowcount
    if not changed:
        return _fail(f"no payout {payout_id}")
    safety.audit(conn, actor, "payout_deny", "payout", str(payout_id),
                 after={"reason": reason})
    return _ok(payout_id=payout_id, reason=reason)


def payout_list(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT p.*, a.label FROM payout_request p
        LEFT JOIN prop_account a USING (account_id) ORDER BY p.payout_id DESC
    """).fetchall()
    return [dict(r) for r in rows]


__all__ = [
    "FIRM_SETTABLE", "POLICY_COLUMNS", "CASH_KINDS", "CLOSE_REASONS",
    "DEFAULT_RISK_PCT", "MAX_SANE_RISK_PCT", "RESET_CONFIRM", "RESET_TABLES",
    "HALT_REASON", "halt", "unhalt", "halt_state", "halt_preview",
    "reset_fleet", "system_reset", "system_reset_preview",
    "node_forget", "node_forget_preview",
    "firm_import", "firm_set", "firm_list",
    "account_add", "account_list", "account_close",
    "account_credentials", "account_risk", "account_payout_target",
    "node_list", "node_bind",
    "cash_add", "bankroll",
    "policy_import", "policy_show", "seat", "unseat", "promote",
    "news_refresh", "news_list", "news_ignore",
    "news_blackout", "news_blackout_clear",
    "overlap",
    "alerts", "alert_clear", "alert_clear_all",
    "reconciliations", "lock", "unlock", "audit_log",
    "payout_request", "payout_receive", "payout_deny", "payout_list",
]
