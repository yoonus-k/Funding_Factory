# Plans

Thirty documents in one flat list, which is why this index exists. They are
grouped by **the part of the system they change**, matching the split in
`CLAUDE.md`: the agents, the control plane, the simulator — plus the work
that is research rather than implementation.

**Most of these are already built.** A plan here is the reasoning that
produced the code, kept so the next person does not re-derive it; the status
line at the top of each one says whether it shipped, and that line is the
first thing to read.

---

## [factory/](factory/) — the Funding Factory

The hedge agent (`prop_hedge/`) and the hedger, the Factory tab, the money.

| plan | status |
|---|---|
| [funding_factory_plan](factory/funding_factory_plan.md) | **built and running** — the implementation plan for the whole thing |
| [hardening_plan](factory/hardening_plan.md) | hardening it for production; read out of the running code, not inferred |
| [hedge_accounts_and_money_plan](factory/hedge_accounts_and_money_plan.md) | **implemented** — hedge accounts, the money, a Factory tab that stops hiding things |
| [money_migration_plan](factory/money_migration_plan.md) | **applied** — rewriting the money record so the hedge system reads on its own |
| [factory_journey_plan](factory/factory_journey_plan.md) | **shipped, all five phases** — the attempt journey |
| [factory_entry_at_any_phase_plan](factory/factory_entry_at_any_phase_plan.md) | §2 **built and deployed** — the factory takes any phase and feeds the ladder |
| [daily_loss_guard_plan](factory/daily_loss_guard_plan.md) | **built**, and twice corrected since |
| [hedge_gate_plan](factory/hedge_gate_plan.md) | the READY / BLOCKED light on the header strip |
| [dynamic_hedge_plan](factory/dynamic_hedge_plan.md) | **plan, not implemented** — recovering what execution takes out |
| [modes_and_operability_plan](factory/modes_and_operability_plan.md) | part 1 shipped, part 2 half shipped — local mode and operability |
| [gui_refactor_plan](factory/gui_refactor_plan.md) | **shipped** — the setup window, rebuilt |

## [copier/](copier/) — the control plane

`src/tradesync/live/`: the fleet, the router, the guards, the dashboard.

| plan | status |
|---|---|
| [production_plan](copier/production_plan.md) | **all six phases implemented** — from simulator to trading system |
| [platform_plan](copier/platform_plan.md) | mostly implemented — from simulator to control room |
| [news_plan](copier/news_plan.md) | **built**, shipped OFF (`news_guard_enabled = 0`) |
| [dashboard_refactor_2026-10-15](copier/dashboard_refactor_2026-10-15.md) | **all eight phases built, tested, deployed** |
| [terminal_control_plan](copier/terminal_control_plan.md) | **plan only** — terminal control from the dashboard |
| [notion_tracking_plan](copier/notion_tracking_plan.md) | **not built** — kept so the reasoning survives if Notion is ever wanted |

## [multi-hedge/](multi-hedge/) — the current project

Several prop accounts sharing one hedge float. **Nothing is built**; the
simulator work is done and it did not give the expected answer.

| document | what it is |
|---|---|
| [multi_hedge_plan](multi-hedge/multi_hedge_plan.md) | the nine tasks from the November meetings, grouped and refined |
| [multi_hedge_build](multi-hedge/multi_hedge_build.md) | what the live system needs **first** — five assumptions, eight invariants, phased |
| [multi_hedge_simulator](multi-hedge/multi_hedge_simulator.md) | how the simulator was extended to a fleet |
| [multi_hedge_findings](multi-hedge/multi_hedge_findings.md) | **what it measured** — start here |

**Read the findings before the build plan.** Sized so it can never liquidate,
a shared float was measured to be exactly as capital-efficient as separate
floats, which cannot liquidate at all. Whether the project is worth doing is
an open question, not a settled one.

## [simulator/](simulator/) — the Monte Carlo simulator

`tradesync/engine/` and the dashboard it drives.

| plan | status |
|---|---|
| [redesign_plan](simulator/redesign_plan.md) | **implemented** — aligning the simulator with the doctrine |
| [visualization_plan](simulator/visualization_plan.md) | **implemented** — visualization and traceability |

## [scaling/](scaling/) — more than one of anything

A second trader, a second operator, a second box.

| plan | status |
|---|---|
| [profile_layer_plan](scaling/profile_layer_plan.md) | **built and deployed** — several people, one architecture |
| [onboarding_plan](scaling/onboarding_plan.md) | **built** — a second operator, own PC and own VPS |
| [profiles_plan](scaling/profiles_plan.md) | **planned, not built** — a second trader; also holds the signal-relay design |

## [research/](research/) — studies, not implementation

Nothing here changes the system. These are models and comparisons used to
decide what the system should do.

| document | what it is |
|---|---|
| [prop_product_comparison](research/prop_product_comparison.md) | FTMO 1-Step vs FN 1-Step vs FN 2-Step through the hedge |
| [trailing_hedge_review](research/trailing_hedge_review.md) | trailing drawdown and the ratcheting hedge, traced on $100,000 |
| [stellar_1step_vs_2step.xlsx](research/stellar_1step_vs_2step.xlsx) | the comparison as a workbook — 10 sheets, 995 formulas |
| [hedge_simulator.html](research/hedge_simulator.html) | the interactive simulator: single account and fleet modes |

---

## Where a new plan goes

By the part of the system it changes, not by when it was written. If it
changes nothing — a comparison, a model, a study — it is research.

A plan that has shipped stays here. The status line is what tells you, and
keeping the superseded reasoning is the point: several documents in
`factory/` record a decision being reversed, and the reversal is the useful
part.
