"""A live fleet must render through the same derivations as a simulated one.

Phase 5 of docs/plans/copier/production_plan.md. `LiveView` subclasses `RunView` subclasses
`Simulator`, so the claim under test is that **every `get_*` the dashboard
calls works on the trade copier's database with no second implementation**. If
that ever stops being true the calendar is drawing one thing for the simulator
and another for the fleet, which is exactly the divergence `checks/parity.py`
exists to prevent on the config path.

    python checks/livecheck.py [path/to/tradesync.db]

Skips cleanly when there is no live database to read -- this is the one check
that needs data the repository does not carry.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pandas as pd  # noqa: E402

from tradesync.engine import Simulator  # noqa: E402
from tradesync.models.config import SimulationConfig  # noqa: E402
from tradesync.models.enums import Action, Phase  # noqa: E402
from tradesync.store.live import LiveDataMissing, LiveView  # noqa: E402

failures: list[str] = []


def check(name: str, ok, detail: str = "") -> None:
    if not ok:
        failures.append(name)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail else ""))


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
try:
    live = LiveView.open(path)
except LiveDataMissing as error:
    print(f"SKIPPED — no live fleet to read.\n  {error}")
    raise SystemExit(0)


section("1. IT IS A SIMULATOR, AND IT IS READ-ONLY")
check("LiveView is a Simulator", isinstance(live, Simulator))
check("read_only is set", live.read_only is True)
for method in ("step", "run_all"):
    try:
        getattr(live, method)()
        check(f"{method}() refuses to advance", False)
    except NotImplementedError:
        check(f"{method}() refuses to advance", True)
check("config is a real SimulationConfig", isinstance(live.config, SimulationConfig))
print(f"  fleet: {live.meta['label']} · {live.steps} signals · "
      f"policy {live.meta['policy_id']}")


section("2. EVERY DASHBOARD DERIVATION ANSWERS")
# The whole public surface named in CLAUDE.md. A live fleet has to satisfy all
# of it, because the page calls all of it without asking what it is looking at.
surface = {
    "get_calendar": lambda: live.get_calendar(),
    "get_seating": lambda: live.get_seating(),
    "get_duty": lambda: live.get_duty(max(live.steps - 1, 0), Phase.EVAL1),
    "get_step_slice": lambda: live.get_step_slice(max(live.steps - 1, 0)),
    "get_funnel": lambda: live.get_funnel(),
    "get_account_trace": lambda: live.get_account_trace(live.all_accounts()[0].account_id),
    "get_correlation_matrix": lambda: live.get_correlation_matrix(),
    "get_diagnostics": lambda: live.get_diagnostics(),
    "get_state": lambda: live.get_state(),
    "get_ladder": lambda: live.get_ladder(),
    "get_trades": lambda: live.get_trades(),
}
results = {}
for name, call in surface.items():
    try:
        results[name] = call()
        check(name, True)
    except Exception as error:            # noqa: BLE001 - the point is to catch any
        check(name, False, f"{type(error).__name__}: {error}")


section("3. THE CALENDAR IS DRAWABLE")
calendar = results.get("get_calendar")
# A FLEET THAT HAS NOT TRADED DRAWS NOTHING, AND THAT IS NOT A FAILURE.
# This asserted cells unconditionally, so `run_all.py` exited 1 on every
# developer machine: the checkout's own tradesync.db carries seats and
# routing decisions but no executions, which is exactly what a fleet looks
# like before its first trade. A suite that always fails is a suite nobody
# reads -- see the same disease, and the same cure, in checks/doctrine.py.
if calendar is not None and calendar["cells"].empty:
    print("  skipped — this fleet has not traded yet, so there is nothing to "
          "draw.\n  Everything below needs cells. Point this at a database "
          "with executions in it:\n"
          "    python checks/livecheck.py <path/to/tradesync.db>")
    calendar = None
if calendar is not None:
    cells = calendar["cells"]
    check("cells were produced", not cells.empty, f"{len(cells)} cells")
    check("every cell has a known action",
          set(cells["action"]) <= set(Action.CELL_KINDS),
          str(sorted(set(cells["action"]) - set(Action.CELL_KINDS))))
    check("every band declares its seats",
          set(calendar["seats"]) == set(Phase.ORDER), str(calendar["seats"]))
    # The ladder is the reason the chart exists; a live fleet with every seat
    # opening on the same signal has lost it.
    #
    # **ONLY WHERE A RUNG IS CONFIGURED, THOUGH.** `<phase>_stagger_trades`
    # is the rung, and at 0 every seat opens on the same signal BY SETTING:
    # `first_activation(k)` is `k * rung`. Asserting a staircase there reports
    # the operator's own configuration as a defect -- and this fleet is
    # funded-only now, with the eval levels at 0 seats, so the levels that
    # still carry tenancies are precisely the ones with no rung. Both checks
    # failed on every run against a fleet that is doing what it was told.
    #
    # Same disease and same cure as the empty calendar above: a suite that
    # always fails is a suite nobody reads.
    seating = results["get_seating"]
    rungs = {phase: live.config.stagger_for(phase) for phase in set(seating["phase"])}
    laddered = seating[seating["phase"].map(lambda p: rungs.get(p, 0) > 0)]
    if laddered.empty:
        print("  skipped -- no level holding a tenancy has a rung: "
              + ", ".join(f"{p}_stagger_trades={r}" for p, r in sorted(rungs.items()))
              + ".")
        print("  There is no ladder to find, which is a setting, not a fault.")
    else:
        opens = laddered.groupby("phase")["start_step"].nunique()
        check("entrants do not all start on the same signal",
              bool((opens > 1).any()) or len(laddered) <= 1,
              f"distinct start signals per level: {opens.to_dict()}")
        starts = laddered[["phase", "start_step"]]
        check("no two tenancies at a level share a start signal",
              not starts.duplicated().any(),
              str(starts[starts.duplicated(keep=False)].to_dict("records")))


section("4. THE FUNNEL CONSERVES")
funnel = results.get("get_funnel")
if funnel is not None:
    # `conserved` raises a red banner on the page. A mapping gap that trips it
    # would cry wolf on every live render, which is worse than no banner.
    check("every account lands on exactly one path", bool(funnel["conserved"]),
          str(funnel["conservation_detail"]))
    print(f"  entered {funnel['entered']} · passed P1 {funnel['passed_p1']} · "
          f"blown P1 {funnel['blown_p1']} · active P1 {funnel['active_p1']} · "
          f"active P2 {funnel['active_p2']}")


section("5. THE FRAMES MATCH THE SIMULATOR'S SHAPE")
# Same columns, same dtypes-in-spirit: the charts index by name, so a missing
# column is a KeyError at render time rather than a wrong picture.
reference = Simulator(SimulationConfig.from_preset(cycles=2, trades_per_cycle=10))
reference.run_all()
for name in ("get_calendar", "get_seating", "get_ladder", "get_trades", "get_step_slice"):
    want = getattr(reference, name)
    theirs = results.get(name)
    mine = (want() if name not in ("get_step_slice",) else want(5))
    if name == "get_calendar":
        mine, theirs = mine["cells"], theirs["cells"]
    if isinstance(mine, pd.DataFrame) and isinstance(theirs, pd.DataFrame):
        check(f"{name} columns match", list(mine.columns) == list(theirs.columns),
              f"sim {list(mine.columns)} vs live {list(theirs.columns)}")


section("6. THE DIAGNOSTICS ARE THE ONES THAT MATTER")
diagnostics = results.get("get_diagnostics")
if diagnostics is not None:
    for key in ("avg_lifetime_overlap", "effective_accounts", "realized_r_per_trade"):
        check(f"{key} present", key in diagnostics,
              str(diagnostics.get(key)))
    overlap = diagnostics.get("avg_lifetime_overlap")
    print(f"\n  lifetime overlap {overlap} — CLAUDE.md: copy-all measures ~0.23 and the")
    print("  Revolving Door ~0.10 over a full 250-trade run with turnover. A short")
    print("  live window sits higher by construction; watch the TREND, not the level.")


print(f"\n{'=' * 70}")
if failures:
    print(f"{len(failures)} FAILURE(S): " + ", ".join(failures))
    sys.exit(1)
print("THE LIVE FLEET RENDERS THROUGH THE SIMULATOR'S OWN DERIVATIONS")
