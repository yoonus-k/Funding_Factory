"""Model and tier-grid invariants.

The checks that matter, in order of how badly a regression would hurt:

  2b  one trader, one trade -- co-live accounts must share the outcome
  3b  the deployment ladder -- the opening batch is bought together, started apart
  5   cell conservation -- every taken trade is exactly one grid cell
  1   lane packing -- no two runs overlap inside a lane
  2   funnel conservation across both pipeline widths

    python checks/grid.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from checks.common import ARTIFACTS, cfg, run, section  # noqa: E402
from wwa.engine import WWASimulator  # noqa: E402
from wwa.models.enums import Action, CashFlow, Phase, Reason  # noqa: E402
from wwa.viz.tier_grid import tier_grid  # noqa: E402

section("1. LANE PACKING")
spans = [(0, 10), (5, 20), (13, 30), (40, 50)]
lanes = WWASimulator._pack_lanes(spans, pad=2)
print(f"  spans {spans}\n  lanes {lanes}   (13 > 10+2, so it reuses lane 0)")
assert lanes == [0, 1, 0, 0], lanes
# A gap of exactly `pad` is not enough clear space -- it must open a new lane.
assert WWASimulator._pack_lanes([(0, 10), (12, 20)], pad=2) == [0, 1]
for i, (start_i, end_i) in enumerate(spans):
    for j, (start_j, end_j) in enumerate(spans):
        if i < j and lanes[i] == lanes[j]:
            assert start_j > end_i + 2 or start_i > end_j + 2, "overlap inside a lane"
print("  OK - no overlapping spans share a lane")


section("2. PIPELINE WIDTH: sequential (1/1) vs widened (5/3), 12 seeds")
rows = []
for label, overrides in [
    ("sequential 1/1", dict(initial_accounts=1, max_concurrent_p1=1, max_concurrent_p2=1)),
    ("widened   5/3", dict()),
]:
    payouts, overlaps, entered, fees, conserved = [], [], [], [], []
    for seed in range(1, 13):
        sim = run(seed, **overrides)
        funnel, diag = sim.get_funnel(), sim.get_diagnostics()
        payouts.append(sim.get_state()["locked_payout_total"])
        overlaps.append(diag["avg_lifetime_overlap"])
        entered.append(funnel["entered"])
        cash = pd.DataFrame([event.__dict__ for event in sim.cash_events])
        fees.append(-cash.loc[cash["event"] == CashFlow.EVAL_FEE, "amount"].sum()
                    if not cash.empty else 0)
        conserved.append(funnel["conserved"])
    rows.append({
        "deployment": label,
        "accounts": f"{np.mean(entered):.1f}",
        "fees": f"${np.mean(fees):,.0f}",
        "overlap": f"{np.nanmean(overlaps):.0%}",
        "median payout": f"${np.median(payouts):,.0f}",
        "p05": f"${np.percentile(payouts, 5):,.0f}",
        "conserved": f"{sum(conserved)}/{len(conserved)}",
    })
print(pd.DataFrame(rows).to_string(index=False))
assert all(row["conserved"] == "12/12" for row in rows), "funnel conservation broke"
print("\n  OK - funnel conserved on every seed in both modes")


section("2b. ONE TRADER, ONE TRADE  (the invariant that matters most)")
violations = 0
for seed in range(1, 21):
    frame = run(seed).get_trades()
    taken = frame[frame["was_trade_taken"]]
    for step, group in taken.groupby("step"):
        if group["win"].nunique() > 1:
            violations += 1
            print(f"  seed {seed} step {step}: win={list(group['win'])} for {list(group['account_id'])}")
    # Skipping a setup is the trader's single decision, so on-duty accounts must
    # all take it or all pass on it.
    for step, group in frame.groupby("step"):
        on_duty = group[group["reason"] != Reason.REST]
        if on_duty["was_trade_taken"].nunique() > 1:
            violations += 1
            print(f"  seed {seed} step {step}: mixed take/skip among on-duty accounts")
print(f"  violations across 20 seeds: {violations}")
assert violations == 0, "co-live accounts disagreed about the same trade"
print("  OK - every account live on a step takes that step's trade, win or lose")


section("3. TIER GRID SHAPE")
sim = run(7)
grid = sim.get_tier_grid(gap_threshold=10, pad=2, max_lanes_per_band=12)
boxes, rails = grid["boxes"], grid["rails"]
print(f"  boxes={len(boxes)}  rails={len(rails)}  lanes={grid['lanes']}  "
      f"overflow={grid['overflow']}  total_steps={grid['total_steps']}")
for tier in Phase.ORDER:
    part = boxes[boxes["phase"] == tier]
    for lane in sorted(part["lane"].unique()):
        previous_end = -(10 ** 9)
        for box in part[part["lane"] == lane].sort_values("start").itertuples():
            assert box.start > previous_end + 2, f"{tier} lane {lane}: {box.start} overlaps {previous_end}"
            previous_end = box.end
print("  OK - no overlaps within any lane of any band")

trades = sim.get_trades()
for account_id, group in boxes.groupby("account_id"):
    group = group.sort_values("start")
    ranks = [Phase.rank(phase) for phase in group["phase"]]
    assert ranks == sorted(ranks), f"A{account_id} moves backwards through the tiers"
    blowout = trades[(trades["account_id"] == account_id) & (trades["reason"] == Reason.BLOWN)]
    if not blowout.empty:
        assert group["start"].max() <= int(blowout["step"].min()), f"A{account_id} has a box after blowing out"
print("  OK - no account goes backwards through the tiers or trades after blowing out")


section("3b. THE DEPLOYMENT LADDER")
# The opening batch pays every fee at step 0 and starts one account per rung. If
# this collapses, the five accounts are co-live for life and the fleet blows as
# one -- the failure the ladder exists to prevent.
starts = sorted(a.start_step for a in sim.all_accounts() if a.purchased_step == 0)
print(f"  opening batch purchased at step 0, starts at: {starts}")
assert starts == sorted(set(starts)), "two opening accounts start on the same step"
assert starts == list(range(0, len(starts) * sim.stagger, sim.stagger)), \
    f"ladder rungs are not {sim.stagger} apart"

for rail in rails.itertuples():
    assert rail.end == rail.scheduled_start - 1, "a rail must stop where trading starts"
    assert rail.wait == rail.scheduled_start - rail.purchased_step
    first_box = boxes[(boxes["account_id"] == rail.account_id)
                      & (boxes["phase"] == Phase.EVAL1)].sort_values("start")
    if not first_box.empty:
        assert int(first_box.iloc[0]["lane"]) == int(rail.lane), \
            f"A{rail.account_id}: rail and first box are on different lanes"
        assert int(first_box.iloc[0]["start"]) >= rail.scheduled_start, \
            f"A{rail.account_id} traded before its scheduled start"
rail_ids = set(rails["account_id"])
expected = {a.account_id for a in sim.all_accounts() if a.start_step > a.purchased_step}
assert rail_ids == expected, f"rails {rail_ids} != accounts with a wait {expected}"
print(f"  OK - {len(rails)} rails, each ending exactly where its account starts trading")

# The rails must be visible from step 0, which is the whole point of drawing
# them: at step 0 there are no completed trades, so a boxes-only grid is empty.
early = WWASimulator(cfg(7))
early.step()
early_grid = early.get_tier_grid(gap_threshold=10)
print(f"  after 1 step: boxes={len(early_grid['boxes'])} rails={len(early_grid['rails'])} "
      f"lanes={early_grid['lanes']}")
assert len(early_grid["rails"]) == 4, "the ladder is invisible at the start of a run"
assert early_grid["lanes"][Phase.EVAL1] == 5, "the opening batch does not occupy 5 lanes"
slice0 = early.get_step_slice(0)
pending = slice0[slice0["action"] == Action.PENDING]
assert len(pending) == 4, f"step slice hides the waiting accounts:\n{slice0}"
print("  OK - the ladder is visible at step 0, in the grid and in the step slice")


section("4. STEP SLICE")
for step in [0, 20, 60, sim.current_step // 2, sim.current_step - 1]:
    sl = sim.get_step_slice(step)
    print(f"  step {step:>4}: {len(sl)} live  {sl['action'].value_counts().to_dict() if not sl.empty else {}}")
    assert set(sl["action"]) <= set(Action.SLICE_KINDS), set(sl["action"])
print("  OK - actions are all known kinds")


section("5. CELL CONSERVATION")
cells = grid["cells"]
taken = trades[trades["was_trade_taken"]]
outcome_cells = cells[cells["action"].isin([Action.WIN, Action.LOSS])]
print(f"  taken trades {len(taken)}  vs  win/loss cells {len(outcome_cells)}")
assert len(outcome_cells) == len(taken), "a taken trade is missing from the grid or duplicated"
assert len(cells) == len(cells.drop_duplicates(["account_id", "step"])), "two cells for one account-step"
assert cells["box_id"].isin(boxes["box_id"]).all(), "cell points at a box that was not drawn"
by_box = cells.groupby("box_id").size()
for box in boxes.itertuples():
    assert int(by_box.get(box.box_id, 0)) <= box.end - box.start + 1, f"box {box.box_id} has more cells than steps"
print("  OK - every taken trade is exactly one cell, no duplicates, none orphaned")


section("6. CHART BUILDS (Vega-Lite)")
for cursor in [None, 0, sim.current_step // 2, sim.current_step - 1]:
    spec = tier_grid(grid, cursor=cursor, show_trades=True).to_dict()
    assert spec["layer"], "no layers produced"
    # Layered Vega-Lite axes resolve as "shared" and merge, so a later layer
    # carrying axis=None wins and the axes vanish. Exactly one may declare them.
    axis_layers = [layer for layer in spec["layer"]
                   if layer.get("encoding", {}).get("x", {}).get("axis")]
    assert len(axis_layers) == 1, f"expected exactly one axis-bearing layer, got {len(axis_layers)}"
    # And at most one legend, so rails and cells never draw two keys for one idea.
    legends = [layer for layer in spec["layer"]
               if isinstance(layer.get("encoding", {}).get("color", {}).get("legend"), dict)]
    print(f"  cursor={cursor}: {len(spec['layer'])} layers, height={spec['height']}, "
          f"legend-bearing={len(legends)}")
    assert len(legends) <= 1, f"expected at most one legend, got {len(legends)}"

ARTIFACTS.mkdir(parents=True, exist_ok=True)
try:
    out = ARTIFACTS / "tier_grid.png"
    tier_grid(grid, cursor=sim.current_step // 2, show_trades=True, width=1600).save(str(out), ppi=140)
    print(f"  wrote {out}")
    early_out = ARTIFACTS / "tier_grid_step1.png"
    tier_grid(early_grid, cursor=0, show_trades=True, width=1600).save(str(early_out), ppi=140)
    print(f"  wrote {early_out}")
except Exception as exc:  # vl-convert-python is optional
    print(f"  (PNG export skipped: {exc})")

tier_grid(grid, cursor=0, show_trades=False)
tier_grid(WWASimulator(cfg(3)).get_tier_grid(), cursor=0)
print("  OK - trades-off and a fresh grid both render")

print("\nALL CHECKS PASSED")
