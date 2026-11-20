"""Model and rotation-calendar invariants.

The checks that matter, in order of how badly a regression would hurt:

  1   every level revolves -- seats rest in turn, never all at once
  2b  one trader, one trade -- co-live accounts must share the outcome
  3b  the ladder -- every level staggers every entrant, not just P1 at trade 0
  5   cell conservation -- every taken trade is exactly one calendar cell
  2   funnel conservation across both pipeline widths

    python checks/grid.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from checks.common import ARTIFACTS, cfg, run, section  # noqa: E402
from tradesync.engine import Simulator  # noqa: E402
from tradesync.engine.seating import rotation_offset  # noqa: E402
from tradesync.models.enums import Action, CashFlow, Phase, Reason  # noqa: E402
from tradesync.viz.calendar import readable_window, rotation_calendar  # noqa: E402

section("1. EVERY LEVEL REVOLVES  (the bug this rebuild exists to fix)")
# Duty phase comes from the SEAT. Taking it from account_id put offsets 0..4
# inside a 25-trade period, which bunched every rest into a 9-trade window: for
# 16 of every 25 trades all five accounts took the identical trade, and at trade
# 20 the entire fleet was idle.
#
# Asserted for ALL THREE LEVELS, not just funded. Rotation used to be
# funded-only, so two thirds of the pipeline had no decorrelation at all and no
# check noticed, because nothing looked.
config = cfg(1)
sim = run(7)
cells = sim.get_calendar()["cells"]
offsets_by_phase = {}

for phase in Phase.ORDER:
    on, off = config.rotation_for(phase)
    seats = config.seats_for(phase)
    if on <= 0 or off <= 0:
        print(f"  {phase}: rotation off (always on), {seats} seats")
        offsets_by_phase[phase] = [0] * seats
        continue
    period = on + off
    offsets = [rotation_offset(seat, on, off) for seat in range(seats)]
    offsets_by_phase[phase] = offsets
    print(f"  {phase}: period {period} trades, {seats} seats, offsets {offsets}")
    assert len(set(offsets)) == min(seats, period // off), \
        f"{phase}: seats collapse onto too few duty phases: {offsets}"

    counts = []
    for step in range(config.steps):
        duty = sim.get_duty(step, phase)
        counts.append(len(duty["on_duty"]))
        assert set(duty["resting"]) & set(duty["on_duty"]) == set(), \
            f"{phase}: a seat is both on and off duty"
    print(f"    seats on duty per trade: min {min(counts)}, max {max(counts)}, "
          f"mean {np.mean(counts):.2f}")
    assert min(counts) > 0, f"{phase}: every seat rested at once -- the level stopped together"
    # `min < seats` rather than `max < seats`: with fewer seats than off-blocks
    # in the period (3 P1 seats over a 5-block cycle) there are stretches where
    # nobody is due to rest, and that is correct -- what must never happen is
    # nobody ever resting.
    assert min(counts) < seats or seats == 1, f"{phase}: no seat ever rested"

    # Every rest must fall inside its seat's off phase. Asserted per trade rather
    # than per block: a block is clipped when an account is seated or binned
    # mid-rest, so block boundaries are not a reliable signal but each trade is.
    band = cells[cells["phase"] == phase]
    for seat, group in band.groupby("seat"):
        for step in group.loc[group["action"] == Action.REST, "step"]:
            assert (step + offsets[seat]) % period >= on, \
                f"{phase} seat {seat} rested at trade {step}, inside its ON phase"
        for step in group.loc[group["action"].isin([Action.WIN, Action.LOSS]), "step"]:
            assert (step + offsets[seat]) % period < on, \
                f"{phase} seat {seat} traded at trade {step}, inside its OFF phase"

# And a full-length off-block somewhere, or the cycle never actually completes.
# Scanned across seeds: a full off-block needs an account that survives one, and
# the default trader is the guide's *bleeder*, whose accounts often bin first.
funded_on, funded_off = config.rotation_for(Phase.FUNDED)
funded_period = funded_on + funded_off
offsets = offsets_by_phase[Phase.FUNDED]
blocks_seen = 0
for extra_seed in range(1, 15):
    extra = run(extra_seed).get_calendar()["cells"]
    extra = extra[(extra["phase"] == Phase.FUNDED) & (extra["action"] == Action.REST)]
    for seat, group in extra.groupby("seat"):
        steps = set(group["step"])
        blocks_seen += sum(
            1 for step in sorted(steps)
            if (step + offsets[seat]) % funded_period == funded_on
            and all(step + k in steps for k in range(funded_off)))
    if blocks_seen:
        break
assert blocks_seen > 0, f"no funded seat anywhere completed a full {funded_off}-trade off-block"
print(f"  OK - every rest falls in its seat's off phase at all three levels; "
      f"{blocks_seen} full off-blocks seen")


section("2. PIPELINE WIDTH: sequential (1/1/1) vs the shipped 5/5/5, 12 seeds")
rows = []
for label, overrides in [
    ("sequential 1/1/1", dict(initial_accounts=1, eval1_seats=1, eval2_seats=1,
                              funded_seats=1)),
    ("shipped  5/5/5", dict()),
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

for phase in Phase.ORDER:
    cap = sim.config.seats_for(phase)
    part = seating[seating["phase"] == phase]
    assert part.empty or int(part["seat"].max()) < cap, \
        f"{phase}: a tenancy sits outside the seat range"
    # A seat holds one account at a time. Two overlapping tenancies in one seat
    # would put two accounts on one calendar row.
    for seat, group in part.groupby("seat"):
        group = group.sort_values("from_step")
        previous_end = -(10 ** 9)
        for tenancy in group.itertuples():
            assert tenancy.from_step > previous_end, \
                f"{phase} seat {seat}: A{tenancy.account_id} overlaps the previous occupant"
            previous_end = tenancy.to_step
print("  OK - no seat holds two accounts at once, and none sits outside its level")

trades = sim.get_trades()
for account_id, group in seating.groupby("account_id"):
    group = group.sort_values("from_step")
    ranks = [Phase.rank(phase) for phase in group["phase"]]
    assert ranks == sorted(ranks), f"A{account_id} moves backwards through the levels"
    blowout = trades[(trades["account_id"] == account_id) & (trades["reason"] == Reason.BLOWN)]
    if not blowout.empty:
        assert group["from_step"].max() <= int(blowout["step"].min()), \
            f"A{account_id} took a seat after blowing out"
print("  OK - no account goes backwards through the levels or is seated after blowing out")


section("3b. THE LADDER, AT EVERY LEVEL")
# The opening batch pays every fee at trade 0 and starts one account per rung. If
# this collapses, the accounts are co-live for life and the fleet blows as one.
ladder = sim.get_ladder()
opening = [a for a in sim.all_accounts() if a.purchased_step == 0]
rung = sim.config.stagger_for(Phase.EVAL1)
# The ladder is a SCHEDULE, so it is asserted on `start_step` rather than on the
# first trade actually taken -- a rest or a run of skipped setups can delay the
# first trade, and that is the duty cycle's doing, not the ladder's.
p1 = ladder[(ladder["phase"] == Phase.EVAL1) & (ladder["seated_step"] == 0)]
opening_starts = sorted(int(s) for s in p1["start_step"])
print(f"  opening batch bought at trade 0, scheduled to start at: {opening_starts} "
      f"(rung = {rung})")
assert set(p1["account_id"]) <= {a.account_id for a in opening}, \
    "the trade-0 P1 cohort is not the opening batch"
assert opening_starts == sorted(set(opening_starts)), "two opening accounts start together"
assert opening_starts == list(range(0, len(opening_starts) * rung, rung)), \
    f"opening ladder rungs are not {rung} apart"
# `account.seat` is wherever the account sits NOW, so the opening seats are read
# off the trade-0 P1 tenancies -- by the end of a run an opening account may be
# in funded seat 0 while a later one holds P1 seat 0.
opening_seats = seating[(seating["phase"] == Phase.EVAL1) & (seating["from_step"] == 0)]["seat"]
assert len(set(opening_seats)) == len(opening_seats), "two opening accounts share a seat"

# The ladder is a per-SEAT opening date plus a collision rule: seat k opens at
# `k * rung` (guide p3, "activate weekly"), and an entrant landing on a trade
# another entrant already claimed is pushed one rung on -- guide p3 rule 01,
# "Accounts don't start simultaneously". It is NOT a queue: the push is bounded
# by the seat count, so an entrant waits behind the accounts arriving WITH it
# and never behind every account that ever arrived. An earlier version did make
# every entrant wait a rung behind the previous one forever, which left four
# seats permanently idle and one account trading; the guide's own calendar
# refutes that -- Acc 2 is binned in W6 and is ON again in W8.
for phase in Phase.ORDER:
    rung = sim.config.stagger_for(phase)
    if rung <= 0:
        continue
    band = ladder[ladder["phase"] == phase]
    pushes: list[int] = []
    for row in band.itertuples():
        opens = int(row.seat) * rung
        earliest = max(int(row.seated_step), opens)
        pushed = int(row.start_step) - earliest
        pushes.append(pushed // rung)
        assert pushed >= 0 and pushed % rung == 0, \
            (f"{phase}: A{row.account_id} in seat {row.seat} scheduled at {row.start_step}; "
             f"seated {row.seated_step}, seat opens at {opens}, so the push is {pushed} "
             f"-- not a whole number of rungs")
    # THE INVARIANT the collision rule exists for. Before it, 22% of P2 entrants
    # over 25 seeds started on a trade another entrant also started, because by
    # then every seat's opening date was in the past and the ladder had become an
    # opening ramp and nothing else.
    starts = sorted(int(s) for s in band["start_step"])
    assert starts == sorted(set(starts)), \
        (f"{phase}: two entrants scheduled to start on the same trade\n"
         f"{band[band['start_step'].duplicated(keep=False)]}")
    print(f"  {phase}: entries scheduled at {starts}, "
          f"seat-to-start waits {[int(w) for w in band['rung_wait']]}")
    print(f"    collision pushes (rungs): {sorted(set(pushes))}, "
          f"{sum(1 for p in pushes if p) } of {len(pushes)} entrants pushed at all")
    traded_early = band[band["first_trade_step"].notna()
                        & (band["first_trade_step"] < band["start_step"])]
    assert traded_early.empty, \
        f"{phase}: an account traded before its seat opened\n{traded_early}"

# A TENANCY THAT ENDED BEFORE ITS RUNG HOLDS NOTHING. It will never take a trade,
# so there is no second account for the next entrant to be decorrelated from --
# and honouring its claim costs that entrant a rung for nothing.
#
# This was measured live rather than here, because the simulator bins accounts one
# at a time and the cost was a single rung. An operator standing the WHOLE fleet
# down at signal 0 left five tenancies claiming starts 0-4, four of them dead
# before their rung; the demo terminal seated in their place was pushed to signal
# 5 and copied nothing, on a page that showed it seated, bound and online.
from tradesync.engine.seating import SeatingChart          # noqa: E402
from tradesync.models.slot import Occupancy                # noqa: E402

chart = SeatingChart(sim.config)
chart.restore([
    # The live shape exactly. Seat k claimed start k, and standing the fleet down
    # before it had taken a signal writes `to_step = 0` on all five -- clamped,
    # never allowed below `from_step`, so it reads as "held the seat through
    # signal 0" for accounts that never traded at all.
    Occupancy(account_id=k + 1, phase=Phase.EVAL1, seat=k,
              from_step=0, start_step=k, to_step=0, exit_reason="stood_down")
    for k in range(sim.config.seats_for(Phase.EVAL1))
])
booked = chart.booked_starts(Phase.EVAL1, 0)
assert booked == set(), \
    f"dead tenancies are still claiming start trades: {sorted(booked)}"
fresh = chart.start_step_for(Phase.EVAL1, 0, 0)
assert fresh == 0, \
    (f"an account seated into a fleet that was entirely stood down should start "
     f"on the next signal, not {fresh}")

# ...and an OPEN tenancy's future rung is still honoured, which is the whole
# reason the collision rule exists. `to_step` cannot answer "did it trade"; only
# `open` answers "will it".
chart.restore([
    Occupancy(account_id=1, phase=Phase.EVAL1, seat=0,
              from_step=0, start_step=3, to_step=None),
])
assert chart.booked_starts(Phase.EVAL1, 1) == {3}, \
    "an open tenancy waiting for its rung must still hold that start trade"
print("  a stood-down fleet leaves no claims behind; an open tenancy keeps its own")

# The ramp-up itself: the seats of the opening batch open one rung apart, and
# after it a freed seat refills without waiting for a rung UNLESS the trade it
# would start on is already claimed. That exception is the only wait a post-ramp
# entrant may have, and it is what stops the ladder degenerating into an opening
# ramp -- it is not the old queue, which made every entrant wait behind every
# entrant before it whether or not they collided.
opening_by_seat = (seating[(seating["phase"] == Phase.EVAL1) & (seating["from_step"] == 0)]
                   .sort_values("seat"))
rung = sim.config.stagger_for(Phase.EVAL1)
ramp = [int(r.start_step) for r in opening_by_seat.itertuples()]
print(f"  P1 ramp-up: seats open at {ramp} (rung = {rung})")
assert ramp == [i * rung for i in range(len(ramp))], \
    f"the opening ramp is not one rung per seat: {ramp}"
refills = seating[(seating["from_step"] > 0)
                  & (seating["from_step"] >= len(ramp) * rung)]
if not refills.empty:
    prompt = refills[refills["start_step"] == refills["from_step"]]
    late = refills[refills["start_step"] > refills["from_step"]]
    for row in late.itertuples():
        # Something else must actually have been holding the trade it wanted.
        rival = seating[(seating["phase"] == row.phase)
                        & (seating["account_id"] != row.account_id)
                        & (seating["start_step"] >= row.from_step)
                        & (seating["start_step"] < row.start_step)]
        assert not rival.empty, \
            (f"A{row.account_id} was seated at {row.from_step} and made to wait until "
             f"{row.start_step} with no other entrant holding a trade in between")
    print(f"  {len(refills)} post-ramp tenancies: {len(prompt)} started on the trade they "
          f"were seated, {len(late)} pushed off a trade another entrant had claimed")

# The ladder must be legible from trade 0, which is the whole point: at trade 0
# nothing has happened yet, so anything driven only by completed trades draws
# nothing at all.
early = Simulator(cfg(7))
early.step()
early_cal = early.get_calendar()
early_cells = early_cal["cells"]
pending = early_cells[early_cells["action"] == Action.PENDING]
waiting = sorted(pending["account_id"].unique().tolist())
print(f"  after 1 trade: tenancies={len(early_cal['seating'])} cells={len(early_cells)} "
      f"pending cells={len(pending)} for accounts {waiting}")
assert len(early_cal["seating"]) == sim.config.initial_accounts, \
    "the opening batch does not occupy one seat each from trade 0"
assert len(waiting) == sim.config.initial_accounts - 1, \
    f"the waiting accounts are invisible at trade 0:\n{early_cells}"
# Each reserved seat is drawn right up to its scheduled start, so the ladder is
# a staircase from trade 0 rather than something you notice after the fact.
for tenancy in early.get_seating().itertuples():
    if tenancy.start_step > 0:
        own = pending[pending["account_id"] == tenancy.account_id]
        assert len(own) == tenancy.start_step, \
            f"A{tenancy.account_id} reserves {len(own)} trades, starts at {tenancy.start_step}"
        assert int(own["step"].max()) == tenancy.start_step - 1
slice0 = early.get_step_slice(0)
assert len(slice0[slice0["action"] == Action.PENDING]) == sim.config.initial_accounts - 1, \
    f"step slice hides the waiting accounts:\n{slice0}"
print("  OK - the ladder is visible at trade 0, in the calendar and in the step slice")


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
spans = {(t.account_id, t.phase): (t.from_step, max(t.to_step, t.start_step - 1))
         for t in seating.itertuples()}
for cell in cells.itertuples():
    span = spans.get((cell.account_id, cell.phase))
    assert span is not None, f"cell for A{cell.account_id} in {cell.phase} with no tenancy"
    assert span[0] <= cell.step <= span[1], f"cell at trade {cell.step} outside its tenancy {span}"
# Markers only ever land on a cell, never free-floating.
markers = cells[cells["marker"].notna()]
print(f"  markers: {markers['marker'].value_counts().to_dict()}")
assert (markers["action"] != Action.READY).all(), "a marker landed on an idle cell"
print("  OK - every taken trade is exactly one cell, no duplicates, none orphaned")


section("6. CHART BUILDS (Vega-Lite)")
# The window follows the run, not the horizon: a run that has barely started
# must not be drawn as 250 mostly-empty columns with the ladder crushed into the
# first few pixels. That was the single biggest legibility defect.
early_window = readable_window(early_cal["total_steps"], 0,
                               drawn_to=early_cal["drawn_to"])
print(f"  after 1 trade: drawn_to={early_cal['drawn_to']}, window={early_window} "
      f"(horizon is {early_cal['total_steps']})")
assert early_window[1] < early_cal["total_steps"] - 1, \
    "a barely-started run still reserves the whole horizon"
assert early_window[1] >= early_cal["drawn_to"], "the window clips live content"

window = readable_window(calendar["total_steps"], drawn_to=calendar["drawn_to"])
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
    rotation_calendar(early_cal, cursor=0, window=early_window,
                      width=1600).save(str(early_out), ppi=140)
    print(f"  wrote {early_out}")
except Exception as exc:  # vl-convert-python is optional
    print(f"  (PNG export skipped: {exc})")

rotation_calendar(calendar, cursor=0, window=window, pipeline_first=True)
rotation_calendar(Simulator(cfg(3)).get_calendar(), cursor=0)
print("  OK - flipped band order and a fresh calendar both render")

print("\nALL CHECKS PASSED")
