# the reference architecture Simulator — Visualization & Traceability Plan

> **STATUS: implemented.** The charts, the rotation calendar and the
> account-level drill-down all ship in `tradesync/viz/` and the Streamlit app. Kept
> as the record of what each view is for.

**Goal:** see the whole machine at a glance, then trace any single account down to the individual trade that killed it — without switching tools or reading raw CSVs.

This document is a plan only. Nothing here is implemented yet.

> **Historical — superseded.** Kept for the diagnosis in §1 and the colour system in §3, both
> of which still hold. Two things in it are now wrong: the lead chart is the tier grid in
> [platform_plan.md](../copier/platform_plan.md) §2, not the fleet timeline of §4/L2; and **`stream_offset`
> no longer exists** (§1.5, §4/L4). Per-account offsets into the trade stream let one trader
> win a trade on one account and lose it on another at the same moment. Every account live on
> a step now takes that step's trade, so there is no "market window per account" to draw —
> `viz.deployment_overlap` shows concurrency instead.

---

## 1. Why the current view is confusing

These are not styling complaints. Each one is a specific defect that makes the chart say something untrue.

### 1.1 The Sankey is not a flow diagram

In [dashboard.py:277-311](../dashboard.py#L277-L311), each account contributes **exactly one link**, chosen from its *current* status. That makes it a snapshot histogram wearing Sankey clothing — there is no flow in it.

Three consequences, all visible in the current screenshot:

- **The chain breaks into islands.** A stage with nobody in it *right now* emits no links at all, so "P2 Buffer" and "P2 Testing" vanish and the diagram splits into a floating `Factory Entrance → P1 Testing` fragment and a separate `Funded Buffer → Funded Fleet → Payout Vault` cluster. Nothing connects them.
- **Attrition is deliberately hidden.** [Line 278](../dashboard.py#L278) — `if a.status == "failed": continue` — drops every blown account. The primary visual is survivorship-biased by construction, and the header openly admits it: *"2 Total Blown (Hidden)"*. In a prop-firm model, **attrition is the main result**. Hiding it removes the point.
- **Width encodes nothing.** Every link is `value=1`. The "Payout Vault" ribbon means "how many accounts ever paid," not how much money — so the widest ribbon on screen is not the biggest number.

### 1.2 Accounts and money are mixed in one flow

A Sankey conserves what flows through it. An account that locks a payout and keeps trading has not *left* the fleet, so drawing `Funded Fleet → Payout Vault` as an account link double-counts it. **Accounts and dollars are two different flows and need two different diagrams.** This is the root modelling error behind 1.1.

### 1.3 The timeline collapses each life to one color

[dashboard.py:379-387](../dashboard.py#L379-L387) draws one bar per account, colored by its **final** status. You cannot watch A7 move `eval1 → eval2 → funded`. The most interesting object in the whole model — a lifecycle — is flattened to a single block.

It also misuses `px.timeline` (which expects datetimes) and then mutates `d.x`/`d.base` afterwards to fake numeric steps ([lines 416-418](../dashboard.py#L416-L418)), which desyncs the hover data from the bars.

### 1.4 The capacity strip is wrong

"P1 Factory **1 / 5** Running" and "P2 Factory **0 / 5** Running" ([lines 247](../dashboard.py#L247), [252](../dashboard.py#L252)) are hardcoded. The pipeline is **strictly sequential** — `_manage_pipeline` permits at most *one* active P1 and *one* active P2. The real denominator is 1; the 5 is the *buffer* cap, a different quantity. As drawn it implies 80% idle capacity that cannot exist.

### 1.5 The diversification work is invisible

`stream_offset` / `stream_index` — which market window each account trades, the mechanism that makes the Revolving Door work — has **no visual at all**. Same for `regime`, which is recorded on every trade and never plotted.

### 1.6 There is no way to trace one account

There is no drill-down. Answering *"why did A12 blow up?"* means scrolling a flat log of thousands of rows.

### 1.7 Color is doing the wrong job

The current map is gold / orange / lightgrey / mediumseagreen / salmon / royalblue — a **rainbow across an ordered progression**. Ordered stages want an ordinal ramp; failure wants a status color. Rainbow-on-ordinal is a documented anti-pattern: it burns the only free channel on information the chart's own geometry already shows.

---

## 2. Design principles

1. **Two modes, one data model.** An `Executive / Analyst` toggle changes *what is shown*, never *what is computed*. No divergent code paths — that is how the CLI and engine drifted apart.
2. **Never hide attrition.** Blown accounts appear in every view. If a number excludes them, the label says so.
3. **One question per chart.** Each chart carries a subtitle stating the question it answers. If it can't be stated in one line, the chart is doing two jobs and should be split.
4. **Everything drills to the trade.** Any mark should lead to the account, and any account to the trade that changed its state.
5. **One filter row scopes everything** — step range, phase, account, outcome — applied above all charts, never per-card.
6. **Color has a job.** Ordinal for stages, status for outcomes, categorical for identity, sequential for magnitude. Never mixed.
7. **A table twin for every chart.** Every value readable without relying on hover or hue.

---

## 3. Color system (validated, not eyeballed)

Streamlit dark surface is `#0E1117`. All three palettes below were run through the validator against that exact surface.

**Pipeline stages — ordinal blue ramp** (progression toward payout):

| Stage | Hex |
|---|---|
| Purchased / P1 | `#184f95` |
| P2 | `#2a78d6` |
| Funded | `#5598e7` |
| Paid | `#9ec5f4` |

> `ALL CHECKS PASS` — lightness monotone, adjacent ΔL ≥ 0.06, light-end contrast 2.33:1, single hue (spread 3°).

**Account outcome — status palette** (fixed, never themed, always with an icon + label so hue never carries meaning alone):

| Role | Hex | Use |
|---|---|---|
| good | `#0ca30c` | paid out / locked |
| warning | `#fab219` | in drawdown, near fail threshold |
| serious | `#ec835a` | resting (rotation off-duty) |
| critical | `#d03b3b` | blown |

**Series identity — categorical slots** (for multi-line traces, max 5):

`#3987e5` · `#d95926` · `#199e70` · `#c98500` · `#d55181`

> `ALL CHECKS PASS` — worst adjacent CVD ΔE 8.4, normal-vision ΔE 19.3, all ≥ 3:1 contrast.

**Magnitude / heatmaps:** single-hue blue ramp, `#cde2fb` → `#0d366b`.

**Never:** a rainbow across stages; a status hue reused as a series; a value-ramp on nominal categories; dual-axis plots.

---

## 4. The layer stack

`E` = visible in Executive mode, `A` = Analyst only.

### L0 — Command Deck `E`
Hero figure (net equity) + KPI row + the existing Revolving Door health check. Stat tiles, not charts. Add a **capacity strip** with correct denominators (P1 1/1, P2 1/1, buffers n/5, fleet n/max_concurrent_funded).

### L1 — Lifecycle Funnel `E` — *the Sankey fix*
**Question:** of every account ever bought, where did they all end up?

**Cumulative** account flow across the whole run, with explicit failure sinks:

```
Purchased ─┬─→ P1 Passed ─┬─→ P2 Passed ─┬─→ Funded ─┬─→ Still Running
           └─→ P1 Blown   └─→ P2 Blown   │           └─→ Funded Blown
                                          └─→ Completed
```

- Link width = **account count**, and every account appears on exactly one path.
- Failure sinks in status-critical; stages in the ordinal ramp.
- A conservation assertion in code: inflow to each node must equal outflow. This is what would have caught the current bug.
- Paired with a **funnel table**: entered / passed / blown / pass-rate per stage — the direct analogue of the source doc's `1000 → 124 → 35 → 4`.

Money is deliberately **not** in this diagram (see L3).

### L2 — Fleet Timeline `E` + `A`
**Question:** when was each account alive, what phase was it in, and what happened to it?

Rebuilt as a horizontal swimlane per account (`go.Bar` with `base`, not `px.timeline`):
- **Segmented by phase** — one segment per phase the account passed through, in the ordinal ramp, with a 2px surface gap between segments.
- **Event markers** on the lane: ▲ payout locked (good), ✕ blown (critical), ░ resting (serious).
- Sorted by start step so the stagger is visually obvious.
- Executive mode collapses to the funded fleet only; Analyst shows all accounts including evals.

### L3 — Money Flow `E`
**Question:** where did the cash actually go?

A **waterfall**: starting bankroll → eval fees paid (−) → payouts locked (+) → ending bankroll. Sourced from `cash_events`, which already records every movement.

Plus the existing equity lines (net equity / locked payouts / bankroll) — one axis, three series, never dual-axis. Flag the `net_equity` double-count in the subtitle rather than silently plotting it.

### L4 — Market & Diversification `A`
**Question:** are the accounts really on different variance cycles?

- **Market window map** — for each account, which slice of the shared stream it reads (`stream_offset`), drawn as offset lanes over the stream. This is the picture that makes the staggering legible.
- **Regime ribbon** — a thin band under the equity chart showing the regime at each step.
- **Correlation matrix** — pairwise account return correlation as a heatmap (sequential ramp), with the effective-N figure. Turns the number already in `get_diagnostics()` into something you can see.

### L5 — Account Inspector `A` — *the "trace everything" layer*
**Question:** what exactly happened to account N?

Pick an account (or click through from L1/L2) and get:
- its **balance curve** over its lifetime, with the pass/fail/lock thresholds drawn as reference lines;
- **phase transitions** annotated on the curve;
- its **market window** (which stream indices it consumed);
- **its own trade log**, filtered to that account;
- a state-change table: `step · from → to · reason · pnl · balance`.

This is the single highest-value addition, and it's the one thing no current view provides.

### L6 — Trade Microscope `A`
Full log with the filter row applied: step range, account, phase, outcome, reason, regime. Includes the `skipped` and `rotation_rest` rows the engine now emits (currently invisible). Sortable, exportable to CSV.

### L7 — Distribution `E` + `A`
The existing Monte Carlo panel, extended with the per-run correlation and effective-N columns already being collected, plus a p05/median/p95 summary — since the staggering result shows up in the **tail**, not the median, the current mean-only tiles miss the actual finding.

---

## 5. Data plumbing required

The dashboard should be a thin renderer; today it re-derives everything inline. Add to `Simulator`:

| Method | Returns | Feeds |
|---|---|---|
| `get_lifecycle()` | one row per state transition: `account_id, step, from_state, to_state, reason` | L1, L2, L5 |
| `get_funnel()` | cumulative stage counts + failure counts, conservation-checked | L1 |
| `get_account_trace(id)` | that account's trades, transitions, balance series, stream window | L5 |
| `get_equity_by_account()` | per-account balance series over steps | L2, L4, L5 |

Most of this is already *implicit* in `trade_events` (`status_before` / `status_after` / `reason` carry every transition) — it needs surfacing, not new simulation state. `stream_index` and `cash_events` are already there.

---

## 6. Implementation phases

| Phase | Scope | Value | Risk |
|---|---|---|---|
| **1** | L1 funnel rebuild + capacity-strip fix + color system | **Highest** — fixes the actively misleading chart | Low |
| **2** | L5 Account Inspector + `get_account_trace()` | **Highest** — the traceability you asked for | Low |
| **3** | L2 Fleet Timeline rebuild (drop `px.timeline` hack) | High | Medium — replaces working-ish code |
| **4** | L4 Market & Diversification | High — makes the new engine work visible | Low |
| **5** | L3 money waterfall + L7 distribution extension | Medium | Low |
| **6** | Filter row, table twins, caching, CSV export | Medium | Low |

Phases 1 and 2 together already resolve the two complaints that started this: *"the chart is not showing the full info"* and *"I want to trace everything."*

---

## 7. Performance

[dashboard.py:221-223](../dashboard.py#L221-L223) rebuilds three DataFrames from scratch on **every** Streamlit rerun — every slider nudge, every button. At ~10k trade events that becomes the dominant cost.

Fix: wrap derived frames in `st.cache_data` keyed by `(id(sim), sim.current_step)`, so stepping invalidates but widget interaction does not.

---

## 8. Open questions

1. **Default mode** — should the dashboard open in Executive and let you switch to Analyst, or open fully expanded?
2. **Executive scope** — should Executive mode hide eval accounts entirely and show only the funded fleet, or show everything at lower detail?
3. **Account cap for L2/L5** — long runs produce 30+ accounts. Cap the timeline to the N most recent, or paginate?
4. **Keep the current tabs?** The proposed layers don't map 1:1 onto the existing five tabs; I'd restructure rather than bolt on.
