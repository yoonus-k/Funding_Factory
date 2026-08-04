"""Round-trip fidelity for the SQLite run ledger.

`RunView` subclasses `WWASimulator` so a stored run answers the same `get_*`
calls as a live one. This asserts that literally: the derived frames must come
back identical, not merely similar. It also covers the schema-version guard, the
v2 → v3 migration and the cascade delete.

Writes to a temporary DB, never the repo copy.

    python checks/store.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DB = Path(tempfile.mkdtemp()) / "wwa.db"
os.environ["WWA_DB"] = str(DB)

import numpy as np  # noqa: E402

from checks.common import run  # noqa: E402  (one config definition for every check)
from wwa.store.ledger import SCHEMA_VERSION, RunStore, SchemaVersionError  # noqa: E402

checks: list[bool] = []


def same(name: str, actual, expected) -> None:
    if isinstance(actual, float) and isinstance(expected, float):
        ok = abs(actual - expected) < 1e-6
    else:
        ok = actual == expected
    checks.append(ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: {str(actual)[:70]}")


store = RunStore(DB)
print(f"db: {DB}  (schema v{SCHEMA_VERSION})\n")

print("== save two runs ==")
sim = run(11)
diag = sim.get_diagnostics()
run_id = store.save_run(sim, label="tier-grid baseline", metrics={
    "locked_payout_total": sim.get_state()["locked_payout_total"],
    "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
})
second_id = store.save_run(run(12, initial_accounts=1, max_concurrent_p1=1), label="sequential 1/1")
print(f"  saved {run_id[:8]} and {second_id[:8]}")

print("\n== list ==")
listing = store.list_runs()
print(listing[["label", "source", "seed", "steps", "status", "events", "accounts"]].to_string(index=False))
checks.append(len(listing) == 2)

print("\n== round-trip fidelity ==")
view = store.load_run(run_id)
same("trade events", len(sim.trade_events), len(view.trade_events))
same("cash events", len(sim.cash_events), len(view.cash_events))
same("equity events", len(sim.equity_events), len(view.equity_events))
same("accounts", len(sim.all_accounts()), len(view.all_accounts()))
same("steps", sim.steps, view.steps)
same("locked payout", sim.locked_payout_total, view.locked_payout_total)
same("config seed", sim.config.seed, view.config.seed)
same("config rr_max", sim.config.rr_max, view.config.rr_max)
same("config initial_accounts", sim.config.initial_accounts, view.config.initial_accounts)
same("unknown config fields", [], view.meta["unknown_config_fields"])

# The ladder must survive the round trip: purchased_step is what separates
# "bought" from "started", and without it every stored run looks simultaneous.
same("purchase steps", [a.purchased_step for a in sim.all_accounts()],
     [a.purchased_step for a in view.all_accounts()])
same("start steps", [a.start_step for a in sim.all_accounts()],
     [a.start_step for a in view.all_accounts()])

live_frame, stored_frame = sim.get_trades(), view.get_trades()
same("trade frame shape", live_frame.shape, stored_frame.shape)
same("trade frame dtypes", {}, {c: (str(live_frame[c].dtype), str(stored_frame[c].dtype))
                                for c in live_frame.columns if live_frame[c].dtype != stored_frame[c].dtype})
numeric = [c for c in live_frame.columns if live_frame[c].dtype.kind in "if"]
same("trade frame numerics", True, bool(np.allclose(
    live_frame[numeric].astype(float).fillna(0), stored_frame[numeric].astype(float).fillna(0))))
same("trade frame reasons", True, list(live_frame["reason"]) == list(stored_frame["reason"]))

live_grid, stored_grid = sim.get_tier_grid(gap_threshold=10), view.get_tier_grid(gap_threshold=10)
same("tier grid lanes", live_grid["lanes"], stored_grid["lanes"])
same("tier grid total steps", live_grid["total_steps"], stored_grid["total_steps"])
same("tier grid boxes", True, live_grid["boxes"].reset_index(drop=True).equals(
    stored_grid["boxes"].reset_index(drop=True)))
same("tier grid cells", True, live_grid["cells"].reset_index(drop=True).equals(
    stored_grid["cells"].reset_index(drop=True)))
same("tier grid rails", True, live_grid["rails"].reset_index(drop=True).equals(
    stored_grid["rails"].reset_index(drop=True)))

keys = ("entered", "passed_p1", "passed_p2", "blown_p1", "conserved")
same("funnel", {k: sim.get_funnel()[k] for k in keys}, {k: view.get_funnel()[k] for k in keys})
step = sim.current_step // 2
same("step slice", True, sim.get_step_slice(step).equals(view.get_step_slice(step)))
same("step slice at 0", True, sim.get_step_slice(0).equals(view.get_step_slice(0)))
same("pending frame", True, sim.get_pending().equals(view.get_pending()))
same("diagnostics realized R", round(sim.get_diagnostics()["realized_r_per_trade"], 9),
     round(view.get_diagnostics()["realized_r_per_trade"], 9))
same("diagnostics overlap", round(sim.get_diagnostics()["avg_lifetime_overlap"], 9),
     round(view.get_diagnostics()["avg_lifetime_overlap"], 9))

print("\n== read-only guard ==")
same("read_only flag", True, getattr(view, "read_only", False))
for method in ("step", "run_all"):
    try:
        getattr(view, method)()
        checks.append(False)
        print(f"  FAIL {method}() did not raise")
    except NotImplementedError:
        checks.append(True)
        print(f"  ok   {method}() refuses")

print("\n== delete cascades ==")
store.delete_run(second_id)
checks.append(len(store.list_runs()) == 1)
conn = sqlite3.connect(DB)
orphans = conn.execute(
    "SELECT COUNT(*) FROM trade_event WHERE run_id NOT IN (SELECT run_id FROM run)").fetchone()[0]
checks.append(orphans == 0)
print(f"  runs left: {len(store.list_runs())}, orphan trade rows: {orphans}")

print("\n== v2 -> v3 migration ==")
# Simulate an older file: drop the column and wind the version back.
conn.execute("ALTER TABLE account DROP COLUMN purchased_step;")
conn.execute("PRAGMA user_version=2;")
conn.commit()
conn.close()
RunStore(DB)  # migrates
conn = sqlite3.connect(DB)
version = conn.execute("PRAGMA user_version;").fetchone()[0]
columns = [row[1] for row in conn.execute("PRAGMA table_info(account);")]
same("version after migration", version, SCHEMA_VERSION)
same("purchased_step restored", True, "purchased_step" in columns)
same("old rows readable", True, len(RunStore(DB).load_run(run_id).all_accounts()) > 0)

print("\n== schema version guard ==")
conn.execute("PRAGMA user_version=999;")
conn.commit()
conn.close()
try:
    RunStore(DB)
    checks.append(False)
    print("  FAIL opened a mismatched schema")
except SchemaVersionError as exc:
    checks.append(True)
    print(f"  ok   refused: {str(exc)[:70]}...")

print("\n" + "=" * 60)
if all(checks):
    print("ALL STORE CHECKS PASSED")
    sys.exit(0)
print(f"{checks.count(False)} FAILURE(S)")
sys.exit(1)
