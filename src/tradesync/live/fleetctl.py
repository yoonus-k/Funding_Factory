"""Manage firms, accounts, nodes and the cash ledger. Run it on the VPS.

A CLI rather than HTTP endpoints, because these are
the operations that define what the system is allowed to trade, and SSH is
already authenticated and already audited.

    python fleetctl.py firm import --dir ../tradesync/config/firms
    python fleetctl.py firm set --firm reference --daily-loss-pct 5 --min-trading-days 3
    python fleetctl.py firm list

    python fleetctl.py account add --firm reference --login 5100234 --server FTMO-Server \\
                                   --label "FTMO 100k #1" --phase eval1 --charge-fee
    python fleetctl.py account list
    python fleetctl.py account risk --account 1 --risk 0.5

    python fleetctl.py node list
    python fleetctl.py node bind --node Slv_1 --account 1

    python fleetctl.py cash add --kind payout --amount 3000 --account 1 --ref "wire 8812"
    python fleetctl.py bankroll

    python fleetctl.py policy import --file ../tradesync/config/defaults.yaml
    python fleetctl.py seat --account 1 --phase eval1
    python fleetctl.py promote --account 1 --to eval2 --evidence "email 2026-08-09"
    python fleetctl.py overlap

    python fleetctl.py alerts -v
    python fleetctl.py recon --account 1
    python fleetctl.py lock --account 3 --reason "firm emailed a warning"
    python fleetctl.py payout request --account 1 --amount 3000
    python fleetctl.py payout receive --payout 1 --fee 25 --reference "wire 8812"
    python fleetctl.py audit
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from tradesync import operator, paths
from tradesync.live.copier import control
from tradesync.live.hedge import factory, hedger
from tradesync.live.copier import fleet
from tradesync.live.guards import notify
from tradesync.live.copier import router
from tradesync.live.copier import rehearse
from tradesync.live import schema
from tradesync.live.copier import seating_bridge
from tradesync.live.db import get_db, init_risk, now

ACTOR = os.environ.get("USER") or os.environ.get("USERNAME") or "operator"


def _ensure(conn):
    """Base tables, migrations, and the persisted risk state.

    `init_risk` is here and not only in the API's startup because the router
    reads `risk_state` on every decision -- so a CLI-only box (or a rehearsal
    against a fresh file) hit `no such table: risk_state` the first time it
    routed anything. Both entry points must be able to create a database.
    """
    schema.ensure(conn)
    init_risk(conn)


# ---------------------------------------------------------------------------
# firm
# ---------------------------------------------------------------------------

def cmd_firm_import(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.firm_import(conn, args.dir)
        if not result["ok"]:
            print(result["error"] + "\nOn the VPS the config ships with the "
                  "package: --dir ./tradesync/config/firms", file=sys.stderr)
            return 1
        conn.commit()
    for skip in result["skipped"]:
        print(f"  skip {skip['file']}: missing {', '.join(skip['missing'])}")
    for done in result["imported"]:
        print(f"  imported {done['firm_id']} from {done['file']}")
    print("\nThe rules that actually fail evaluations are not in the YAML. Set them:")
    print("  python fleetctl.py firm set --firm <id> --daily-loss-pct 5 "
          "--min-trading-days 3 --copy-trading-allowed 0")
    return 0


FIRM_SETTABLE = control.FIRM_SETTABLE


def cmd_firm_set(args) -> int:
    changes = {name: getattr(args, name, None) for name in FIRM_SETTABLE}
    with get_db() as conn:
        _ensure(conn)
        result = control.firm_set(conn, args.firm, changes)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    for key, value in result["changed"].items():
        print(f"  {args.firm}.{key} = {value}")
    return 0


def cmd_firm_add(args) -> int:
    """A firm is a rule set, and a challenge with different numbers is a new one."""
    fields = {name: getattr(args, name, None)
              for name in (*control.REQUIRED_FIRM_FIELDS, *FIRM_SETTABLE)
              if getattr(args, name, None) is not None}
    fields.pop("label", None)
    with get_db() as conn:
        _ensure(conn)
        result = control.firm_add(conn, firm_id=args.firm, label=args.label,
                                  actor=ACTOR, **fields)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  {result['firm_id']} added ({result['label']})")
    print(f"  buy against it: fleetctl.py account add --firm {result['firm_id']} ...")
    return 0


def cmd_firm_delete(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.firm_delete(conn, args.firm, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  {result['firm_id']} deleted ({result['label']})")
    return 0


def cmd_firm_list(_args) -> int:
    with get_db() as conn:
        _ensure(conn)
        rows = control.firm_list(conn)
        held = {r["firm_id"]: r for r in fleet.allocation(conn)}
    if not rows:
        print("no firms. `fleetctl.py firm import --dir ./tradesync/config/firms`")
        return 0
    for d in rows:
        print(f"\n{d['firm_id']}  ({d['label']})")
        print(f"  fee {d['eval_fee']:.0f} | P1 +{d['eval_p1_target_pct']}% "
              f"| P2 +{d['eval_p2_target_pct']}% | fail -{d['eval_fail_pct']}% "
              f"| lock +{d['funded_lock_pct']}% | split {d['funded_profit_split_pct']}%")
        unset = d["unset"]
        daily = f"-{d['daily_loss_pct']}%" if d['daily_loss_pct'] is not None else "NOT SET"
        print(f"  daily loss {daily} | min days {d['min_trading_days'] or 'NOT SET'} "
              f"| trailing DD {'yes' if d['drawdown_is_trailing'] else 'no'} "
              f"| copy trading {_tri(d['copy_trading_allowed'])}")
        # **THE CEILING IS DOLLARS, AND THE ONLY LIMIT THIS EVER PRINTED WAS A
        # COUNT.** `max_funded_accounts` has been on the firm row since v3;
        # what the firms publish is a total allocation per trader, and until
        # v45 nothing held it -- so "how much room is left at this firm", the
        # question that decides whether to buy another evaluation, had no
        # answer anywhere. Printed as held-of-ceiling rather than as a limit on
        # its own, because a limit with no usage beside it is a number you
        # still have to go and work out.
        if (a := held.get(d["firm_id"])):
            if a["ceiling"] is None:
                line = (f"  funded {a['held']:,.0f} in {a['accounts']} account(s)"
                        f" | ceiling NOT SET")
            else:
                flag = "  !! OVER" if a["over"] else ""
                line = (f"  funded {a['held']:,.0f} of {a['ceiling']:,.0f} "
                        f"({a['pct']}%) in {a['accounts']} account(s) | "
                        f"room {a['room']:,.0f}{flag}")
            print(line)
        if unset:
            print(f"  unset: {', '.join(unset)}")
    return 0


def _tri(value) -> str:
    return "unknown" if value is None else ("allowed" if value else "NOT allowed")


# ---------------------------------------------------------------------------
# account
# ---------------------------------------------------------------------------

def cmd_account_add(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.account_add(
            conn, firm_id=args.firm, login=args.login, server=args.server,
            label=args.label, phase=args.phase, starting_balance=args.starting_balance,
            currency=args.currency, external_ref=args.external_ref,
            purchased_at=args.purchased_at, note=args.note, reference=args.reference,
            fee=args.fee, charge_fee=args.charge_fee,
            risk_pct=args.risk, actor=ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()

    print(f"  account {result['account_id']}: {args.label or args.login} "
          f"@ {args.firm} ({args.phase}, start {result['starting_balance']:,.0f})")
    print(f"  risk {result['risk_pct']:.2f}% per trade — `account risk` to change it")
    if result["fee_booked"]:
        print(f"  cash_flow: eval_fee {result['fee_booked']:,.2f}")
    # A WARNING, AFTER THE ACCOUNT EXISTS. The firm's own allocation page is
    # the authority; this column is a copy of it and must not refuse what the
    # firm already approved.
    if result.get("warning"):
        print(f"\n  !! {result['warning']}")
    print(f"  bind a terminal to it: python fleetctl.py node bind "
          f"--node <SLAVE_ID> --account {result['account_id']}")
    return 0


def cmd_account_list(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        view = control.account_list(conn, include_closed=args.all)
    if not view["accounts"]:
        print("no accounts. `fleetctl.py account add --firm <id> --login ... --server ...`")
        return 0
    # Distances are DOLLARS, so they are printed as dollars. `+8,295` read as a
    # count of something; nothing on this row is a count.
    def money(value) -> str:
        return f"${value:,.0f}" if value is not None else "-"

    # Seats are 1-based here because they are 1-based on the calendar (`S1`),
    # and one seat with two names is one seat too many.
    def seat_of(a) -> str:
        return "-" if a["seat"] is None else f"S{int(a['seat']) + 1}"

    header = (f"{'id':<4}{'label':<22}{'phase':<8}{'seat':<6}{'risk':>7}{'balance':>12}"
              f"{'to target':>12}{'to fail':>12}  {'node':<12}status")
    print(header)
    print("-" * len(header))
    for a in view["accounts"]:
        room = a["headroom"]
        days = f"{a['trading_days']}/{a['min_trading_days']}" if a["min_trading_days"] else ""
        print(f"{a['account_id']:<4}{(a['label'] or a['broker_login'])[:21]:<22}"
              f"{a['phase']:<8}{seat_of(a):<6}"
              f"{(a['risk_pct'] or 0):>6.2f}%"
              f"{(a['balance'] or 0):>12,.0f}{money(room['target']):>12}"
              f"{money(room['fail']):>12}  "
              f"{(a['node'] or '-'):<12}{a['node_status']}"
              + (f"  days {days}" if days else "")
              + (f"  LOCKED: {a['routing_lock_reason']}" if a.get("routing_locked") else ""))
    # Printed even when empty, because "no master" is the loudest thing this
    # table can say: no master, no signals, and every slave below sits idle
    # looking perfectly healthy.
    print("\nSIGNAL SOURCE (the master -- places the trades; holds no seat):")
    if view.get("masters"):
        for n in view["masters"]:
            print(f"  {n['node_id']:<12}{(n['broker'] or '-')[:20]:<21}{n['status']}")
    else:
        print("  none registered -- nothing will be copied until a master syncs")

    if view["unbound_nodes"]:
        print("\nUNBOUND NODES (trading, but not attached to any account):")
        for n in view["unbound_nodes"]:
            print(f"  {n['node_id']:<12}{n['role']:<8}{n['status']}")
    return 0


def cmd_account_close(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.account_close(conn, args.account, args.reason, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account} closed: {args.reason}")
    print("  Its seat is free; whatever is behind it in the buffer can take it.")
    return 0


def cmd_account_delete(args) -> int:
    """Erase an account. Prints what it would destroy first, then asks again."""
    with get_db() as conn:
        _ensure(conn)
        preview = control.account_delete_preview(conn, args.account)
        if not preview["ok"]:
            print(preview["error"], file=sys.stderr)
            return 1
        print(f"  account {preview['account_id']}: {preview['label']} "
              f"({preview['phase']}, balance {preview['balance']:,.0f})")
        for entry in preview["destroys"]:
            print(f"    {entry['table']:<20}{entry['rows']:>7}  {entry['why']}")
        if not preview["destroys"]:
            print("    nothing else references it")
        if preview["node"]:
            print(f"    {preview['node']} is bound to it and will be unbound")
        print("  This cannot be undone. `account close` keeps all of the above.")

        if args.confirm is None:
            print("\n  Re-run with --confirm <account id> to actually delete it.")
            return 0
        result = control.account_delete(conn, args.account, args.confirm, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  deleted account {result['account_id']} ({result['label']}) "
          f"and {result['rows_deleted']} row(s)")
    return 0


# ---------------------------------------------------------------------------
# node
# ---------------------------------------------------------------------------

def cmd_node_list(_args) -> int:
    with get_db() as conn:
        _ensure(conn)
        rows = control.node_list(conn)
    if not rows:
        print("no nodes yet -- they register themselves the first time they sync")
        return 0
    print(f"{'node':<14}{'role':<8}{'account':<26}{'status':<10}last ping")
    for r in rows:
        bound = (f"{r['account_id']} {r['label'] or ''}".strip()
                 if r["account_id"] else "-- UNBOUND --")
        print(f"{r['node_id']:<14}{r['role']:<8}{bound[:25]:<26}"
              f"{r['status']:<10}{r['last_ping'] or '-'}")
    return 0


def cmd_node_forget(args) -> int:
    """Drop a terminal that is not coming back. ASCII only -- a Windows console
    is cp1252 and a decorative glyph here would kill the command on the box the
    operator is most likely running it from."""
    with get_db() as conn:
        _ensure(conn)
        preview = control.node_forget_preview(conn, args.node)
        if not preview["ok"]:
            print(preview["error"], file=sys.stderr)
            return 1
        print(f"  {preview['node_id']}  role={preview['role']}  "
              f"status={preview['status']}  last ping {preview['last_ping'] or 'never'}")
        for c in preview["clears"]:
            print(f"    - {c['table']}: {c['rows']} row(s) go")
        for k in preview["keeps"]:
            print(f"    = {k['table']}: {k['rows']} row(s) KEPT -- {k['why']}")
        result = control.node_forget(conn, args.node, force=args.force, actor=ACTOR)
        if not result["ok"]:
            print(result["error"]
                  + (" Stop the EA and try again, or pass --force."
                     if result.get("needs_force") else ""), file=sys.stderr)
            return 1
        conn.commit()
    print(f"  forgotten: {args.node}")
    return 0


def cmd_node_bind(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.node_bind(conn, args.node, args.account, args.force, ACTOR)
        if not result["ok"]:
            print(result["error"]
                  + (" Pass --force only if you know that is what you want."
                     if result.get("needs_force") else ""), file=sys.stderr)
            return 1
        conn.commit()
    print(f"  {args.node} -> account {args.account}")
    print(f"  backfilled {result['executions_backfilled']} execution(s), "
          f"{result['snapshots_backfilled']} snapshot(s)"
          + ("; state seeded from telemetry" if result["seeded_from_telemetry"] else ""))
    return 0


# ---------------------------------------------------------------------------
# cash
# ---------------------------------------------------------------------------

def cmd_cash_add(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.cash_add(
            conn, kind=args.kind, amount=args.amount, account_id=args.account,
            firm_id=args.firm, currency=args.currency, at_ts=args.at,
            reference=args.reference, note=args.note, actor=ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  {args.kind} {result['amount']:+,.2f} {args.currency}"
          + (f" on account {args.account}" if args.account else ""))
    return 0


# ---------------------------------------------------------------------------
# policy, seats, dispatch  (Phase 3)
# ---------------------------------------------------------------------------

POLICY_COLUMNS = [
    "eval1_seats", "eval1_stagger_trades", "eval1_rotation_on_trades",
    "eval1_rotation_off_trades", "eval2_seats", "eval2_stagger_trades",
    "eval2_rotation_on_trades", "eval2_rotation_off_trades", "funded_seats",
    "funded_stagger_trades", "funded_rotation_on_trades", "funded_rotation_off_trades",
    "eval_p1_risk_pct", "eval_p2_risk_pct", "funded_risk_pct",
    "loss_risk_multiplier", "max_risk_pct",
]


def cmd_policy_import(args) -> int:
    """Read the simulator's `defaults.yaml` and make it the live policy.

    The nested `phases:` block flattens to `<phase>_<name>` here exactly as
    `presets.load_defaults` flattens it for `SimulationConfig`, so the fleet runs
    the seat counts, ladder rungs and duty cycles the simulator was measured at.
    """
    with get_db() as conn:
        _ensure(conn)
        result = control.policy_import(conn, args.file, ACTOR)
        if not result["ok"]:
            print(result["error"] + "\nOn the VPS the config ships with the "
                  "package: --file ./tradesync/config/defaults.yaml", file=sys.stderr)
            return 1
        conn.commit()
        policy = router.current_policy(conn)

    print(f"  policy {result['policy_id']} active, from {Path(args.file).name}")
    _print_policy(policy)
    return 0


def _print_policy(policy) -> None:
    for phase in hedger.STAGES:
        seats = policy[f"{phase}_seats"]
        rung = policy[f"{phase}_stagger_trades"]
        on, off = policy[f"{phase}_rotation_on_trades"], policy[f"{phase}_rotation_off_trades"]
        offsets = [seating_bridge.rotation_offset(k, on, off) for k in range(seats)]
        print(f"    {phase:<7} {seats} seats | rung {rung} | duty {on} on / {off} off "
              f"| offsets {offsets}")
    print(f"    risk P1 {policy['eval_p1_risk_pct']}% P2 {policy['eval_p2_risk_pct']}% "
          f"funded {policy['funded_risk_pct']}% (cap {policy['max_risk_pct']}%)")
    print(f"    stop routing at {policy['daily_proximity_pct']}% of the daily "
          f"allowance; the last {policy['fail_proximity_pct']}% of the fail "
          f"allowance is WARNED about and traded, sized onto the line")
    print(f"    daily gate also needs one full loss + {_live(policy, 'daily_buffer_pct')}% "
          "of the base left, whichever is stricter")
    print(f"    fail cap sizes the stop {_live(policy, 'fail_buffer_pct')}% of the base "
          "SHORT of the max-loss line (0 = on the line, the exact hedge)")


def _live(policy, name: str, default: float = 0.2) -> float:
    """A policy row written before a live-only column existed still prints."""
    try:
        value = policy[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def cmd_policy_show(_args) -> int:
    with get_db() as conn:
        _ensure(conn)
        try:
            policy = router.current_policy(conn)
        except router.NoPolicy as error:
            print(error, file=sys.stderr)
            return 1
        print(f"  policy {policy['policy_id']} (from {policy['imported_from'] or 'hand-set'})")
        _print_policy(policy)
        seats = conn.execute("""
            SELECT o.phase, o.seat_index, o.account_id, a.label, o.start_seq, o.from_seq
              FROM occupancy o LEFT JOIN prop_account a USING (account_id)
             WHERE o.to_seq IS NULL ORDER BY o.phase, o.seat_index
        """).fetchall()
        print("\n  seated:")
        if not seats:
            print("    nobody. `fleetctl.py seat --account N --phase eval1`")
        for s in seats:
            print(f"    {s['phase']:<7} seat {s['seat_index']}  "
                  f"account {s['account_id']} {s['label'] or ''}  "
                  f"first trade at seq {s['start_seq']}")
    return 0


def cmd_seat(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.seat(conn, args.account, args.phase, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    # ONE SEAT, ONE NAME -- `seat_index` is 0-based because it indexes an array,
    # and the calendar has always drawn S1..S5. Printing the raw index here made
    # this the one surface that numbered the fleet from zero.
    print(f"  account {args.account} -> {args.phase} seat S{result['seat_index'] + 1}")
    print(f"  duty offset {result['rotation_offset']}, first trade at seq "
          f"{result['start_seq']}" + (f" (waited {result['rungs_waited']} trades "
                                      "behind another entrant)"
                                      if result["rungs_waited"] else ""))
    return 0


def cmd_unseat(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.unseat(conn, args.account, args.reason, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account} stood down: {args.reason}")
    print("  Its seat is free and no further signal is routed to it. The account,")
    print("  its trades, its fee and its history all stay; a position already open")
    print("  still closes with the master. `fleetctl.py seat` puts it back.")
    return 0


def cmd_promote(args) -> int:
    """Move an account up a level. A pass is a FIRM decision, not a computed one --
    it arrives by email, and this is where you record that it did."""
    with get_db() as conn:
        _ensure(conn)
        result = control.promote(conn, args.account, args.to, args.reason,
                                 args.evidence, ACTOR,
                                 login=args.login, server=args.server)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account}: {result['from_phase']} -> {args.to} ({args.reason})")
    print(f"  seat {result['seat_index']}, first trade at seq {result['start_seq']}")
    if args.login:
        print(f"  new broker login {args.login} — re-point the terminal on that seat")
    else:
        print("  NOTE: a pass issues a NEW broker account. Record its login with "
              "`account credentials` when the email arrives.")
    return 0


def cmd_account_set(args) -> int:
    """Correct anything typed wrong at purchase. The account id never changes."""
    changes = {name: getattr(args, name) for name in
               ("firm_id", "label", "broker_login", "broker_server",
                "currency", "external_ref", "note", "phase", "starting_balance")
               if getattr(args, name, None) is not None}
    with get_db() as conn:
        _ensure(conn)
        result = control.account_set(conn, args.account, changes, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    if result.get("unchanged"):
        print(f"  account {args.account}: nothing to change")
        return 0
    for name, value in result["changed"].items():
        print(f"  account {args.account}  {name}: {result['previous'][name]} -> {value}")
    return 0


def cmd_accounts_renumber(args) -> int:
    """Compact the ids to 1..N in label order, for a fleet that has not traded."""
    with get_db() as conn:
        _ensure(conn)
        result = control.accounts_renumber(conn, args.order, args.force, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    if result.get("unchanged"):
        print("  already 1..N in order")
    else:
        for old, new in sorted(result["moved"].items()):
            print(f"  account {old} -> {new}")
        print(f"  {result['renumbered']} renumbered")
    print(f"  the next account added will be {result['next_id']}")
    return 0


def cmd_account_credentials(args) -> int:
    """A pass issues a new broker account. The id stays ours; the login moves."""
    with get_db() as conn:
        _ensure(conn)
        result = control.account_credentials(conn, args.account, args.login,
                                             args.server, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account} now trades login {result['login']} "
          f"on {result['server']}")
    return 0


def cmd_account_rebaseline(args) -> int:
    """Say "yes, I know" to a drift the record can never explain."""
    with get_db() as conn:
        _ensure(conn)
        result = control.account_rebaseline(conn, args.account, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account} ({result['label']}): accepted a gap of "
          f"{result['accepted']:+,.2f}")
    print(f"  baseline {result['previous']:+,.2f} -> {result['recon_baseline']:+,.2f}, "
          f"against the broker's {result['broker_balance']:,.2f} at {result['as_of']}")
    print("  The target and the fail line are UNCHANGED -- they are measured from "
          "starting_balance, which this does not touch.")
    return 0


def cmd_account_risk(args) -> int:
    """The one number that turns the master's trade into money at stake."""
    with get_db() as conn:
        _ensure(conn)
        result = control.account_risk(conn, args.account, args.risk, ACTOR)
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()
    print(f"  account {args.account} ({result['label']}): "
          f"{result['previous']:.2f}% -> {result['risk_pct']:.2f}% per trade")
    print("  Applies to the NEXT signal. Open positions keep the size they were "
          "opened at.")
    return 0


def cmd_overlap(_args) -> int:
    """The number to watch. Copy-all measures ~23% in the simulator; the
    Revolving Door ~10%. Above that, the fleet is collapsing into one account."""
    with get_db() as conn:
        _ensure(conn)
        stats = control.overlap(conn)
        reasons = stats["verdicts"]
    print(f"  {stats['signals']} signal(s) | "
          f"{stats['accounts_trading']} account(s) took at least one")
    print(f"  average pairwise overlap : {stats['avg_pairwise_overlap']}")
    print(f"  effective accounts       : {stats['effective_accounts']}")
    print(f"  trades per account       : {stats['trades_per_account']}")
    print("\n  verdicts:")
    for r in reasons:
        print(f"    {r['decision']:<5} {r['reason']:<22}{r['n']:>6}")
    return 0


# ---------------------------------------------------------------------------
# the operator  (the profile layer)
# ---------------------------------------------------------------------------

def cmd_operator(args) -> int:
    """Who this database belongs to -- show it, or set it.

    One row in `meta`, and `meta` is on `system_reset`'s KEEP side, so it
    survives a rebuild of the trade record. That is right: who owns the box
    does not change because its trades were cleared.

    **IT IS REPORTED, NEVER JOINED ON.** `/admin/status` carries it and every
    outbound Telegram message is prefixed with it, which is the whole job --
    several fleets reporting into one supergroup can be told apart. Nothing
    filters by it, and `checks/operator.py` asserts that no SQL in
    `tradesync/live/` mentions the column at all. The `profile_id`-on-every-
    table design this replaces was dangerous for exactly one reason: a missed
    `WHERE profile_id` routes a trade to the wrong person's account. A value
    that is never in a predicate cannot be missing from one.
    """
    with get_db() as conn:
        _ensure(conn)
        if args.id is None:
            found = operator.operator_id(conn)
            if found:
                print(f"  operator  {found}")
            else:
                print("  operator  <unset>")
                print("\nUnset is fine for one fleet -- it only disambiguates "
                      "several reporting into one place.\nSet it with: "
                      "fleetctl.py operator --id <slug>")
            return 0
        was = operator.operator_id(conn)
        now_id = operator.set_operator_id(conn, args.id)
        print(f"  operator  {was or '<unset>'} -> {now_id or '<unset>'}")
        return 0


# ---------------------------------------------------------------------------
# bootstrap  (onboarding_plan.md phase 2)
# ---------------------------------------------------------------------------
# **EIGHT MANUAL STEPS ACROSS THREE RUNBOOKS, AND THE ORDER IS LOAD-BEARING.**
# Until a `fleet_policy` row exists `router.routed_instructions` raises
# `NoPolicy` and every slave is refused with a 503 -- which is deliberate and
# must stay (serving everything instead would silently be `copy-all`, the arm
# `checks/doctrine.py` section 5 measures as paying a losing trader nothing in
# 19 runs out of 25). So the policy goes in FIRST, always, and a new operator
# who seeds in the obvious order -- buy an account, add it, wonder why nothing
# copies -- spends an evening on it.
#
# Three rules this command keeps:
#
#   * **It refuses rather than guesses.** A firm's eight numbers have no
#     defaults for the reason `REQUIRED_FIRM_FIELDS` has none: a fail line
#     invented on your behalf reads healthy right up until the firm closes the
#     account. A missing value names the key and stops.
#   * **It is idempotent.** Every step looks before it acts and says what it
#     found, so a half-finished run is resumed by running it again.
#   * **IT DOES NOT OPEN A LINEAGE AND CANNOT BE TOLD TO.** The factory's
#     shipped `execute=False` / `require_confirm=True` is shadow mode, the
#     runbook says three to four weeks of it and "do not skip", and an
#     installer is exactly what makes skipping easy. Going live is a separate
#     act by someone who has read the numbers.
STEPS = ("policy", "firm", "account", "seat", "bind", "factory")


def _boot_say(label: str, state: str, detail: str = "") -> None:
    """`state` is one of ok / did / skip / WARN / FAIL."""
    print(f"  {state:<4}  {label}" + (f"  {detail}" if detail else ""))


def _need(cfg: dict, *keys: str, what: str):
    """A value out of `operator.yaml`'s `fleet:` block, or exit saying which."""
    node = cfg
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            node = None
            break
        node = node[key]
    if node is None or node == "":
        sys.exit(f"operator.yaml: fleet.{'.'.join(keys)} is not set -- {what}")
    return node


def cmd_bootstrap(args) -> int:
    """Seed a virgin database from `operator.yaml`, in the one correct order."""
    from tradesync import operator as op

    cfg = op.value("fleet", fallback=None)
    if cfg is None:
        sys.exit("operator.yaml has no `fleet:` block. Copy the one in "
                 "operator/operator.example.yaml and fill it in -- it holds the firm's "
                 "rules and the prop account, which nothing can guess for you.")

    firm_id = _need(cfg, "firm", "id", what="which firm's rules this fleet is held to")
    # **A LIST, AND IT USED TO BE ONE ACCOUNT.** `fleet.prop` was a single
    # mapping, so this seeded one account and `onboard.py` configured one
    # terminal -- and the first real question asked of it was "later we may
    # use MT5-3 for another prop account", which fell straight out of the
    # automated path into eight hand-typed commands. `op.prop_accounts` reads
    # `fleet.accounts`, and still reads an old `fleet.prop` as a one-element
    # list so no existing install has to be rewritten to keep working.
    accounts = op.prop_accounts(cfg)
    if not accounts:
        sys.exit("operator.yaml has no prop accounts. Add a `fleet.accounts:` "
                 "list -- see operator/operator.example.yaml. Each entry needs "
                 "at least a login and a node_id.")
    for entry in accounts:
        if not entry.get("node_id"):
            sys.exit(f"operator.yaml: the account on login {entry['login']} has "
                     f"no node_id. It is the slave EA's SLAVE_ID and must match "
                     f"exactly, because an unknown node id routes to NOTHING.")
    firm_rules = {k: v for k, v in (cfg.get("firm") or {}).items() if k != "id"}
    symbol_map = (cfg.get("hedge") or {}).get("symbol_map") or ""

    if args.dry_run:
        print("DRY RUN -- nothing below is written.\n")

    with get_db() as conn:
        _ensure(conn)
        print(f"Seeding from operator.yaml  (firm {firm_id}, "
              f"{len(accounts)} prop account(s))\n")

        # 1. THE POLICY, FIRST, ALWAYS.
        try:
            router.current_policy(conn)
            _boot_say("fleet policy", "ok", "already in force")
        except router.NoPolicy:
            if args.dry_run:
                _boot_say("fleet policy", "skip", f"would import {args.defaults}")
            else:
                result = control.policy_import(conn, args.defaults, actor=ACTOR)
                if not result.get("ok", True):
                    _boot_say("fleet policy", "FAIL", result.get("error", ""))
                    return 1
                _boot_say("fleet policy", "did", f"imported from {args.defaults}")

        # 2. THE FIRM, then its live-only rules.
        exists = conn.execute("SELECT 1 FROM firm WHERE firm_id=?",
                              (firm_id,)).fetchone()
        if exists:
            _boot_say(f"firm {firm_id}", "ok", "already on file")
        elif args.dry_run:
            _boot_say(f"firm {firm_id}", "skip", f"would import from {args.firms}")
        else:
            # **ONLY THIS FIRM.** `firm_import` takes a directory and imports
            # everything in it, so seeding a FundedNext box also filed the
            # simulator's `reference` firm -- and `fleet_view` starts drawing
            # the `firm` column the moment a second one exists, on a fleet that
            # has one. Import is attempted only when there is a YAML for the
            # firm actually being set up.
            has_yaml = (Path(args.firms) / f"{firm_id}.yaml").is_file()
            names: list[str] = []
            if has_yaml:
                got = control.firm_import(conn, args.firms)
                names = [d["firm_id"] for d in got.get("imported", [])]
            if firm_id not in names and not conn.execute(
                    "SELECT 1 FROM firm WHERE firm_id=?", (firm_id,)).fetchone():
                # **A PROMPT, NOT A DEFAULT.** There is no YAML for this firm,
                # so the eight numbers have to come from the firm's own terms.
                missing = [f for f in control.REQUIRED_FIRM_FIELDS
                           if firm_rules.get(f) is None]
                if missing:
                    _boot_say(f"firm {firm_id}", "FAIL",
                              "no YAML for it and these have no defaults: "
                              + ", ".join(missing))
                    print("\nRead them off the firm's own terms and put them "
                          "under fleet.firm in operator.yaml. A fail line "
                          "guessed on your behalf\nreads healthy right up "
                          "until the firm closes the account.")
                    return 1
                added = control.firm_add(
                    conn, firm_id=firm_id,
                    label=firm_rules.get("label") or firm_id,
                    **{f: float(firm_rules[f]) for f in control.REQUIRED_FIRM_FIELDS},
                )
                if not added["ok"]:
                    _boot_say(f"firm {firm_id}", "FAIL", added["error"])
                    return 1
                _boot_say(f"firm {firm_id}", "did", "added from operator.yaml")
            else:
                _boot_say(f"firm {firm_id}", "did", f"imported from {args.firms}")

        # **ONLY THE ONES THAT DIFFER.** `firm_set` reports everything it was
        # handed, so passing the whole block made an idempotent re-run print
        # "did ... 12 fields" when it had changed nothing -- and `did` against
        # `ok` is the entire signal of a command you are meant to be able to
        # run twice. Compared here rather than in `firm_set`, which is a
        # setter and is right to write what it is told.
        current = conn.execute("SELECT * FROM firm WHERE firm_id=?",
                               (firm_id,)).fetchone()
        differs = {}
        for key, value in firm_rules.items():
            if key not in control.FIRM_SETTABLE:
                continue
            was = current[key] if current is not None and key in current.keys() else None
            try:
                same = was is not None and float(was) == float(value)
            except (TypeError, ValueError):
                same = str(was) == str(value)
            if not same:
                differs[key] = value
        if not differs:
            _boot_say("firm rules", "ok", "all match operator.yaml")
        elif args.dry_run:
            _boot_say("firm rules", "skip",
                      f"would set {', '.join(sorted(differs))}")
        else:
            changed = control.firm_set(conn, firm_id, differs)
            if changed.get("ok"):
                _boot_say("firm rules", "did", ", ".join(sorted(differs)))
            else:
                _boot_say("firm rules", "FAIL", changed.get("error", ""))

        # 3, 4 and 5, ONCE PER ACCOUNT.
        for entry in accounts:
            login = entry["login"]
            phase = entry.get("phase") or "eval1"
            risk = float(entry.get("risk_pct") or 1.0)
            node_id = entry["node_id"]
            label = entry.get("label") or f"{entry['firm']}-{login}"
            print(f"\n  -- {label}   login {login}, MT5-{entry['terminal']}, "
                  f"node {node_id} --")

            # 3. THE ACCOUNT.
            row = conn.execute(
                "SELECT account_id FROM prop_account "
                "WHERE broker_login=? AND closed_at IS NULL", (login,)).fetchone()
            if row:
                account_id = int(row["account_id"])
                _boot_say("account", "ok", f"is account {account_id}")
            elif args.dry_run:
                account_id = None
                _boot_say("account", "skip", f"would add at {phase}, risk {risk}%")
            else:
                added = control.account_add(
                    conn, firm_id=entry["firm"], login=login,
                    server=entry.get("server") or "", label=label, phase=phase,
                    starting_balance=entry.get("starting_balance"),
                    fee=entry.get("fee"), risk_pct=risk, actor=ACTOR)
                if not added["ok"]:
                    _boot_say("account", "FAIL", added["error"])
                    return 1
                account_id = int(added["account_id"])
                _boot_say("account", "did",
                          f"account {account_id}, start "
                          f"{added['starting_balance']:,.0f}, risk {risk}%")
                if added.get("warning"):
                    _boot_say("firm ceiling", "WARN", added["warning"])

            # 4. THE SEAT. Routing goes to SEATS, so an unseated account is a
            #    live evaluation nothing is sent to -- bound, online, silent.
            if account_id is None:
                _boot_say("seat", "skip", "no account yet")
            elif fleet.is_factory_account(conn, account_id):
                # **A FACTORY ACCOUNT HOLDS NO SEAT, AND THAT IS NOT AN
                # OVERSIGHT.** `router.evaluate` gives it a clause of its own:
                # it skips seating, the ladder rung and the duty cycle,
                # because all three answer "how do I share one signal across
                # many accounts" and the factory has one. `control.seat`
                # refuses it outright. Caught by dry-running this against a
                # snapshot of the live database, where it read "would seat at
                # eval2" against an account that must never be seated -- in a
                # real run that is a refusal, which is correct and also looks
                # exactly like a broken install.
                _boot_say("seat", "ok",
                          "not seated -- a Funding Factory account, which "
                          "skips the ladder by design")
            else:
                held = conn.execute(
                    "SELECT phase, seat_index FROM occupancy WHERE account_id=? "
                    "AND to_seq IS NULL", (account_id,)).fetchone()
                if held:
                    _boot_say("seat", "ok",
                              f"{held['phase']} S{int(held['seat_index']) + 1}")
                elif args.dry_run:
                    _boot_say("seat", "skip", f"would seat at {phase}")
                else:
                    seated = control.seat(conn, account_id, phase, actor=ACTOR)
                    if not seated["ok"]:
                        _boot_say("seat", "FAIL", seated.get("error", ""))
                    else:
                        _boot_say("seat", "did",
                                  f"{phase} S{int(seated['seat_index']) + 1}, "
                                  f"first signal {seated.get('start_seq')}")

            # 5. THE BINDING. The node id must match the EA's `SLAVE_ID`
            #    exactly: an unknown id routes to nothing, which is the safe
            #    direction and also the silent one.
            bound = conn.execute("SELECT account_id FROM node WHERE node_id=?",
                                 (node_id,)).fetchone()
            if bound is None:
                _boot_say("node", "WARN",
                          f"{node_id} has never reported -- it appears by "
                          f"itself once the EA posts, then re-run this")
            elif bound["account_id"] is not None:
                _boot_say("node", "ok",
                          f"{node_id} bound to account {bound['account_id']}")
            elif args.dry_run or account_id is None:
                _boot_say("node", "skip", f"would bind {node_id} to {account_id}")
            else:
                res = fleet.bind_node(conn, node_id, account_id)
                if not res.get("ok", True):
                    _boot_say("node", "FAIL", res.get("error", ""))
                else:
                    _boot_say("node", "did", f"{node_id} bound to {account_id}")

        print()

        # 6. THE FACTORY POLICY -- the symbol map only.
        #
        #    **`execute` AND `require_confirm` ARE NOT TOUCHED HERE.** They
        #    ship False/True, which IS shadow mode, so the correct action is
        #    none at all. Asserted rather than set, so that a box which has
        #    already been taken live is reported and not quietly disarmed.
        pol = dict(hedger.policy(conn))
        if symbol_map and pol.get("symbol_map") != symbol_map:
            if args.dry_run:
                _boot_say("factory symbol map", "skip", f"would set {symbol_map}")
            else:
                res = factory.set_policy(conn, {"symbol_map": symbol_map},
                                         actor=ACTOR)
                if not res.get("ok", True):
                    _boot_say("factory symbol map", "FAIL",
                              res.get("reason") or res.get("error", ""))
                else:
                    _boot_say("factory symbol map", "did", symbol_map)
        else:
            _boot_say("factory symbol map", "ok", pol.get("symbol_map") or "(none)")

        shadow = (not pol.get("execute")) and bool(pol.get("require_confirm"))
        _boot_say("factory arming", "ok" if shadow else "WARN",
                  "SHADOW (execute=0, confirm=1)" if shadow else
                  f"execute={int(bool(pol.get('execute')))} "
                  f"confirm={int(bool(pol.get('require_confirm')))} "
                  "-- this box is NOT in shadow")

        if not args.dry_run:
            conn.commit()

        # 7. WHAT IS STILL MISSING. Printed rather than acted on: every item
        #    needs a human with a payment method, a phone or a legal identity.
        print("\nSTILL YOURS TO DO -- nothing here can be automated:")
        todo = []
        if conn.execute("SELECT COUNT(*) FROM hedge_account").fetchone()[0] == 0:
            todo.append("the hedge account appears BY ITSELF once the hedge "
                        "agent reports (factory._discover_hedge_account) -- "
                        "it is not added by hand")
        missing_firm = control.firm_list(conn)
        for entry in missing_firm:
            if entry["firm_id"] == firm_id and entry.get("unset"):
                todo.append(f"firm {firm_id} rules still unset: "
                            + ", ".join(entry["unset"][:6]))
                break
        if conn.execute("SELECT COUNT(*) FROM cash_flow WHERE kind='deposit'"
                        ).fetchone()[0] == 0:
            todo.append("no capital recorded -- `cash add --kind deposit "
                        "--amount N`, or every ROI figure has no denominator")
        todo.append("3-4 WEEKS OF SHADOW. The factory stays execute=0 until "
                    "you have read the numbers. There is no flag here that "
                    "changes that.")
        for item in todo:
            print(f"  - {item}")

    return 0


def _or_dash(value) -> str:
    """A number, or `-` when there is genuinely no answer rather than a zero."""
    return "-" if value is None else str(value)


def _operators_file() -> Path | None:
    root = paths.checkout()
    return None if root is None else root / "operator" / "operators.yaml"


def cmd_operators(_args) -> int:
    """Every operator's fleet on one screen, from PULLED SNAPSHOTS.

    **IT MAKES NO NETWORK CALL AND HOLDS NO CREDENTIAL**, which is the whole
    reason it is shaped this way. The live alternatives both cost more than
    they are worth here: a browser-side switcher needs CORS on every box and a
    preflight on every request, and a server-side aggregator would have to hold
    every operator's dashboard key -- one credential that halts every fleet.
    `pull_db.ps1` already produces a detached copy, and `LiveView` already
    derives everything from a file, so this is the cheapest honest answer to
    "how are my fleets doing", which is not a two-second-poll question.

    A snapshot that cannot be read is REPORTED AND SKIPPED, never fatal: one
    stale or half-copied file must not hide the fleets that are fine.
    """
    target = _operators_file()
    if target is None or not target.is_file():
        print("no operators.yaml at the checkout root.\n\n"
              "It lists the operators whose snapshots to read. Copy the "
              "example and fill it in:\n\n    cp operator/operators.example.yaml "
              "operators.yaml\n\nThen pull each one with "
              "src/tradesync/live/pull_db.ps1 -VpsHost <host> -Out <path>.")
        return 1

    import yaml
    with target.open(encoding="utf-8") as handle:
        listed = (yaml.safe_load(handle) or {}).get("operators") or []
    if not listed:
        print("operator/operators.yaml lists no operators.")
        return 1

    root = paths.checkout()
    print(f"  {len(listed)} operator(s), from snapshots on disk\n")
    header = (f"  {'operator':<12}{'accounts':>9}{'signals':>9}"
              f"{'overlap':>9}{'eff':>6}{'available':>13}  snapshot")
    print(header)
    print("  " + "-" * (len(header) - 2))

    totals = {"accounts": 0, "available": 0.0}
    overlaps = []
    for entry in listed:
        name = str((entry or {}).get("id") or "?")
        rel = str((entry or {}).get("db") or "")
        path_ = (root / rel) if rel and root else None
        if path_ is None or not path_.is_file():
            print(f"  {name:<12}{'-- no snapshot at ' + (rel or '<unset>'):>46}")
            continue
        try:
            # Read-only and detached: never `_ensure`, which would migrate
            # somebody else's copy. `uri=True` is what makes `mode=ro` mean it.
            conn = sqlite3.connect(f"file:{path_}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                stats = control.overlap(conn)
                book = control.bankroll(conn)
                live = conn.execute("SELECT COUNT(*) FROM prop_account "
                                    "WHERE closed_at IS NULL").fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:                      # noqa: BLE001
            print(f"  {name:<12}  unreadable: {str(exc)[:52]}")
            continue

        # **None IS A REAL ANSWER HERE AND MUST NOT BE FORMATTED AS A NUMBER.**
        # `control.overlap` returns None for both figures on a fleet that has
        # taken no signals -- there are no pairs, so there is no overlap, which
        # is not the same as an overlap of 0. A new operator's first snapshot
        # is exactly that fleet, and `f"{None:>9}"` raises, so the one command
        # for looking at a fleet that has just been set up died on it.
        overlaps.append(stats["avg_pairwise_overlap"])
        totals["accounts"] += int(live)
        totals["available"] += float(book["available"])
        print(f"  {name:<12}{live:>9}{stats['signals']:>9}"
              f"{_or_dash(stats['avg_pairwise_overlap']):>9}"
              f"{_or_dash(stats['effective_accounts']):>6}"
              f"{book['available']:>13,.2f}  {rel}")

    print("  " + "-" * (len(header) - 2))
    print(f"  {'TOTAL':<12}{totals['accounts']:>9}{'':>9}{'':>9}{'':>6}"
          f"{totals['available']:>13,.2f}")

    # **THE UNION IS NOT THE AVERAGE, AND THIS DOES NOT PRETEND IT IS.**
    # Overlap is a pairwise measure over accounts that share a trade stream;
    # two operators placing their own trades share none, so there is no
    # cross-fleet pair to measure and a combined figure would be invented.
    # The per-fleet numbers above are the real ones. This line exists so that
    # the question is answered rather than left looking unanswered.
    if len(overlaps) > 1:
        print("\n  No combined overlap figure: each operator trades their own "
              "signals, so\n  there are no cross-fleet pairs to measure. The "
              "fleets are independent by\n  construction -- which is the point "
              "(docs/plans/scaling/profile_layer_plan.md section 4).")
    return 0


# ---------------------------------------------------------------------------
# safety  (Phase 4)
# ---------------------------------------------------------------------------

def _halt_lines(state: dict) -> None:
    """PURE ASCII, like the news section and for the same reason: a Windows
    terminal is cp1252 and `print("⛔")` raises there, so the one command an
    operator reaches for in an emergency would die on its own banner."""
    if state["halted"]:
        print(f"  STOPPED  since {str(state['at'])[:19]}  by {state['by'] or '-'}")
        print(f"           reason: {state['reason'] or '-'}")
    else:
        print("  RUNNING  the fleet is copying normally")


def cmd_halt(args) -> int:
    """The emergency stop. Stops the fleet TAKING trades; never closes one."""
    with get_db() as conn:
        _ensure(conn)
        if args.status:
            _halt_lines(control.halt_state(conn))
            return 0
        result = (control.unhalt(conn, ACTOR) if args.off
                  else control.halt(conn, args.reason, ACTOR))
        if not result["ok"]:
            print(result["error"], file=sys.stderr)
            return 1
        conn.commit()

    _halt_lines(result)
    if args.off:
        if result.get("already"):
            print("  (it was not halted)")
        else:
            print("  Instructions withdrawn by the halt are NOT given back -- a")
            print("  withdrawal is final for that signal. The fleet resumes on the")
            print("  master's next trade.")
        return 0

    if result.get("already"):
        print("  (already halted; the reason and the time above are the FIRST press)")
    for w in result["withdrawn"]:
        seen = "delivered" if w["delivered"] else "not yet collected"
        print(f"  pulled   {w['symbol']} #{w['master_ticket']}  "
              f"{w['label'] or w['account_id']} on {w['node_id']}  ({seen})")
    if not result["withdrawn"]:
        print("  nothing was in flight to withdraw")
    if result["stay_open"]:
        print(f"  STILL IN THE MARKET: {len(result['stay_open'])} open position(s).")
        print("  A halt is an ENTRY gate. It does not close anything, and the master's")
        print("  own close, its SL/TP changes and a stop-out all still reach the fleet.")
        for p in result["stay_open"]:
            print(f"      {p['symbol']} #{p['master_ticket']}  "
                  f"{p['label'] or p['account_id']}  {p['volume']} lots  "
                  f"floating {p['last_profit']:+.2f}")
    else:
        print("  the fleet is flat")
    return 0


def cmd_alerts(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        rows = control.alerts(conn, args.severity)
    if not rows:
        print("  no open alerts")
        return 0
    for a in rows:
        seen = f" (x{a['seen_count']})" if a["seen_count"] > 1 else ""
        pushed = "" if a["notified_at"] else "  [not pushed]"
        print(f"  {a['severity'].upper():<9}{a['kind']:<22}"
              f"account {a['account_id'] or '-'}  since {a['raised_at']}{seen}{pushed}")
        if args.verbose and a["detail"]:
            print(f"      {a['detail'][:400]}")
    return 0


def _mins(seconds: int) -> str:
    """A countdown a person can read at a glance, which "4271 seconds" is not."""
    seconds = int(seconds)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    if seconds >= 86400:
        return f"{sign}{seconds // 86400}d {seconds % 86400 // 3600}h"
    return f"{sign}{seconds // 3600:d}h {seconds % 3600 // 60:02d}m" \
        if seconds >= 3600 else f"{sign}{seconds // 60:d}m {seconds % 60:02d}s"


def cmd_notify(args) -> int:
    """The channel: what is queued, what failed, and the daily report.

    **Pure ASCII in this section**, the same rule the news one follows: a
    Windows console is cp1252 and `print("⛔")` raises there, so the one
    command an operator would reach for when the channel looks wrong would die
    on its own output.
    """
    with get_db() as conn:
        _ensure(conn)

        if args.action == "digest":
            day = notify.push_digest(conn, args.day, weekly=args.weekly,
                                     if_due=args.if_due)
            if day is None:
                # The hourly timer, on one of the twenty-three hours that are
                # not the reset hour. Silence is the correct output.
                return 0
            conn.commit()
            sent = notify.drain(conn)
            conn.commit()
            print(f"  report for {day} queued ({sent} message(s) delivered)")
            if args.show:
                import re as _re
                print()
                body = notify.digest_body(conn, day, weekly=args.weekly)
                print(_re.sub(r"<[^>]+>", "", body))
            return 0

        if args.action == "drain":
            sent = notify.drain(conn, passes=args.passes)
            conn.commit()
            print(f"  {sent} message(s) delivered")
            return 0

        if args.action == "test":
            row = notify.enqueue(
                conn, "test", f"test:{now()}", notify.TOPIC_ALERTS, "info",
                notify.block("the reference architecture channel test", [
                    notify.RULE,
                    "If you can read this, the bot token, the chat id",
                    "and the topic are all correct.",
                ], notify.link_to()))
            conn.commit()
            if row is None:
                print("  could not write the outbox row -- see the log")
                return 1
            sent = notify.drain(conn)
            conn.commit()
            state = conn.execute(
                "SELECT state, error FROM notification WHERE notification_id=?",
                (row,)).fetchone()
            print(f"  {state['state']}"
                  + (f" -- {state['error']}" if state["error"] else "")
                  + (f" ({sent} delivered)" if sent else ""))
            return 0 if state["state"] in ("sent", "edited") else 1

        if args.action == "settings":
            changes = {}
            if args.activity is not None:
                changes["notify_activity_enabled"] = 1 if args.activity else 0
            for flag, column in (("min_severity", "notify_min_severity"),
                                 ("coalesce", "notify_coalesce_seconds"),
                                 ("rate", "notify_rate_per_minute"),
                                 ("digest_hour", "notify_digest_hour_utc")):
                value = getattr(args, flag)
                if value is not None:
                    changes[column] = value
            if args.escalate is not None:
                changes["notify_escalate_minutes"] = json.dumps(
                    [int(x) for x in args.escalate])
            if changes:
                # The settings live on `fleet_policy`, so changing one
                # supersedes the policy exactly as a seat count does.
                result = control.policy_set(conn, changes, actor=args.actor)
                if not result.get("ok"):
                    print(f"  {result['error']}")
                    return 1
                conn.commit()
            cfg = notify._policy_settings(conn)
            print("  the channel")
            print(f"    configured        {'yes' if notify.configured() else 'NO'}"
                  f"   (TRADESYNC_TELEGRAM_BOT_TOKEN / _CHAT_ID)")
            print(f"    alerts topic      "
                  f"{notify.ALERT_THREAD or 'general thread (unset)'}")
            print(f"    activity feed     "
                  f"{'on' if cfg['notify_activity_enabled'] else 'off'}")
            print(f"    min severity      {cfg['notify_min_severity']}")
            print(f"    coalesce window   {cfg['notify_coalesce_seconds']}s")
            print(f"    rate limit        {cfg['notify_rate_per_minute']}/min")
            print(f"    escalate after    "
                  f"{', '.join(str(m) + 'm' for m in cfg['escalate_minutes']) or 'never'}")
            hour = cfg["notify_digest_hour_utc"]
            # Computed before the f-string: a replacement field spanning
            # lines is 3.12 syntax, and this package claims >=3.11.
            when = ("follows the firm (%02d:00)" % notify.digest_hour(conn)
                    if hour < 0 else "%02d:00 UTC" % hour)
            print(f"    daily report at   {when}")
            return 0

        rows = conn.execute(
            "SELECT * FROM notification ORDER BY notification_id DESC LIMIT ?",
            (args.limit,)).fetchall()
        health = notify.health(conn)
        print(f"  channel {health['status']} -- "
              f"{health['queued']} queued, {health['failed']} failed")
        if not rows:
            print("  nothing has been written to the outbox yet")
            return 0
        print()
        print(f"  {'id':>5}  {'when':<19}  {'state':<7}  {'topic':<8}  "
              f"{'sev':<8}  key")
        for row in rows:
            print(f"  {row['notification_id']:>5}  {str(row['created_at'])[:19]:<19}  "
                  f"{row['state']:<7}  {row['topic']:<8}  {row['severity']:<8}  "
                  f"{row['dedupe_key']}")
            if row["error"]:
                print(f"         {row['error'][:90]}")
        return 0


def cmd_news(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        if args.action == "refresh":
            result = control.news_refresh(conn, args.days)
            if not result.get("ok"):
                print(f"  {result['error']}")
                return 1
            print(f"  calendar refreshed: {result['added']} new, "
                  f"{result['updated']} updated, {result['withdrawn']} withdrawn "
                  f"({result['seen']} events on the feed)")
            return 0

        if args.action == "settings":
            changes = {}
            for flag, column in (("enabled", "news_guard_enabled"),
                                 ("flatten", "news_flatten_enabled"),
                                 ("restricted", "news_restricted_only")):
                value = getattr(args, flag)
                if value is not None:
                    changes[column] = 1 if value else 0
            for flag, column in (("block_lead", "news_block_lead_minutes"),
                                 ("block_tail", "news_block_tail_minutes"),
                                 ("flatten_lead", "news_flatten_lead_minutes")):
                value = getattr(args, flag)
                if value is not None:
                    if value < 0:
                        print(f"  --{flag.replace('_', '-')} cannot be negative")
                        return 1
                    changes[column] = value
            if args.instruments is not None:
                changes["news_instruments"] = list(args.instruments)
            if not changes:
                print("  nothing to change. `news list` shows what is in force.")
                return 1
            result = control.policy_set(conn, changes)
            if not result.get("ok"):
                print(f"  {result['error']}")
                return 1
            conn.commit()
            print(f"  policy {result['policy_id']} is now in force")
            for key in sorted(changes):
                print(f"    {key} = {result['settings'][key]}")
            print("\n  Superseded rather than edited, so every decision already made "
                  "keeps\n  the policy_id that says what the guard was doing at the time.")
            return 0

        if args.action == "ignore":
            result = control.news_ignore(conn, args.event, not args.unmute, args.note)
            if not result.get("ok"):
                print(f"  {result['error']}")
                return 1
            verb = "muted" if result["ignored"] else "un-muted"
            print(f"  {verb}: {result['title']}")
            print("  It is the operator's flag and a refresh never overwrites it.")
            return 0

        if args.action == "blackout":
            if args.clear:
                result = control.news_blackout_clear(conn, args.event)
                if not result.get("ok"):
                    print(f"  {result['error']}")
                    return 1
                print(f"  manual blackout {args.event} lifted")
                return 0
            result = control.news_blackout(conn, args.start, args.end,
                                           args.note or "manual blackout")
            if not result.get("ok"):
                print(f"  {result['error']}")
                return 1
            print(f"  blackout {result['from']} -> {result['to']} (event "
                  f"{result['news_id']})")
            print("  Manual windows take no lead or tail -- you typed the one you meant.")
            return 0

        try:
            result = control.news_list(conn, args.days)
        except control.router.NoPolicy as error:
            # A setup state, not a fault. `refresh` above deliberately works
            # without one -- pulling the calendar before the fleet exists is the
            # sensible order -- so this is the only action that needs a policy.
            print(f"  {error}")
            return 1

    state = result["state"]
    if not state["enabled"]:
        print("  THE NEWS GUARD IS OFF. Nothing below stops a trade.")
        print("  Turn it on from the News tab, or:")
        print("    fleetctl.py news settings --on\n")
    else:
        phase = {"clear": "CLEAR", "blocking": "BLOCKING",
                 "blackout": "BLACKOUT"}.get(state["phase"], state["phase"].upper())
        print(f"  {phase}", end="")
        window = state["window"]
        if window:
            titles = ", ".join(e["title"] for e in window["events"])
            print(f" -- {titles}")
            print(f"    window {window['from']}Z -> {window['to']}Z"
                  f"   ({_mins(window['seconds_left'])} left)")
            print(f"    positions had to be out by {window['flatten_at']}Z")
        else:
            print(" -- nothing is stopping a trade right now")
    nxt = state["next"]
    if nxt:
        print(f"\n  NEXT: {nxt['title']}  [{nxt['impact']}]  {nxt['instrument']}")
        print(f"    at {nxt['at_utc']}Z, in {_mins(nxt['in_seconds'])}")
        print(f"    routing stops {nxt['block_at']}Z  |  positions out "
              f"{nxt['flatten_at']}Z  |  clear {nxt['clear_at']}Z")
    else:
        print("\n  NEXT: nothing on the calendar. Run `news refresh`.")
    if state["stale"]:
        print(f"\n  ! last refreshed {state['last_refresh']} -- an event added or "
              "moved since\n    then is not known here.")

    # ASCII markers, not the page's emoji. A terminal on Windows is cp1252 and
    # printing one raises UnicodeEncodeError there -- so the one command an
    # operator would reach for while a release approached would die on its own
    # legend. The page keeps the glyphs; it is UTF-8 by declaration.
    print(f"\n{'when (UTC)':<21}{'impact':<9}{'instrument':<34}{'':<5}title")
    for e in result["events"]:
        mark = "STOP" if e["blacks_out"] else ("mute" if e["ignored"] else "")
        print(f"{e['at_utc'][:19]:<21}{e['impact']:<9}{e['instrument'][:32]:<34}"
              f"{mark:<5}{e['title']}  [{e['news_id']}]")
    print("\n  STOP: blacks the fleet out   mute: muted by you   blank: on the "
          "calendar, not matched")

    if result["recent"]:
        print("\n  WITHDRAWN BEFORE A RELEASE (what the guard actually did):")
        for w in result["recent"][:10]:
            print(f"    {w['withdrawn_at'][:19]}  {w['label']}  "
                  f"#{w['master_ticket']} {w['symbol']}")
    return 0


def cmd_recon(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        rows = control.reconciliations(conn, args.account, args.limit)
    if not rows:
        print("  nothing reconciled yet -- it happens on every /slaves/sync")
        return 0
    print(f"{'acct':<6}{'when':<28}{'ours':>12}{'broker':>12}{'delta':>10}"
          f"{'open':>6}{'orph':>6}  verdict")
    for r in rows:
        def num(v, w=12): return f"{v:>{w},.2f}" if v is not None else f"{'-':>{w}}"
        print(f"{r['account_id']:<6}{r['at_ts'][:26]:<28}{num(r['our_balance'])}"
              f"{num(r['broker_balance'])}{num(r['balance_delta'], 10)}"
              f"{r['broker_open_count']:>6}{r['orphan_count']:>6}  {r['verdict']}")
    print("\n  Drift is a QUALITY metric before it is a fault: an inferred close "
          "carries\n  no commission and no swap, so a small persistent delta measures "
          "how much of\n  the record is approximate. `executions/history` shows "
          "close_source per trade.")
    return 0


def cmd_lock(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        control.lock(conn, args.account, args.reason, ACTOR)
        conn.commit()
    print(f"  account {args.account} locked: {args.reason}")
    print("  It keeps its seat and its history; it just stops being offered trades.")
    return 0


def cmd_unlock(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = control.unlock(conn, args.account, ACTOR)
        conn.commit()
    print(f"  account {args.account} "
          f"{'unlocked' if result['was_locked'] else 'was not locked'}")
    return 0


def cmd_payout(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        if args.action == "request":
            result = control.payout_request(conn, args.account, args.amount,
                                            args.note, ACTOR)
            conn.commit()
            print(f"  payout {result['payout_id']} requested: {result['amount']:,.2f}")
            print("  NOT in the bankroll yet -- record it with `payout receive` when the "
                  "money\n  actually arrives. The simulator locks profit instantly; "
                  "reality does not.")
            return 0

        if args.action == "receive":
            result = control.payout_receive(conn, args.payout, args.amount, args.fee,
                                            args.reference, ACTOR)
            if not result["ok"]:
                print(result["error"], file=sys.stderr)
                return 1
            conn.commit()
            print(f"  payout {args.payout} {result['status']}: {result['received']:,.2f}"
                  + (f" less {args.fee:,.2f} fee" if args.fee else ""))
            return 0

        if args.action == "deny":
            result = control.payout_deny(conn, args.payout, args.reason, ACTOR)
            if not result["ok"]:
                print(result["error"], file=sys.stderr)
                return 1
            conn.commit()
            print(f"  payout {args.payout} DENIED: {args.reason}")
            return 0

        rows = control.payout_list(conn)
    if not rows:
        print("  no payouts recorded")
        return 0
    print(f"{'id':<5}{'account':<24}{'requested':>12}{'received':>12}  status")
    for r in rows:
        got = f"{r['received_amount']:>12,.2f}" if r["received_amount"] is not None else f"{'-':>12}"
        print(f"{r['payout_id']:<5}{(r['label'] or r['account_id'])[:23]:<24}"
              f"{r['requested_amount']:>12,.2f}{got}  {r['status']}")
    return 0


def cmd_audit(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        rows = control.audit_log(conn, args.limit)["audit"]
    if not rows:
        print("  nothing audited yet")
        return 0
    for r in rows:
        subject = f"{r['subject_type']}:{r['subject_id']}" if r["subject_type"] else ""
        print(f"  {r['at_ts'][:19]}  {r['actor']:<14}{r['action']:<18}{subject:<22}"
              f"{r['after_json'] or ''}")
    return 0


def cmd_trades(args) -> int:
    """The master's trades with the fleet's answer under each one.

    Indented under its trade rather than in a flat table, because the flat
    version is what the operator was already assembling by eye out of
    `/executions/history` and `routing recent`.
    """
    with get_db() as conn:
        _ensure(conn)
        view = control.trade_history(conn, limit=args.limit, account_id=args.account,
                                     symbol=args.symbol, status=args.status)
    if not view["trades"]:
        print("  no trades recorded")
        return 0

    for trade in view["trades"]:
        seq = "—" if trade["seq"] is None else trade["seq"]
        totals = trade["totals"]
        print(f"\nseq {seq}  #{trade['master_ticket']}  {trade['symbol']:<10}"
              f"{trade['side']:<12}@ {trade['price']:<12}"
              f"sl {trade['sl'] or '—'}  tp {trade['tp'] or '—'}  {trade['status']}"
              f"  ({trade['received_at'] or ''})")
        print(f"    {totals['copied']} copied / {totals['skipped']} skipped · "
              f"{totals['executed']} opened · {totals['closed']} closed · "
              f"net {totals['net_pnl']:,.2f}"
              + (f" · floating {totals['floating']:,.2f}" if totals["open"] else ""))
        for leg in trade["legs"]:
            head = (f"    a{leg['account_id']:<3}{(leg['label'] or '')[:16]:<18}"
                    f"{leg['phase'] or '-'}·{leg['seat_index']}  "
                    f"{leg['decision']:<5}{leg['reason']:<22}")
            if not leg["execution_id"]:
                print(head)
                continue
            money = (f"{leg['net_pnl']:>10,.2f} net" if leg["closed_at"]
                     else f"{leg['last_profit']:>10,.2f} floating")
            print(head + f"{leg['exec_volume']} lots @ {leg['exec_price']}  "
                         f"#{leg['slave_ticket']}  {leg['exec_status']:<8}{money}"
                  + (f"  R {leg['r_multiple']:.2f}" if leg["r_multiple"] is not None else "")
                  + (f"  ({leg['close_source']})" if leg["closed_at"] else ""))

    stats = view["stats"]
    print(f"\n{view['total']} signal(s) match; showing {len(view['trades'])}. "
          f"{stats['copied'] or 0} copied, {stats['skipped'] or 0} skipped, "
          f"{stats['winners'] or 0}W/{stats['losers'] or 0}L, "
          f"net {stats['net_pnl'] or 0:,.2f}"
          + (f", avg R {stats['avg_r']:.2f}" if stats["avg_r"] is not None else ""))
    if view["orphans"]:
        print(f"\n⚠ {len(view['orphans'])} execution(s) match no signal -- the copier "
              f"opened a position it cannot attribute to a master trade, and the "
              f"account draws a SKIP on a trade it took:")
        for orphan in view["orphans"]:
            print(f"    exec {orphan['execution_id']}  {orphan['slave_id']}  "
                  f"master #{orphan['master_ticket']}  {orphan['symbol']}  "
                  f"{orphan['opened_at']}")
    return 0


def cmd_bankroll(_args) -> int:
    with get_db() as conn:
        _ensure(conn)
        book = control.bankroll(conn)
        ledger = fleet.cash_ledger(conn, limit=15)

    # Two figures answering two questions, printed apart so they are not read as
    # one: `net` is whether the strategy made money, `available` is whether you
    # can buy the next evaluation.
    print(f"  AVAILABLE  {book['available']:>14,.2f}   what is left to spend")
    print(f"  NET        {book['net']:>14,.2f}   payouts received less fees paid")
    print()
    print(f"    capital in    {book['deposited']:>12,.2f}")
    print(f"    withdrawn     {book['withdrawn']:>12,.2f}")
    print(f"    fees paid     {book['fees_paid']:>12,.2f}   "
          f"({book['fee_count']} evaluation(s))")
    print(f"    received      {book['received']:>12,.2f}")
    if book["adjustments"]:
        print(f"    adjustments   {book['adjustments']:>12,.2f}")
    roi = "-" if book["roi_pct"] is None else f"{book['roi_pct']:.1f}%"
    print(f"    ROI           {roi:>12}")

    if ledger:
        print("\n  RECENT MOVEMENTS")
        for row in ledger:
            who = f"acct {row['account_id']}" if row["account_id"] else ""
            print(f"    {row['at_ts'][:19]}  {row['kind']:<12}"
                  f"{row['amount']:>12,.2f}  →{row['running']:>12,.2f}  {who}")

    if book["deposited"] == 0:
        print("\nNo capital recorded, so there is no budget to spend against. "
              "Put your starting money in with `cash add --kind deposit --amount N`.")
    if book["fees_paid"] == 0:
        print("\nNo evaluation fees recorded. Fees are the denominator of every "
              "ROI figure -- give each account a --fee when you add it.")
    return 0


def cmd_rehearse(args) -> int:
    """Fire made-up trades through the real router, to watch the system work.

    Not the simulator -- `simulate.py` answers whether the structure pays a
    losing trader. This answers whether YOUR fleet is wired up: does an account
    promote when it clears its target, does its seat free, does the account
    behind it take that seat.
    """
    with get_db() as conn:
        _ensure(conn)

        if args.clear:
            removed = rehearse.clear(conn, reset=not args.keep_accounts)
            conn.commit()
            print(f"  removed {removed['signals']} rehearsal signal(s), "
                  f"{removed['executions']} execution(s), "
                  f"{removed['decisions']} decision(s), "
                  f"{removed['payouts']} payout(s)")
            if removed.get("reset"):
                seats = removed["reset"]["reseated"]
                print(f"  reset {removed['reset']['accounts']} account(s) to eval1 "
                      f"and re-seated {len(seats)}:")
                for account_id, seat, start_seq in seats:
                    print(f"    account {account_id} -> eval1 seat {seat}, "
                          f"first trade at seq {start_seq}")
            print("  Real trading history is untouched.")
            return 0

        real = rehearse.is_dirty(conn)
        if real and not args.force:
            print(f"this database holds {real} REAL signal(s). Rehearsal rows would sit "
                  "beside them in\nthe record the ROI is measured against. Use a copy, "
                  "or pass --force.", file=sys.stderr)
            return 1

        if args.run:
            results = rehearse.session(conn, args.run, args.win_rate,
                                       args.win or 1.5, args.loss or 1.0, args.seed)
            conn.commit()
            events = [(r["seq"], o) for r in results for o in r["outcomes"] if o["event"]]
            took = sum(len(r["took"]) for r in results)
            print(f"  {args.run} trade(s) at {args.win_rate:.0f}% win rate; "
                  f"{took} account-trade(s) taken")
            for seq, outcome in events:
                print(f"    seq {seq:>4}  account {outcome['account_id']}  "
                      f"{outcome['before']:,.0f} -> {outcome['after']:,.0f}  "
                      f"{outcome['event']}")
            if not events:
                print("    nothing passed or blew up -- try more trades, or a bigger --win")
        else:
            if args.win is None and args.loss is None:
                print("give it an outcome: --win 1.5 or --loss 1.0", file=sys.stderr)
                return 2
            pct = args.win if args.win is not None else -abs(args.loss)
            result = rehearse.fire(conn, pct)
            conn.commit()
            print(f"  seq {result['seq']}: {pct:+.2f}% to {len(result['took'])} account(s) "
                  f"{result['took']}")
            for reason, count in sorted(result["tally"].items()):
                print(f"    {reason:<24}{count:>4}")
            for outcome in result["outcomes"]:
                line = (f"    account {outcome['account_id']}  "
                        f"{outcome['before']:,.0f} -> {outcome['after']:,.0f}")
                print(line + (f"  {outcome['event']}" if outcome["event"] else ""))

    print("\n  fleetctl.py account list      -- where everyone is now")
    print("  fleetctl.py policy show       -- who holds which seat")
    return 0


# ---------------------------------------------------------------------------
# factory -- the Funding Factory: sequential hedged challenges upstream of the
# ladder. Same rule as everything above: the operations live in `factory.py` and
# `hedger.py`, and this only formats them for a terminal.
# ---------------------------------------------------------------------------

def cmd_factory_recon(args) -> int:
    """Multi-hedge Phase 0 item 4, from a terminal and from the timer.

    PURE ASCII, like the news and notify sections: a Windows console is
    cp1252 and the one command an operator reaches for when the numbers
    look wrong must not die on its own output.
    """
    with get_db() as conn:
        _ensure(conn)
        out = factory.record_reconciliation(conn, actor=args.actor)
        # **`get_db` ROLLS BACK WHAT IT IS NOT TOLD TO KEEP**, by design --
        # a handler that raises mid-write must not carry its statements
        # into the next request on that thread. The first run of this
        # command printed "streak 1 clean day" and stored nothing, which
        # is the worst shape the mistake can take: a gate that reads
        # satisfied and is counting from zero.
        conn.commit()

    print("\nLEDGER RECONCILIATION  " + out["day"])
    for c in out["detail"]:
        mark = "ok  " if c["ok"] else "FAIL"
        print(f"  {mark}  {c['invariant']:<4} {c['check']}")
        if c["detail"]:
            print(f"          {c['detail']}")
    print(f"\n  verdict   {out['verdict'].upper()}"
          f"   ({out['checks'] - out['failures']}/{out['checks']} checks)")
    print(f"  worst     {out['worst']:,.4f}")
    print(f"  streak    {out['streak']} clean day(s) in a row")
    if out["streak"] >= 14:
        print("            -- the Phase 1 gate is open")
    else:
        print(f"            -- Phase 1 needs 14; {14 - out['streak']} to go")
    return 0 if out["verdict"] == "clean" else 1


def cmd_factory_status(_args) -> int:
    with get_db() as conn:
        _ensure(conn)
        st = factory.state(conn)

    L, pol, eff = st["lineage"], st["policy"], st["effectiveness"]
    r = st["readiness"]

    print("\nFUNDING FACTORY")
    print(f"  mode            {'LIVE' if pol['execute'] else 'shadow'}"
          f"{'  (confirm required)' if pol['require_confirm'] else ''}")
    print(f"  hedge ratio     {pol['hedge_ratio']:.2f}")
    print(f"  phase 0 ready   {'YES' if r['ready'] else 'not yet -- ' + r['why_not']}")

    if L is None:
        print("\n  nothing on the line.")
        print("    fleetctl.py factory open --firm <firm_id>")
    else:
        print(f"\n  ON THE LINE   account {L['account_id']}  ({L['firm_id']})")
        print(f"    stage         {L['stage']}   target {L['target_pct']:.1f}%  "
              f"max loss {L['max_loss_pct']:.2f}%")
        print(f"    equity        {L['equity']:,.2f} of {L['starting_balance']:,.0f}")
        print(f"    to target     {L['to_target_pct']:.2f}%        "
              f"to max loss  {L['to_max_loss_pct']:.2f}%")
        print(f"    sunk cost     {L['sunk_cost']:,.2f}")
        print(f"    K (hedge $/1%) {L['k_per_percent']:.2f}   "
              f"-> a {L['max_loss_pct']:.0f}% fall returns "
              f"{L['k_per_percent'] * L['max_loss_pct']:,.2f}")
        # The line the whole model exists to make true, and the three legs
        # it is made of -- the first of which was missing entirely until
        # 4 Nov 2026. See `factory.state`.
        print(f"    recovered     {L['recovered_if_it_fails_now']:,.2f}"
              f"   = {L['recovered_banked']:,.2f} banked"
              + (f" + {L['recovered_unrealised']:,.2f} open"
                 if L.get("recovered_unrealised") else "")
              + f" + {L['recovered_to_come']:,.2f} still to fall")
        print(f"    NET if it fails now   {L['net_if_it_fails_now']:+,.2f}"
              f"   <- should read ~0")
        print(f"    mandate       v{L['mandate_version']}"
              f"{'  REVOKED' if L['revoked'] else ''}")
        print(f"    friction      lambda_exec {L['lambda_exec'] * 100:.2f}%  "
              f"lambda_basis {L['lambda_basis'] * 100:.2f}%  "
              f"allowance {L['friction_allowance']:.3f}")

    if st["pairs"]:
        print(f"\n  LIVE PAIRS ({len(st['pairs'])})")
        for q in st["pairs"]:
            basis = ("  —" if q["basis_points"] is None
                     else f"{q['basis_points']:5.0f} pts")
            print(f"    prop {q['prop_ticket']}  hedge {q['hedge_ticket'] or '—'}  "
                  f"{q['prop_side'] or '?'}->{q['hedge_side'] or '?'}  "
                  f"{(q['lots'] or 0):.2f} lots  basis {basis}  {q['state']}")

    if st["roles"]:
        print("\n  AGENTS")
        for n in st["roles"]:
            link = "linked" if n["session_alive"] else "NO MT5 LINK"
            print(f"    {n['node_id']:<14} {n['role']:<6} {n['status']:<8} {link:<12}"
                  f" unsent {n['outbox_unsent'] or 0}")
    else:
        print("\n  AGENTS  none has reported yet")

    print(f"\n  EFFECTIVENESS   {eff['settled']} settled "
          f"({eff['graduated']} passed / {eff['blown']} blown)")
    if eff["settled"]:
        # **`break_even_pass_rate` IS NULLABLE AND THIS LINE CRASHED ON IT.**
        # `hedger.effectiveness` returns None until a lineage has actually
        # PASSED, because p* compares the blown branch against the graduated
        # one and only one of them has ever happened -- null rather than 0.0
        # on purpose, since a zero here reads as "the hedge never pays".
        # `eff["settled"]` is not the guard for it: the live box has 1 settled
        # and 0 graduated, so this printed the whole report and then died with
        # `TypeError: unsupported operand type(s) for *: 'NoneType' and 'int'`
        # -- found on 2026-11-22 by running it.
        #
        # The page has always handled it (`eff.break_even_pass_rate == null`
        # draws the explanation instead) and `checks/factorycheck.py` asserts
        # the None. So this was the browser being right and the CLI being
        # wrong -- the inverse of the CLI-only half-shipping this repo has a
        # rule against, and worse here, because the CLI is the surface that
        # still works when the box cannot be reached from a browser.
        p_star = eff["break_even_pass_rate"]
        if p_star is None:
            breakeven = ("break-even n/a  (needs a lineage that PASSED to "
                         "compare against -- nothing has yet)")
        else:
            breakeven = f"break-even {p_star * 100:.1f}%  (the hedge wins BELOW this)"
        print(f"    pass rate     {eff['pass_rate'] * 100:.1f}%     {breakeven}")
        print(f"    net hedged    {eff['net_hedged']:+,.2f}     "
              f"unhedged {eff['net_unhedged']:+,.2f}")
        print(f"    {eff['verdict']}")
    return 0


def cmd_factory_open(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = factory.open_lineage(
            conn, {"firm_id": args.firm, "fee": args.fee, "label": args.label,
                   "broker_login": args.login, "broker_server": args.server},
            actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    print(f"lineage {result['account_id']} open on {args.firm}")
    print(f"  fee {result['fee']:,.2f}  ->  sunk {result['sunk_cost']:,.2f}")
    print(f"  K {result['k_per_percent']:.2f} $/1%   "
          f"a full max-loss returns {result['expected_fail_gain']:,.2f}")
    print(f"  passing this stage costs {result['expected_pass_cost']:,.2f}")
    return 0


def cmd_factory_edit(args) -> int:
    """Repair what was typed wrong at purchase. The fee re-derives K."""
    body = {}
    for key, value in (("fee", args.fee), ("label", args.label),
                       ("broker_login", args.login), ("broker_server", args.server),
                       ("note", args.note)):
        if value is not None:
            body[key] = value
    if args.account:
        body["account_id"] = args.account
    with get_db() as conn:
        _ensure(conn)
        result = factory.edit_lineage(conn, body, actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    print(f"lineage {result['account_id']} edited")
    for key, value in result["changed"].items():
        was = result["was"].get(key)
        print(f"  {key}: {was!r} -> {value!r}" if was is not None
              else f"  {key}: {value!r}")
    if "k_per_percent" in result:
        print(f"  K re-frozen at {result['k_per_percent']:.2f} $/1%  "
              f"(mandate v{result['mandate_version']}) - agents pick it up on "
              f"their next refresh")
    return 0


def cmd_factory_delete(args) -> int:
    """Erase a lineage that should never have existed.

    NOT the same as `advance blown`, which records a challenge bought and lost
    and counts it in the pass rate. This says it was never real.
    """
    with get_db() as conn:
        _ensure(conn)
        preview = factory.delete_lineage_preview(conn, args.account)
        if not preview.get("ok"):
            print("refused:", preview.get("reason") or preview.get("error"))
            return 1
        account_id = preview["account_id"]
        print(f"account {account_id}  {preview['label']}  ({preview['phase']})")
        print(f"  hedge pairs {preview['hedge_pairs']}   "
              f"net {preview['net_result']:+,.2f}   payouts {preview['payout']:,.2f}")
        for row in preview["destroys"]:
            print(f"  - {row['rows']:>5} {row['table']:<20} {row['why']}")
        if not preview["destroys"]:
            print("  nothing else references it")
        if not args.confirm:
            print(f"\nrerun with --confirm {account_id} to delete it.")
            print("  a lineage that really was bought and lost should be settled "
                  "with `factory advance blown`, not deleted.")
            return 1

        result = factory.delete_lineage(
            conn, {"account_id": account_id, "confirm": args.confirm,
                   "force": args.force}, actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    print(f"deleted account {result['account_id']} "
          f"({result['rows_deleted']} rows)")
    return 0


def cmd_factory_advance(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = factory.advance(conn, {"outcome": args.outcome,
                                        "login": args.login,
                                        "server": args.server}, actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    if args.outcome == "blown":
        print(f"account {result['account_id']} blown at {result['stage']}")
        print(f"  lineage net {result['net_result']:+,.2f}   <- should be ~0")
        print("  fleetctl.py factory open --firm <firm_id>   -- next challenge")
    else:
        print(f"account {result['account_id']}  {result['from']} -> {result['to']}")
        print(f"  that stage cost the hedge {result['booked_pass_cost']:,.2f}")
        print(f"  sunk now {result['sunk_cost']:,.2f}  ->  K {result['k_per_percent']:.2f}")
    return 0


def cmd_factory_graduate(args) -> int:
    with get_db() as conn:
        _ensure(conn)
        result = factory.graduate(conn, {"gross": args.gross, "net": args.net},
                                  actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    print(f"account {result['account_id']} graduated -- banked {result['net']:,.2f}")
    print(f"  lineage net {result['net_result']:+,.2f}")
    print("  it is now RISK-FREE capital and has left the factory.")
    print("  seat it on the ladder when you are ready:")
    print(f"    fleetctl.py seat --account {result['account_id']} --phase funded")
    print("  fleetctl.py factory open --firm <firm_id>   -- next challenge")
    return 0


def cmd_factory_policy(args) -> int:
    body = {k: v for k, v in {
        "hedge_ratio": args.ratio, "execute": args.execute,
        "require_confirm": args.confirm, "symbol_map": args.symbol_map,
        "basis_alert_points": args.basis_alert,
        "max_hedge_lots": args.max_lots, "deadman_seconds": args.deadman,
        "note": args.note,
    }.items() if v is not None}

    with get_db() as conn:
        _ensure(conn)
        if not body:
            pol = hedger.policy(conn)
            print("\nFACTORY POLICY  v%s" % pol.get("version", "-"))
            for k in sorted(pol):
                if k != "version":
                    print(f"  {k:<26} {pol[k]}")
            return 0
        result = factory.set_policy(conn, body, actor=args.actor)
        if not result.get("ok"):
            print("refused:", result.get("reason") or result.get("error"))
            return 1
        conn.commit()
    print(f"policy v{result['version']} written")
    if result["policy"]["execute"]:
        print("  EXECUTE IS ON -- the hedge agent will place real orders")
    return 0


def cmd_factory_mandate(_args) -> int:
    """What the hedge agent would be told right now. The first thing to check
    when an agent says it is refusing to hedge."""
    with get_db() as conn:
        _ensure(conn)
        every = hedger.mandates(conn)
    if not every:
        print("no mandate: no factory lineage is open")
        return 0
    for m in every:
        _print_mandate(m)
    return 0


def _print_mandate(m: dict) -> None:
    print(f"lineage {m['lineage_id']}")
    for k in ("lineage_id", "stage", "k_per_percent",
              "hedge_ratio", "max_hedge_lots", "version", "ttl_seconds",
              "symbol_map", "revoked", "execute", "require_confirm"):
        print(f"  {k:<18} {m[k]}")


# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="group", required=True)

    # **parents[1] IS the tradesync package, so naming it again was a level
    # too many.** These two defaults read `parents[1] / "tradesync" / "config"`,
    # correct while the package sat at the repo root and `src/tradesync/
    # tradesync/config` after the move. Only the DEFAULTS were wrong, so every
    # caller that passes --dir or --file kept working and no check noticed.
    firm = sub.add_parser("firm").add_subparsers(dest="action", required=True)
    imp = firm.add_parser("import", help="seed firms from the simulator's YAML")
    imp.add_argument("--dir", default=str(Path(__file__).resolve().parents[1]
                                          / "config" / "firms"))
    imp.set_defaults(func=cmd_firm_import)

    fset = firm.add_parser("set", help="set the live-only rules and terms")
    fset.add_argument("--firm", required=True)
    for name, kind in FIRM_SETTABLE.items():
        fset.add_argument(f"--{name.replace('_', '-')}", dest=name, type=kind, default=None)
    fset.set_defaults(func=cmd_firm_set)

    # The eight required numbers have no sane default: a fail line guessed on
    # your behalf reads healthy right up until the firm closes the account.
    fadd = firm.add_parser("add", help="a firm is a RULE SET -- a different "
                                       "challenge is a different firm")
    fadd.add_argument("--firm", required=True, help="the id every account points at")
    fadd.add_argument("--label")
    for name in control.REQUIRED_FIRM_FIELDS:
        fadd.add_argument(f"--{name.replace('_', '-')}", dest=name, type=float,
                          required=True)
    for name, kind in FIRM_SETTABLE.items():
        if name in control.REQUIRED_FIRM_FIELDS or name == "label":
            continue
        fadd.add_argument(f"--{name.replace('_', '-')}", dest=name, type=kind,
                          default=None)
    fadd.set_defaults(func=cmd_firm_add)

    fdel = firm.add_parser("delete", help="only one nothing was bought from")
    fdel.add_argument("--firm", required=True)
    fdel.set_defaults(func=cmd_firm_delete)

    firm.add_parser("list").set_defaults(func=cmd_firm_list)

    account = sub.add_parser("account").add_subparsers(dest="action", required=True)
    add = account.add_parser("add")
    add.add_argument("--firm", required=True)
    add.add_argument("--login", required=True)
    add.add_argument("--server", required=True)
    add.add_argument("--label")
    add.add_argument("--external-ref", dest="external_ref")
    add.add_argument("--phase", default="eval1", choices=list(hedger.STAGES))
    add.add_argument("--starting-balance", dest="starting_balance", type=float)
    add.add_argument("--currency", default="USD")
    add.add_argument("--purchased-at", dest="purchased_at")
    add.add_argument("--reference")
    add.add_argument("--note")
    add.add_argument("--fee", type=float,
                     help="what you actually PAID for it, in account currency. "
                          "Booked as a cash_flow at purchase. The firm's eval_fee "
                          "is a list price and knows nothing about your discount")
    add.add_argument("--charge-fee", dest="charge_fee", action="store_true",
                     help="book the firm's list eval_fee instead of naming one")
    add.add_argument("--risk", type=float, default=control.DEFAULT_RISK_PCT,
                     help="percent of balance one trade may lose "
                          f"(default {control.DEFAULT_RISK_PCT})")
    add.set_defaults(func=cmd_account_add)

    alist = account.add_parser("list")
    alist.add_argument("--all", action="store_true", help="include closed accounts")
    alist.set_defaults(func=cmd_account_list)

    arisk = account.add_parser("risk", help="what one trade on it may lose, in percent")
    arisk.add_argument("--account", type=int, required=True)
    arisk.add_argument("--risk", type=float, required=True)
    arisk.set_defaults(func=cmd_account_risk)

    abase = account.add_parser(
        "rebaseline",
        help="accept the current record-versus-broker gap as known, and clear the alert")
    abase.add_argument("--account", type=int, required=True)
    abase.set_defaults(func=cmd_account_rebaseline)

    aset = account.add_parser("set", help="correct anything typed wrong at purchase")
    aset.add_argument("--account", type=int, required=True)
    aset.add_argument("--firm", dest="firm_id", help="move it to a different firm")
    aset.add_argument("--label")
    aset.add_argument("--login", dest="broker_login")
    aset.add_argument("--server", dest="broker_server")
    aset.add_argument("--currency")
    aset.add_argument("--external-ref", dest="external_ref")
    aset.add_argument("--note")
    aset.add_argument("--phase", choices=list(hedger.STAGES),
                      help="a CORRECTION — use `promote` for a pass the firm granted")
    aset.add_argument("--starting-balance", dest="starting_balance", type=float)
    aset.set_defaults(func=cmd_account_set)

    arenum = account.add_parser("renumber",
                                help="compact the ids to 1..N, in label order")
    arenum.add_argument("--order", type=int, nargs="+",
                        help="account ids in the order you want them numbered")
    arenum.add_argument("--force", action="store_true",
                        help="renumber even though the fleet has traded")
    arenum.set_defaults(func=cmd_accounts_renumber)

    acred = account.add_parser("credentials",
                               help="re-point an account at the broker account a pass issued")
    acred.add_argument("--account", type=int, required=True)
    acred.add_argument("--login")
    acred.add_argument("--server")
    acred.set_defaults(func=cmd_account_credentials)

    aclose = account.add_parser("close")
    aclose.add_argument("--account", type=int, required=True)
    aclose.add_argument("--reason", required=True,
                        choices=["blown", "passed", "paid_out", "retired"])
    aclose.set_defaults(func=cmd_account_close)

    adel = account.add_parser("delete",
                              help="erase an account and everything referencing it "
                                   "-- use `close` for one that really traded")
    adel.add_argument("--account", type=int, required=True)
    adel.add_argument("--confirm", help="the account id again. Without it this "
                                        "only prints what would be destroyed")
    adel.set_defaults(func=cmd_account_delete)

    node = sub.add_parser("node").add_subparsers(dest="action", required=True)
    node.add_parser("list").set_defaults(func=cmd_node_list)
    bind = node.add_parser("bind")
    bind.add_argument("--node", required=True)
    bind.add_argument("--account", type=int, required=True)
    bind.add_argument("--force", action="store_true")
    bind.set_defaults(func=cmd_node_bind)
    forget = node.add_parser("forget", help="remove a terminal that is not coming "
                                            "back; its trades and telemetry stay")
    forget.add_argument("--node", required=True)
    forget.add_argument("--force", action="store_true",
                        help="a node that is still ONLINE re-registers on its next "
                             "sync, so this does not make a running EA go away")
    forget.set_defaults(func=cmd_node_forget)

    cash = sub.add_parser("cash").add_subparsers(dest="action", required=True)
    cadd = cash.add_parser("add")
    cadd.add_argument("--kind", required=True, choices=list(control.CASH_KINDS),
                      help="deposit/withdrawal are YOUR capital moving; the rest "
                           "are the strategy's own flows")
    cadd.add_argument("--amount", type=float, required=True)
    cadd.add_argument("--account", type=int)
    cadd.add_argument("--firm")
    cadd.add_argument("--currency", default="USD")
    cadd.add_argument("--at")
    cadd.add_argument("--reference")
    cadd.add_argument("--note")
    cadd.set_defaults(func=cmd_cash_add)

    sub.add_parser("bankroll").set_defaults(func=cmd_bankroll)

    policy = sub.add_parser("policy").add_subparsers(dest="action", required=True)
    pimp = policy.add_parser("import", help="make the simulator's defaults.yaml live")
    pimp.add_argument("--file", default=str(Path(__file__).resolve().parents[1]
                                            / "config" / "defaults.yaml"))
    pimp.set_defaults(func=cmd_policy_import)
    policy.add_parser("show").set_defaults(func=cmd_policy_show)

    news_p = sub.add_parser(
        "news", help="the news guard: what is coming, and what it will stop")
    news_p.add_argument("action", nargs="?", default="list",
                        choices=["list", "refresh", "settings", "ignore", "blackout"])
    news_p.add_argument("--days", type=int, default=14,
                        help="how far ahead to list or pull (the feed caps at 14)")
    news_p.add_argument("--event", type=int, help="a news_id, from the list")
    news_p.add_argument("--unmute", action="store_true",
                        help="with `ignore`: put a muted event back in force")
    news_p.add_argument("--note")
    news_p.add_argument("--start", help="with `blackout`: ISO UTC start")
    news_p.add_argument("--end", help="with `blackout`: ISO UTC end")
    news_p.add_argument("--clear", action="store_true",
                        help="with `blackout`: lift the one named by --event")
    # The settings live on `fleet_policy`, so changing one supersedes the policy
    # exactly as a seat count does -- which is what keeps every routing decision
    # able to say whether the guard was on when it was made.
    news_p.add_argument("--on", dest="enabled", action="store_true", default=None)
    news_p.add_argument("--off", dest="enabled", action="store_false")
    news_p.add_argument("--flatten", dest="flatten", action="store_true", default=None,
                        help="close open positions before a release (default on)")
    news_p.add_argument("--no-flatten", dest="flatten", action="store_false")
    news_p.add_argument("--block-lead", type=int, metavar="MIN",
                        help="stop routing this long before a release")
    news_p.add_argument("--block-tail", type=int, metavar="MIN",
                        help="resume this long after it")
    news_p.add_argument("--flatten-lead", type=int, metavar="MIN",
                        help="be out of the market this long before it")
    news_p.add_argument("--instruments", nargs="*", metavar="TAG",
                        help="the feed's instrument tags to guard; none = all of them")
    news_p.add_argument("--all-events", dest="restricted", action="store_false",
                        default=None, help="guard every event, not only restricted ones")
    news_p.set_defaults(func=cmd_news)

    notify_p = sub.add_parser(
        "notify", help="the Telegram channel: the outbox, a test send, the report")
    notify_p.add_argument("action", nargs="?", default="list",
                          choices=["list", "settings", "test", "drain", "digest"])
    notify_p.add_argument("--limit", type=int, default=25)
    notify_p.add_argument("--passes", type=int, default=1)
    notify_p.add_argument("--day", help="with `digest`: a trading day, YYYY-MM-DD")
    notify_p.add_argument("--weekly", action="store_true",
                          help="with `digest`: the week ending on --day")
    notify_p.add_argument("--if-due", dest="if_due", action="store_true",
                          help="with `digest`: post only at the reset hour, for "
                               "the day that just ended. What the timer runs.")
    notify_p.add_argument("--show", action="store_true",
                          help="with `digest`: print it here as well as sending it")
    notify_p.add_argument("--on", dest="activity", action="store_true", default=None,
                          help="turn the trade feed on (alerts are never gated)")
    notify_p.add_argument("--off", dest="activity", action="store_false")
    notify_p.add_argument("--min-severity", dest="min_severity",
                          choices=["info", "warn", "critical"])
    notify_p.add_argument("--coalesce", type=int, metavar="SEC")
    notify_p.add_argument("--rate", type=int, metavar="PER_MIN")
    notify_p.add_argument("--escalate", nargs="*", type=int, metavar="MIN",
                          help="re-push an uncleared critical after these many "
                               "minutes; none disables escalation")
    notify_p.add_argument("--digest-hour", dest="digest_hour", type=int, metavar="UTC",
                          help="-1 follows the firm's own daily reset hour")
    notify_p.set_defaults(func=cmd_notify)

    seat = sub.add_parser("seat", help="give an account a seat, on the ladder")
    seat.add_argument("--account", type=int, required=True)
    seat.add_argument("--phase", required=True, choices=list(hedger.STAGES))
    seat.set_defaults(func=cmd_seat)

    unseat = sub.add_parser("unseat",
                            help="take an account out of the rotation and free its seat")
    unseat.add_argument("--account", type=int, required=True)
    # `stood_down` is the ordinary reason and was the one word missing: the other
    # four all describe an evaluation that ENDED, and the common case -- swapping
    # a live account out so a demo terminal can take the seat -- is none of them.
    # It is also what the fleet table sends, and two surfaces with two
    # vocabularies for one column is how a calendar bar ends up unexplainable.
    unseat.add_argument("--reason", default="stood_down",
                        choices=["stood_down", "blown", "promoted",
                                 "paid_out", "retired"])
    unseat.set_defaults(func=cmd_unseat)

    promote = sub.add_parser("promote", help="record a firm's pass and re-seat")
    promote.add_argument("--account", type=int, required=True)
    promote.add_argument("--to", required=True, choices=["eval2", "funded"])
    promote.add_argument("--reason", default="eval1_passed")
    promote.add_argument("--evidence", help="email id, statement file, screenshot")
    # A pass issues a NEW broker account. Ours keeps its id -- that is what
    # carries the seat and the history -- but the books underneath it change.
    promote.add_argument("--login", help="the NEW broker login the firm issued")
    promote.add_argument("--server", help="its broker server, if that changed too")
    promote.set_defaults(func=cmd_promote)

    sub.add_parser("overlap", help="how much of the fleet is really one account")\
       .set_defaults(func=cmd_overlap)

    boot = sub.add_parser("bootstrap", help="seed a virgin database from "
                                            "operator.yaml, in the one correct "
                                            "order (policy FIRST)")
    boot.add_argument("--dry-run", action="store_true",
                      help="print the plan and change nothing")
    boot.add_argument("--defaults", default=str(
        Path(__file__).resolve().parents[1] / "config" / "defaults.yaml"),
        help="the simulator defaults the fleet policy comes from")
    boot.add_argument("--firms", default=str(
        Path(__file__).resolve().parents[1] / "config" / "firms"),
        help="where the firm YAML lives")
    boot.set_defaults(func=cmd_bootstrap)

    who = sub.add_parser("operator", help="who this database belongs to")
    who.add_argument("--id", help="set it (a short slug); omit to show it")
    who.set_defaults(func=cmd_operator)

    sub.add_parser("operators", help="every operator's fleet, from pulled "
                                     "snapshots -- no network, no keys")\
       .set_defaults(func=cmd_operators)

    trades = sub.add_parser("trades", help="the master's trades, with what each "
                                           "account did about them")
    trades.add_argument("--limit", type=int, default=20)
    trades.add_argument("--account", type=int, help="only trades this account was part of")
    trades.add_argument("--symbol")
    trades.add_argument("--status", choices=["open", "closed", "cancelled", "expired"])
    trades.set_defaults(func=cmd_trades)

    halt = sub.add_parser("halt", help="EMERGENCY STOP -- the fleet copies nothing")
    halt.add_argument("--off", action="store_true",
                      help="clear the halt and let the fleet trade again")
    halt.add_argument("--status", action="store_true",
                      help="report the switch without touching it")
    halt.add_argument("--reason", default="manual",
                      help="why, for the audit log and the page")
    halt.set_defaults(func=cmd_halt)

    alerts = sub.add_parser("alerts", help="live conditions, most severe first")
    alerts.add_argument("--severity", choices=["info", "warn", "critical"])
    alerts.add_argument("--verbose", "-v", action="store_true")
    alerts.set_defaults(func=cmd_alerts)

    recon = sub.add_parser("recon", help="broker versus our record")
    recon.add_argument("--account", type=int)
    recon.add_argument("--limit", type=int, default=20)
    recon.set_defaults(func=cmd_recon)

    lock = sub.add_parser("lock", help="stop routing to one account")
    lock.add_argument("--account", type=int, required=True)
    lock.add_argument("--reason", default="manual")
    lock.set_defaults(func=cmd_lock)

    unlock = sub.add_parser("unlock")
    unlock.add_argument("--account", type=int, required=True)
    unlock.set_defaults(func=cmd_unlock)

    payout = sub.add_parser("payout", help="request / receive / deny / list payouts")
    payout.add_argument("action", nargs="?", default="list",
                        choices=["list", "request", "receive", "deny"])
    payout.add_argument("--account", type=int)
    payout.add_argument("--payout", type=int)
    payout.add_argument("--amount", type=float)
    payout.add_argument("--fee", type=float)
    payout.add_argument("--reason")
    payout.add_argument("--reference")
    payout.add_argument("--note")
    payout.set_defaults(func=cmd_payout)

    audit = sub.add_parser("audit", help="every override, and who made it")
    audit.add_argument("--limit", type=int, default=50)
    audit.set_defaults(func=cmd_audit)

    rehearse = sub.add_parser(
        "rehearse", help="fire made-up trades through the real router, to watch it work")
    rehearse.add_argument("--win", type=float, metavar="PCT",
                          help="a winner worth +PCT%% to each account that took it")
    rehearse.add_argument("--loss", type=float, metavar="PCT", help="a loser worth -PCT%%")
    rehearse.add_argument("--run", type=int, metavar="N",
                          help="fire N trades instead of one, at --win-rate")
    rehearse.add_argument("--win-rate", type=float, default=45.0,
                          help="percent of the N that win (default 45)")
    rehearse.add_argument("--seed", type=int, help="make a --run reproducible")
    rehearse.add_argument("--clear", action="store_true",
                          help="delete every rehearsal row, leaving real history alone")
    rehearse.add_argument("--keep-accounts", action="store_true",
                          help="with --clear: delete the trades but leave phases and "
                               "balances where they ended up")
    rehearse.add_argument("--force", action="store_true",
                          help="rehearse even though this database holds real signals")
    rehearse.set_defaults(func=cmd_rehearse)

    # ---- factory ----------------------------------------------------------
    fac = sub.add_parser(
        "factory",
        help="the Funding Factory: one hedged challenge at a time, upstream of "
             "the ladder").add_subparsers(dest="action", required=True)

    fstat = fac.add_parser("status", help="what is on the line, and is it working")
    fstat.set_defaults(func=cmd_factory_status)

    frec = fac.add_parser(
        "recon", help="recompute the ledger from the pair rows and compare "
                      "(multi-hedge Phase 0 item 4)")
    frec.add_argument("--actor", default="operator")
    frec.set_defaults(func=cmd_factory_recon)

    fopen = fac.add_parser("open", help="buy a challenge and freeze K for phase 1")
    fopen.add_argument("--firm", required=True,
                       help="the firm row whose numbers ARE the stage parameters")
    fopen.add_argument("--fee", type=float,
                       help="what you actually PAID; defaults to the firm's list price")
    fopen.add_argument("--label")
    fopen.add_argument("--login", help="broker login, if the credentials have arrived")
    fopen.add_argument("--server")
    fopen.add_argument("--actor", default="operator")
    fopen.set_defaults(func=cmd_factory_open)

    fedit = fac.add_parser(
        "edit", help="correct the fee, label or login on an OPEN lineage")
    fedit.add_argument("--account", type=int,
                       help="defaults to the lineage that is live")
    fedit.add_argument("--fee", type=float,
                       help="what you ACTUALLY paid; this re-derives K")
    fedit.add_argument("--label")
    fedit.add_argument("--login", help="broker login, once the email arrives")
    fedit.add_argument("--server")
    fedit.add_argument("--note")
    fedit.add_argument("--actor", default="operator")
    fedit.set_defaults(func=cmd_factory_edit)

    fdel = fac.add_parser(
        "delete",
        help="erase a lineage opened by mistake. NOT the same as blown, which "
             "records a real loss and counts in the pass rate")
    fdel.add_argument("--account", type=int,
                      help="defaults to the lineage that is live")
    fdel.add_argument("--confirm",
                      help="the account id, typed back. Without it this only previews")
    fdel.add_argument("--force", action="store_true",
                      help="delete even though a payout was received")
    fdel.add_argument("--actor", default="operator")
    fdel.set_defaults(func=cmd_factory_delete)

    fadv = fac.add_parser("advance", help="a stage ended: passed, or blown")
    fadv.add_argument("outcome", choices=["passed", "blown"])
    fadv.add_argument("--login", help="the NEW credentials a pass usually issues")
    fadv.add_argument("--server")
    fadv.add_argument("--actor", default="operator")
    fadv.set_defaults(func=cmd_factory_advance)

    fgrad = fac.add_parser(
        "graduate",
        help="take the first payout; the account leaves the factory for the ladder")
    fgrad.add_argument("--gross", type=float)
    fgrad.add_argument("--net", type=float, help="what actually landed, after the split")
    fgrad.add_argument("--actor", default="operator")
    fgrad.set_defaults(func=cmd_factory_graduate)

    fpol = fac.add_parser("policy", help="show, or append a new version")
    fpol.add_argument("--ratio", type=float,
                      help="hedge ratio: 1.0 full cover, 0.5 the measured balance point")
    fpol.add_argument("--execute", type=int, choices=[0, 1],
                      help="1 lets the hedge agent place REAL orders")
    fpol.add_argument("--confirm", type=int, choices=[0, 1],
                      help="1 holds every hedge for a dashboard click")
    fpol.add_argument("--symbol-map", dest="symbol_map",
                      help="prop:hedge pairs, e.g. XAUUSD:XAUUSDm")
    # NO spread/slippage/commission flags, deliberately. Live friction is
    # MEASURED from real fills by the estimator (lambda_exec and lambda_basis) and
    # fed straight into K's denominator. Those three numbers are inputs to the
    # MQL5 BACKTEST, where there are no real fills to measure; configuring them
    # here would let a guess override the thing actually happening.
    fpol.add_argument("--basis-alert", dest="basis_alert", type=float)
    fpol.add_argument("--max-lots", dest="max_lots", type=float)
    fpol.add_argument("--deadman", type=float)
    fpol.add_argument("--note")
    fpol.add_argument("--actor", default="operator")
    fpol.set_defaults(func=cmd_factory_policy)

    fman = fac.add_parser("mandate",
                          help="what the hedge agent is told -- check this first "
                               "when it refuses to hedge")
    fman.set_defaults(func=cmd_factory_mandate)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
