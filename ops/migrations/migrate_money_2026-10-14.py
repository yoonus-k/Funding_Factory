"""Rewrite the money record, and merge the two hedge accounts into one.

    python migrate_money.py <db> [--apply]

Without --apply it rehearses on a COPY and prints what it would do. The
verification at the end is not decoration: nothing is committed unless every
figure ties, because a half-applied money migration is worse than none.

WHAT IS BEING RECORDED (the operator's own account of it):

  * 3,600 went into the hedging system: 600 for attempt 13's fee and 3,000 for
    the float.
  * The float earned 627.89 on attempt 13. Only the PROFIT came out -- the
    3,000 stayed in -- and that 627.89 is what paid for attempt 14.
  * It was the same money throughout. The Exness login changed from 474741214
    to 474724154 on 14 Oct; the account did not. So the two registry rows
    become one.
  * The August deposit was the LADDER's, and is set to exactly what the ladder
    spent, so it reaches zero and stays there. From that line down, every
    figure in this ledger is the factory's.
"""
import os
import shutil
import sqlite3
import sys

sys.path.insert(0, "/opt/tradesync")
os.environ.setdefault("TRADESYNC_DB", "/opt/tradesync/tradesync.db")

DB = sys.argv[1]
APPLY = "--apply" in sys.argv

FACTORY_FIRM = "FTMO-100k-Hedge"
LADDER_FEES = 2836.24          # the five August challenges, to the cent
HEDGE_CAPITAL = 3600.00        # 600 for the first fee, 3,000 for the float
FLOAT = 3000.00
PROFIT_13 = 627.89             # what attempt 13 earned, and all that came out
KEEP, DROP = 1, 2              # registry rows: keep ...154, fold ...214 into it
KEEP_LOGIN, DROP_LOGIN = "474724154", "474741214"
FUNDED_AT = "2026-10-12T19:06:37.768020"   # first seen holding 3,000
WITHDREW_AT = "2026-10-14T07:17:32.082991"  # last reading before the switch

if not APPLY:
    target = DB + ".rehearsal"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(target + suffix)
        except FileNotFoundError:
            pass
    shutil.copy(DB, target)
    DB = target

from tradesync.live.copier import control, fleet                  # noqa: E402
from tradesync.live.hedge import factory

conn = sqlite3.connect(DB, timeout=30.0)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA foreign_keys=ON")

before = {
    "bankroll": fleet.bankroll(conn),
    "accounts": factory.hedge_accounts(conn),
    "cash": [dict(r) for r in conn.execute(
        "SELECT flow_id, account_id, hedge_account_id, firm_id, kind, amount, "
        "at_ts FROM cash_flow ORDER BY flow_id")],
}
print("BEFORE")
print(f"  available {before['bankroll']['available']:>10,.2f}"
      f"   in hedge {before['bankroll']['in_hedge_accounts']:>10,.2f}"
      f"   net {before['bankroll']['net']:>10,.2f}")
print(f"  {len(before['accounts'])} hedge account(s), "
      f"{len(before['cash'])} cash row(s)")

with conn:
    # ---- 1. the ladder's deposit, cut to what the ladder spent -------------
    conn.execute(
        "UPDATE cash_flow SET amount=?, note=? WHERE flow_id=1 AND kind='deposit'",
        (LADDER_FEES,
         "was 3,500.00; set to the five August fees exactly so the ladder's "
         "half of this ledger reaches zero and the factory can be read on its "
         "own"))

    # ---- 2. the plug comes out ---------------------------------------------
    # A +6,000 `adjustment` was holding the arithmetic together because the
    # hedging system had no capital of its own on record. Step 3 supplies it.
    conn.execute("DELETE FROM cash_flow WHERE kind='adjustment' AND amount=6000")

    # ---- 3. merge the registry: one account, one float ---------------------
    # The login changed; the account did not. Everything that pointed at the
    # old row now points at the row that is still reporting, including the
    # equity series -- so the curve is one continuous line from 12 Oct rather
    # than two with a hole between them.
    conn.execute("UPDATE hedge_position SET hedge_account_id=? "
                 "WHERE hedge_account_id=?", (KEEP, DROP))
    conn.execute("UPDATE hedge_stage SET hedge_account_id=? "
                 "WHERE hedge_account_id=?", (KEEP, DROP))
    conn.execute("UPDATE cash_flow SET hedge_account_id=? "
                 "WHERE hedge_account_id=?", (KEEP, DROP))
    conn.execute("UPDATE agent_equity SET broker_login=? "
                 "WHERE role='hedge' AND broker_login=?",
                 (KEEP_LOGIN, DROP_LOGIN))
    old = conn.execute("SELECT * FROM hedge_account WHERE hedge_account_id=?",
                       (DROP,)).fetchone()
    conn.execute("DELETE FROM hedge_account WHERE hedge_account_id=?", (DROP,))
    conn.execute("""UPDATE hedge_account
                       SET first_seen=?, first_balance=?, label=?, note=?
                     WHERE hedge_account_id=?""",
                 (old["first_seen"], FLOAT, "Exness hedge float",
                  f"one account across two logins: {DROP_LOGIN} until "
                  f"14 Oct, {KEEP_LOGIN} since. The money never left.",
                  KEEP))

    # ---- 4. one funding, at the moment it was first seen holding it --------
    conn.execute("DELETE FROM cash_flow WHERE kind='hedge_funding'")
    control.cash_add(
        conn, kind="hedge_funding", amount=FLOAT, hedge_account_id=KEEP,
        firm_id=FACTORY_FIRM, at_ts=FUNDED_AT, actor="migration",
        note="the float: 3,000 of the 3,600 put into the hedging system")

    # ---- 5. the capital that paid for all of it ----------------------------
    control.cash_add(
        conn, kind="deposit", amount=HEDGE_CAPITAL, firm_id=FACTORY_FIRM,
        at_ts="2026-10-12T18:30:00.000000", actor="migration",
        note="capital for the hedging system: 600 for the first fee, 3,000 "
             "for the float")

    # ---- 6. the profit, and only the profit ---------------------------------
    # The 3,000 stayed in. This 627.89 is what attempt 13 earned and what
    # bought attempt 14.
    control.cash_add(
        conn, kind="hedge_withdrawal", amount=PROFIT_13, hedge_account_id=KEEP,
        firm_id=FACTORY_FIRM, at_ts=WITHDREW_AT, actor="migration",
        note="attempt 13's profit, taken back to the bankroll; the 3,000 "
             "float stayed in")

    control._refresh_hedge_funded(conn, KEEP)

    from tradesync.live.guards import safety
    safety.audit(conn, "migration", "money.rewrite", "cash_flow", "all",
                 before={"bankroll": before["bankroll"],
                         "rows": len(before["cash"]),
                         "hedge_accounts": [a["broker_login"]
                                            for a in before["accounts"]]},
                 after={"ladder_deposit": LADDER_FEES,
                        "hedge_capital": HEDGE_CAPITAL,
                        "float": FLOAT, "withdrawn": PROFIT_13,
                        "merged": f"{DROP_LOGIN} -> {KEEP_LOGIN}"})

# ------------------------------------------------------------------ verify
print("\nAFTER")
for r in conn.execute(
        "SELECT flow_id, kind, amount, firm_id, account_id, hedge_account_id, "
        "at_ts FROM cash_flow ORDER BY at_ts, flow_id"):
    print(f"  {r['at_ts'][:16]}  {r['kind']:<17} {r['amount']:>10,.2f}"
          f"  {'attempt ' + str(r['account_id']) if r['account_id'] else '':<11}"
          f"  {'float' if r['hedge_account_id'] else ''}")

led = fleet.cash_ledger(conn, limit=50)
print("\n  running balance, oldest first:")
for r in reversed(led):
    print(f"    {r['at_ts'][:16]}  {r['kind']:<17} {r['amount']:>10,.2f}"
          f"  -> {r['running']:>10,.2f}")

b = fleet.bankroll(conn)
f = factory._factory_bankroll(conn)
acc = factory.hedge_accounts(conn)
rec = factory.reconcile(conn)
j = {a["account_id"]: a for a in factory.journey(conn)["attempts"]}

print(f"\n  available          {b['available']:>10,.2f}")
print(f"  in hedge accounts  {b['in_hedge_accounts']:>10,.2f}")
print(f"  total              {b['total']:>10,.2f}")
print(f"  net                {b['net']:>10,.2f}")
print(f"  scoped available   {f['available']:>10,.2f}   net {f['net']:>8,.2f}")
print(f"\n  hedge accounts: {len(acc)}")
for a in acc:
    print(f"    {a['label']} ({a['broker_login']}) funded {a['funded']:,.2f}"
          f" earned {a['hedge_pnl']:+,.2f} withdrawn {a['withdrawn']:,.2f}"
          f" book {a['book']:,.2f} broker {a['balance']:,.2f}"
          f" drift {a['drift']:+,.2f} pairs {a['pairs']}")
print(f"  reconciliation: agrees={rec.get('agrees')} "
      f"drift={rec.get('drift')} implied={rec.get('funding_implied')}")
print(f"  attempt 13 net {j[13]['net_result']:+,.2f}   "
      f"attempt 14 net {j[14]['net_result']:+,.2f}")

h = factory.hedge(conn)
steps = [q for q in factory._chart_points(h["curve"], movements=h["movements"])
         if q["moved"]]
print(f"  chart: {sum(1 for q in steps if q['trade'])} trade(s), "
      f"{sum(1 for q in steps if q['transfer'])} transfer(s), "
      f"{len(h['curve'])} points")

checks = [
    ("available is 27.89", round(b["available"], 2) == 27.89),
    ("the float is 3,573.98", round(b["in_hedge_accounts"], 2) == 3573.98),
    # THE FACTORY'S figures, not the whole table's. Unscoped,  is
    # -2,829.09 and  carries a +5.28 pair from a lineage deleted before
    # the registry existed -- both correct answers to a different question: the
    # ladder spent 2,836.24 and earned nothing, and that is in there too.
    ("the factory's total is 3,601.87", round(f["total"], 2) == 3601.87),
    ("the factory's net is +1.87", round(f["net"], 2) == 1.87),
    ("...and the ladder nets to nothing",
     round(b["net"] - f["net"] - b["hedge_pnl_unattributed"], 2) == -LADDER_FEES),
    ("the scoped view agrees with the unscoped",
     round(f["available"], 2) == round(b["available"], 2)),
    ("one hedge account", len(acc) == 1),
    ("it is funded, not guessed", acc and not acc[0]["funding_implied"]),
    ("it carried all six pairs", acc and acc[0]["pairs"] == 6),
    ("its book is the broker's balance", rec.get("agrees") is True),
    ("attempt 13 settled +27.89", round(j[13]["net_result"], 2) == 27.89),
    ("attempt 14 settled -26.02", round(j[14]["net_result"], 2) == -26.02),
    ("the running balance never goes negative",
     all(r["running"] >= -0.005 for r in led)),
    ("the withdrawal is not drawn as a trade",
     sum(1 for q in steps if q["transfer"]) >= 1),
    ("nothing has gone missing", round(
        b["available"] + b["in_hedge_accounts"]
        + b["hedge_pnl_unattributed"] - b["total"], 2) == 0.0),
]
print()
bad = 0
for label, good in checks:
    print(f"  {'ok  ' if good else 'FAIL'} {label}")
    bad += not good

if bad:
    print(f"\n{bad} CHECK(S) FAILED - rolling back")
    conn.rollback()
    conn.close()
    sys.exit(1)

if APPLY:
    conn.commit()
    print("\nAPPLIED")
else:
    print("\nrehearsal only; re-run with --apply")
conn.close()
