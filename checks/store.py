"""Round-trip fidelity for the SQLite run ledger.

`RunView` subclasses `Simulator` so a stored run answers the same `get_*`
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
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

DB = Path(tempfile.mkdtemp()) / "simulator.db"
os.environ["TRADESYNC_SIM_DB"] = str(DB)

import numpy as np  # noqa: E402

from checks.common import run  # noqa: E402  (one config definition for every check)
from tradesync.models.enums import Phase  # noqa: E402
from tradesync.store.ledger import SCHEMA_VERSION, RunStore, SchemaVersionError  # noqa: E402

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
run_id = store.save_run(sim, label="calendar baseline", metrics={
    "locked_payout_total": sim.get_state()["locked_payout_total"],
    "avg_lifetime_overlap": diag["avg_lifetime_overlap"],
})
second_id = store.save_run(run(12, initial_accounts=1, eval1_seats=1), label="sequential 1/1")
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

# The ladder and the seats must survive the round trip. `purchased_step` is what
# separates "bought" from "started" (without it every stored run looks
# simultaneous) and `seat` is what the calendar draws rows from.
#
# Keyed by account id, not positional: a live run holds accounts across three
# lists (`accounts` + the two queues) while a loaded one has them in one list
# ordered by id, so a positional compare fails on ordering alone.
def by_id(source, field):
    return {a.account_id: getattr(a, field) for a in source.all_accounts()}


for field in ("purchased_step", "start_step", "seat", "rotation_offset"):
    same(f"account.{field}", by_id(sim, field), by_id(view, field))

live_frame, stored_frame = sim.get_trades(), view.get_trades()
same("trade frame shape", live_frame.shape, stored_frame.shape)
same("trade frame dtypes", {}, {c: (str(live_frame[c].dtype), str(stored_frame[c].dtype))
                                for c in live_frame.columns if live_frame[c].dtype != stored_frame[c].dtype})
numeric = [c for c in live_frame.columns if live_frame[c].dtype.kind in "if"]
same("trade frame numerics", True, bool(np.allclose(
    live_frame[numeric].astype(float).fillna(0), stored_frame[numeric].astype(float).fillna(0))))
same("trade frame reasons", True, list(live_frame["reason"]) == list(stored_frame["reason"]))

# The calendar is the reason `occupancy` is a stored table rather than something
# re-derived: a seat's history across levels cannot be recovered from the trade
# log, so if this drifts the loaded run draws a different chart to the live one.
live_cal, stored_cal = sim.get_calendar(), view.get_calendar()
same("calendar seats", live_cal["seats"], stored_cal["seats"])
same("calendar total steps", live_cal["total_steps"], stored_cal["total_steps"])
same("calendar seating", True, live_cal["seating"].reset_index(drop=True).equals(
    stored_cal["seating"].reset_index(drop=True)))
same("calendar cells", True, live_cal["cells"].reset_index(drop=True).equals(
    stored_cal["cells"].reset_index(drop=True)))
same("seating frame", True, sim.get_seating().equals(view.get_seating()))
# Duty at every level: all three rotate now, so all three have to survive.
for probe in (0, sim.current_step // 2, sim.current_step - 1):
    for phase in Phase.ORDER:
        same(f"duty {phase} at {probe}", sim.get_duty(probe, phase), view.get_duty(probe, phase))
same("ladder frame", True, sim.get_ladder().equals(view.get_ladder()))

keys = ("entered", "passed_p1", "passed_p2", "blown_p1", "conserved")
same("funnel", {k: sim.get_funnel()[k] for k in keys}, {k: view.get_funnel()[k] for k in keys})
step = sim.current_step // 2
same("step slice", True, sim.get_step_slice(step).equals(view.get_step_slice(step)))
same("step slice at 0", True, sim.get_step_slice(0).equals(view.get_step_slice(0)))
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

print(f"\n== v2 -> v{SCHEMA_VERSION} migration ==")
# Simulate an older file: drop the newer columns and wind the version back.
conn.execute("ALTER TABLE account DROP COLUMN purchased_step;")
conn.execute("ALTER TABLE account DROP COLUMN seat;")
conn.execute("DROP TABLE occupancy;")
conn.execute("PRAGMA user_version=2;")
conn.commit()
conn.close()
RunStore(DB)  # migrates 2 -> 3 -> 4
conn = sqlite3.connect(DB)
version = conn.execute("PRAGMA user_version;").fetchone()[0]
columns = [row[1] for row in conn.execute("PRAGMA table_info(account);")]
tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';")]
same("version after migration", version, SCHEMA_VERSION)
same("purchased_step restored", True, "purchased_step" in columns)
same("seat restored", True, "seat" in columns)
same("occupancy table restored", True, "occupancy" in tables)
migrated = RunStore(DB).load_run(run_id)
same("old rows readable", True, len(migrated.all_accounts()) > 0)
# A pre-seat run has no occupancy rows, so it must degrade to an empty calendar
# rather than raising -- the trade log and funnel are unaffected and still open.
same("pre-seat run yields an empty calendar", True, migrated.get_calendar()["cells"].empty)
same("pre-seat run still has its trades", True, len(migrated.get_trades()) > 0)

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
