# What the server can do that the dashboard cannot

**Swept 2 Dec 2026** against `src/tradesync/live/`. Method: every
`@router.*` decorator in `routes/*.py`, every mutating `def f(conn, …)`
in `copier/control.py`, `hedge/factory.py` and `copier/fleet.py`, and
every `add_parser` in `fleetctl.py`, matched against the literal strings
the page actually builds in `web/js/dashboard.js` and `web/index.html`.

**The headline is better than expected.** 96 routes, **8 unreferenced by
the page, and 6 of those are the agent wire** — `/factory/events`,
`/factory/heartbeat`, `/factory/mandate*` are posted and polled by the
Python agents and a browser has no business calling them. The HTTP
surface is not the gap.

The gap is the repo's own rule, from `CLAUDE.md`:

> an operational fix belongs in the dashboard; a shell command is
> half-shipping.

By that measure there are **five real gaps**, and they are ranked below
by what it costs you to not have them, not by what they cost to build.

| # | capability | HTTP | page | verdict |
|---|---|---|---|---|
| 1 | **audit log** | ✅ `GET /control/audit` | ❌ | route exists, nothing reads it |
| 2 | **operators** — who may act | ❌ | ❌ | `fleetctl` only |
| 3 | **fleet reset** (`reset_fleet`) | ❌ | ❌ | no door at all |
| 4 | **firm import from YAML** | ✅ `POST /control/firms/import` | ❌ | route exists, no button |
| 5 | **payout target refresh** | ❌ | partial | computed, not re-runnable |

Everything else that looked like a gap is not one, and the reasons are
recorded in §6 so the next sweep does not re-raise them.

---

## 1. The audit log — the biggest one

**Every consequential operation in this system writes an `audit_log`
row, and there is nowhere on the page to read one.**

`safety.audit` is the chokepoint the notification channel hangs off
(`notify.AUDIT_EVENTS`), so the rows are known to be complete: a promotion,
a lock, a seat change, a cash movement, a renumber, a login adoption, a
reset — each one records the actor, the subject and the before/after.

The route is already there and already behind the dashboard key. What
is missing is the reading. Today the only way to answer *"who halted
the fleet at 03:10, and what was the balance before that edit"* is
`fleetctl audit` over SSH — at the moment you are least able to open a
terminal.

**Why it matters more than the other four:** the audit log is the only
record that outlives a `system_reset` and the only one that can answer a
question about money after the fact. It is also the natural home for
several things currently invisible: `adopt_prop_login` writes the field
every trade is attributed by, and nothing on the page shows that it
happened.

**Build:** a **🧾 Audit** sub-tab under Guardrails, beside Alerts.
One row per entry — when, actor, action, subject, and the before→after
rendered as a diff rather than two JSON blobs. Filters for actor,
action and subject id; the same cap-and-paginate shape the Trades
history uses. Server work: none.

**Effort:** half a day, almost all of it the diff rendering.

---

## 2. Operators — who is allowed to act

`fleetctl operators` lists them and `fleetctl operator add|remove`
changes them. There is **no route and no page**, so the set of people
who can act on a live fleet is editable only from a shell on the box.

That is the wrong shape for an access-control surface: it is the one
list where "I cannot check it right now" is itself the problem, and the
one most likely to be wrong after someone leaves.

**Build:** `GET/POST /control/operators`, `POST /control/operators/{id}/delete`,
and a small panel under the Firms panel on the Fleet page. The actor of
every change is already captured by `safety.audit`, so it lands in §1's
new tab for free.

**One rule to carry:** an operator must not be able to remove the last
one, the same way `firm_delete` refuses while an account still reads it.
Locking yourself out of a running fleet is not recoverable from the
browser.

**Effort:** half a day.

---

## 3. Fleet reset — an operation with no door

`control.reset_fleet` exists, is tested, and is reachable from **nothing**
— no route, no CLI subcommand, no button. It walks every account back to
eval1 and optionally re-seats (`reseat`, default off, and the reasoning
for that default is in `CLAUDE.md`).

This is the one entry on the list where my recommendation is **not** to
build a button straight away. `system_reset` already covers the
destructive case with a confirmation dialog, a preview and a cash-keeping
default that was itself a bug once. A second reset verb with
subtly different semantics, reachable in one click, is how an operator
ends up pressing the wrong one.

**Proposal:** decide first whether `reset_fleet` is still wanted at all.
If it is, it belongs **inside** the existing reset dialog as an option
("walk accounts back to eval1"), not as its own control. If it is not,
delete it — an untested-in-anger operation that nothing can call is
dead weight that reads as a capability.

**Effort:** an hour to fold in, or ten minutes to delete. Needs your
decision, not my judgement.

---

## 4. Firm import from YAML

`POST /control/firms/import` seeds a firm row from
`tradesync/config/firms/*.yaml`. The full firm CRUD is on the page
already (**🏛 Firms**), so this is a convenience rather than a missing
capability — but it is the fastest correct way to add a firm whose
numbers are already written down, and typing eight fields by hand is
eight chances to get a fail line wrong.

**Build:** one button in the Firms panel — *"import from config"* —
listing the YAML files found, with the eight numbers shown before it
writes. Server work: none.

**Effort:** two hours.

---

## 5. Payout target refresh

`factory.refresh_payout_target` recomputes `prop_account.payout_target_pct`
when `payout_target_auto` is set. It runs where the factory calls it, and
there is no way to re-run it after the inputs change — so a target can
sit stale with nothing saying so.

**Build:** expose it on the existing account edit dialog as a
*"recompute"* affordance beside the target, showing the value it would
write before it writes it.

**Effort:** two hours. Lowest value on this list; it is a correctness
nicety, not a missing door.

---

## 6. Deliberately absent — do not re-raise these

A sweep that re-reports settled decisions trains people to ignore it.

- **`/factory/events`, `/factory/heartbeat`, `/factory/mandate`,
  `/factory/mandates`** — the AGENT WIRE. Posted and polled by the
  Python agents under the master key; a browser calling them would be
  injecting events into the ledger. Their absence from the page is the
  design.
- **`fleet.register_node`, `rekey_the_day`, `open_a_fresh_day`,
  `factory_account_ids`, `is_factory_account`** — internal helpers
  called on the request path. Not operations.
- **`factory.settle_open_mirrors`** — called from `blow` and `graduate`.
  A standalone button would be "close the cover" without ending the
  lineage, which is a naked prop account on purpose. The per-pair ✕ on
  Live pairs is the operator-facing version and already exists.
- **`factory.record_allocation` / `record_reconciliation`** — written by
  the heartbeat and the `tradesync-recon.timer`. Their OUTPUT is on the
  page (the allocator card, the readiness streak); the writers are not
  operator actions.
- **`control.alerts`** — the Alerts tab is the reader.

---

## Order of work

1. **Audit log tab** (§1) — the only one that answers questions about
   money after the fact, and the route is already built.
2. **Operators** (§2) — access control that cannot be checked from the
   browser is the wrong shape.
3. **Firm import** (§4) — small, and removes eight chances to mistype a
   fail line.
4. **Payout target** (§5) — nicety.
5. **Fleet reset** (§3) — a decision first: fold into the reset dialog,
   or delete.

Items 1–4 are roughly two days together and need no schema change. Item 5
needs an answer, not an implementation.
