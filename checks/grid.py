"""Model and rotation-calendar invariants.

The checks that matter, in order of how badly a regression would hurt:

  1   the fleet revolves -- seats rest in turn, never all at once
  2b  one trader, one trade -- co-live accounts must share the outcome
  3b  the deployment ladder -- the opening batch is bought together, started apart
  5   cell conservation -- every taken trade is exactly one calendar cell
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
from wwa.engine.seating import rotation_offset  # noqa: E402
from wwa.models.enums import Action, CashFlow, Phase, Reason  # noqa: E402
from wwa.viz.calendar import readable_window, rotation_calendar  # noqa: E402

section("1. THE FLEET REVOLVES  (the bug this rebuild exists to fix)")
# Duty phase comes from the SEAT. Taking it from account_id put offsets 0..4
# inside a 25-step period, which bunched every rest into a 9-step window: for 16
# of every 25 steps all five accounts took the identical trade, and at step 20
# the entire fleet was idle. The guide wants exactly one seat resting per week.
config = cfg(1)
on, off = config.rotation_on_trades, config.rotation_off_trades
period, seats = on + off, config.seats_for(Phase.FUNDED)
offsets = [rotation_offset(seat, on, off) for seat in range(seats)]
print(f"  period {period} steps ({period / config.steps_per_week:g} weeks), "
      f"{seats} seats, offsets {offsets}")
assert len(set(offsets)) == seats, f"two seats share a duty phase: {offsets}"

sim = run(7)
counts = []
for step in range(config.steps):
    duty = sim.get_duty(step)
    counts.append(len(duty["on_duty"]))
    assert set(duty["resting"]) & set(duty["on_duty"]) == set(), "a seat is both on and off duty"
print(f"  seats on duty per step: min {min(counts)}, max {max(counts)}, "
      f"mean {np.mean(counts):.2f}")
assert min(counts) > 0, "every seat rested on the same step -- the fleet stopped together"
assert max(counts) < seats, "no seat ever rested -- the rotation never engages"
expected_on = seats - max(1, round(seats * off / period))
assert min(counts) >= expected_on - 1, f"too few seats on duty: {min(counts)}"
print(f"  OK - between {min(counts)} and {max(counts)} of {seats} seats trade at any step")

# Every rest must fall inside its seat's off phase. Asserted per step rather than
# per block: a block is clipped when an account is seated or binned mid-rest, so
# block boundaries are not a reliable signal but every individual step is.
cells = sim.get_calendar()["cells"]
funded = cells[cells["tier"] == Phase.FUNDED]
blocks_seen = 0
for seat, group in funded.groupby("seat"):
    rests = sorted(group.loc[group["action"] == Action.REST, "step"])
    for step in rests:
        assert (step + offsets[seat]) % period >= on, \
            f"seat {seat} rested at step {step}, which is inside its ON phase"
    traded = sorted(group.loc[group["action"].isin([Action.WIN, Action.LOSS]), "step"])
    for step in traded:
        assert (step + offsets[seat]) % period < on, \
            f"seat {seat} traded at step {step}, which is inside its OFF phase"
    # And a full-length block somewhere, or the cycle never actually completes.
    # Counted across seeds below: a full off-week needs a funded account that
    # survives one, and the default trader is the guide's *bleeder*, whose
    # accounts often bin before their first rest week comes round.
    lengths, run_start = [], None
    for previous, current in zip([None] + rests, rests + [None]):
        if previous is None or (current is not None and current == previous + 1):
            run_start = run_start if run_start is not None else current
            continue
        lengths.append(previous - run_start + 1)
        run_start = current
    blocks_seen += sum(1 for length in lengths if length == off)
if blocks_seen == 0:
    for extra_seed in range(1, 15):
        extra = run(extra_seed).get_calendar()["cells"]
        extra = extra[(extra["tier"] == Phase.FUNDED) & (extra["action"] == Action.REST)]
        for seat, group in extra.groupby("seat"):
            steps = sorted(group["step"])
            blocks_seen += sum(
                1 for index, step in enumerate(steps)
                if (step + offsets[seat]) % period == on
                and all(step + k in set(steps) for k in range(off)))
        if blocks_seen:
            break
assert blocks_seen > 0, f"no seat anywhere completed a full {off}-step off-block"
print(f"  OK - every rest falls in its seat's off phase; {blocks_seen} full off-blocks seen")


section("2. PIPELINE WIDTH: sequential (1/1) vs the guide's tiers, 12 seeds")
rows = []
for label, overrides in [
    ("sequential 1/1", dict(initial_accounts=1, max_concurrent_p1=1, max_concurrent_p2=1,
                            max_concurrent_funded=1)),
    ("guide  3/5/5", dict()),
]:
    payouts, overlaps, entered, fees, conserved = [], [], [], [], []
    for seed in range(1, 13):
        sim_n = run(seed, **overrides)
        funnel, diag = sim_n.get_funnel(), sim_n.get_diagnostics()
        payouts.append(sim_n.get_state()["locked_payout_total"])
        overlaps.append(diag["avg_lifetime_overlap"])
        entered.append(funnel["entered"])
        cash = pd.DataFrame([event.__dict__ for event in sim_n.cash_events])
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


section("3. SEATS")
sim = run(7)
calendar = sim.get_calendar()
seating, cells = calendar["seating"], calendar["cells"]
print(f"  tenancies={len(seating)}  cells={len(cells)}  seats={calendar['seats']}")

for tier in Phase.ORDER:
    cap = sim.config.seats_for(tier)
    part = seating[seating["tier"] == tier]
    assert part.empty or int(part["seat"].max()) < cap, \
        f"{tier}: a tenancy sits outside the seat range"
    # A seat holds one account at a time. Two overlapping tenancies in one seat
    # would put two accounts on one calendar row.
    for seat, group in part.groupby("seat"):
        group = group.sort_values("from_step")
        previous_end = -(10 ** 9)
        for tenancy in group.itertuples():
            assert tenancy.from_step > previous_end, \
                f"{tier} seat {seat}: A{tenancy.account_id} overlaps the previous occupant"
            previous_end = tenancy.to_step
print("  OK - no seat holds two accounts at once, and none sits outside its tier")

trades = sim.get_trades()
for account_id, group in seating.groupby("account_id"):
    group = group.sort_values("from_step")
    ranks = [Phase.rank(tier) for tier in group["tier"]]
    assert ranks == sorted(ranks), f"A{account_id} moves backwards through the tiers"
    blowout = trades[(trades["account_id"] == account_id) & (trades["reason"] == Reason.BLOWN)]
    if not blowout.empty:
        assert group["from_step"].max() <= int(blowout["step"].min()), \
            f"A{account_id} took a seat after blowing out"
print("  OK - no account goes backwards through the tiers or is seated after blowing out")


section("3b. THE DEPLOYMENT LADDER")
# The opening batch pays every fee at step 0 and starts one account per rung. If
# this collapses, the accounts are co-live for life and the fleet blows as one.
opening = [a for a in sim.all_accounts() if a.purchased_step == 0]
starts = sorted(a.start_step for a in opening)
print(f"  opening batch purchased at step 0, starts at: {starts} "
      f"(rung = {sim.stagger} steps = {sim.stagger / sim.config.steps_per_week:g} week)")
assert starts == sorted(set(starts)), "two opening accounts start on the same step"
assert starts == list(range(0, len(starts) * sim.stagger, sim.stagger)), \
    f"ladder rungs are not {sim.stagger} apart"
assert len({a.seat for a in opening}) == len(opening), "two opening accounts share a seat"

# The ladder must be legible from step 0, which is the whole point: at step 0 no
# trade has happened, so anything driven only by completed trades draws nothing.
early = WWASimulator(cfg(7))
early.step()
early_cal = early.get_calendar()
early_cells = early_cal["cells"]
pending = early_cells[early_cells["action"] == Action.PENDING]
waiting = sorted(pending["account_id"].unique().tolist())
print(f"  after 1 step: tenancies={len(early_cal['seating'])} cells={len(early_cells)} "
      f"pending cells={len(pending)} for accounts {waiting}")
assert len(early_cal["seating"]) == sim.config.initial_accounts, \
    "the opening batch does not occupy one seat each from step 0"
assert len(waiting) == sim.config.initial_accounts - 1, \
    f"the waiting accounts are invisible at step 0:\n{early_cells}"
# Each reserved seat is drawn right up to its scheduled start, so the ladder is
# a staircase from step 0 rather than something you notice after the fact.
for account in early.all_accounts():
    if account.start_step > 0:
        own = pending[pending["account_id"] == account.account_id]
        assert len(own) == account.start_step, \
            f"A{account.account_id} reserves {len(own)} steps, starts at {account.start_step}"
        assert int(own["step"].max()) == account.start_step - 1
slice0 = early.get_step_slice(0)
assert len(slice0[slice0["action"] == Action.PENDING]) == sim.config.initial_accounts - 1, \
    f"step slice hides the waiting accounts:\n{slice0}"
print("  OK - the ladder is visible at step 0, in the calendar and in the step slice")


section("4. STEP SLICE")
for step in [0, 20, 60, sim.current_step // 2, sim.current_step - 1]:
    sl = sim.get_step_slice(step)
    print(f"  step {step:>4}: {len(sl)} live  {sl['action'].value_counts().to_dict() if not sl.empty else {}}")
    assert set(sl["action"]) <= set(Action.SLICE_KINDS), set(sl["action"])
print("  OK - actions are all known kinds")


section("5. CELL CONSERVATION")
taken = trades[trades["was_trade_taken"]]
outcome_cells = cells[cells["action"].isin([Action.WIN, Action.LOSS])]
print(f"  taken trades {len(taken)}  vs  win/loss cells {len(outcome_cells)}")
assert len(outcome_cells) == len(taken), "a taken trade is missing from the calendar or duplicated"
assert len(cells) == len(cells.drop_duplicates(["account_id", "step"])), \
    "two cells for one account-step"
assert set(cells["action"]) <= set(Action.CELL_KINDS), set(cells["action"])
# Every cell must sit inside a drawn tenancy, on that tenancy's seat.
spans = {(t.account_id, t.tier): (t.from_step, t.to_step) for t in seating.itertuples()}
for cell in cells.itertuples():
    span = spans.get((cell.account_id, cell.tier))
    assert span is not None, f"cell for A{cell.account_id} in {cell.tier} with no tenancy"
    assert span[0] <= cell.step <= span[1], f"cell at step {cell.step} outside its tenancy {span}"
# Markers only ever land on a cell, never free-floating.
markers = cells[cells["marker"].notna()]
print(f"  markers: {markers['marker'].value_counts().to_dict()}")
assert (markers["action"] != Action.READY).all(), "a marker landed on an idle cell"
print("  OK - every taken trade is exactly one cell, no duplicates, none orphaned")


section("6. CHART BUILDS (Vega-Lite)")
window = readable_window(calendar["total_steps"])
for cursor in [None, 0, sim.current_step // 2, sim.current_step - 1]:
    spec = rotation_calendar(calendar, cursor=cursor, window=window).to_dict()
    assert spec["layer"], "no layers produced"
    # Layered Vega-Lite axes resolve as "shared" and merge, so a later layer
    # carrying axis=None wins and the axes vanish. Exactly one may declare them.
    axis_layers = [layer for layer in spec["layer"]
                   if layer.get("encoding", {}).get("x", {}).get("axis")]
    assert len(axis_layers) == 1, f"expected exactly one axis-bearing layer, got {len(axis_layers)}"
    legends = [layer for layer in spec["layer"]
               if isinstance(layer.get("encoding", {}).get("color", {}).get("legend"), dict)]
    print(f"  cursor={cursor}: {len(spec['layer'])} layers, height={spec['height']}, "
          f"legend-bearing={len(legends)}")
    assert len(legends) <= 1, f"expected at most one legend, got {len(legends)}"

# A run longer than the readable width must scroll, not squash.
long_window = readable_window(5000, cursor=2500)
assert long_window[1] - long_window[0] < 5000, "a 5000-step run was not windowed"
print(f"  5000-step run windows to {long_window} ({long_window[1] - long_window[0] + 1} steps)")

ARTIFACTS.mkdir(parents=True, exist_ok=True)
try:
    out = ARTIFACTS / "rotation_calendar.png"
    rotation_calendar(calendar, cursor=sim.current_step // 2, window=window,
                      width=1600).save(str(out), ppi=140)
    print(f"  wrote {out}")
    early_out = ARTIFACTS / "rotation_calendar_step1.png"
    rotation_calendar(early_cal, cursor=0, window=readable_window(early_cal["total_steps"]),
                      width=1600).save(str(early_out), ppi=140)
    print(f"  wrote {early_out}")
except Exception as exc:  # vl-convert-python is optional
    print(f"  (PNG export skipped: {exc})")

rotation_calendar(calendar, cursor=0, window=window, pipeline_first=True)
rotation_calendar(WWASimulator(cfg(3)).get_calendar(), cursor=0)
print("  OK - flipped band order and a fresh calendar both render")

print("\nALL CHECKS PASSED")
