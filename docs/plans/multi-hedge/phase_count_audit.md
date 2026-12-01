# What assumes exactly three phases

*Audited 1 Dec 2026 against the live tree. Multi-hedge build item 2.*

The ladder is `eval1 → eval2 → funded`, and the question this answers is what
it would actually cost to take on a firm that does not run two evaluation
steps — a one-step challenge, or a three-step one.

**The short answer: the phase count is not a number anywhere. It is the shape
of the `firm` table.** Everything else is a vocabulary problem and is now
solved; the table is not, and it is the part that would take a migration.

---

## 1 · The vocabulary — fixed, one place

The three words were written out as literals in **twelve** places across five
modules: a CHECK constraint, four tuples (`hedger.STAGES`,
`factory.STAGE_NEXT`, `factory.OPEN_STATUSES`, `factory.LADDER` — the last
being a third copy of the first), three argparse `choices=`, two `not in (...)`
guards in `control.py`, and two `<select>`s on the dashboard.

They now come from one place:

```python
schema.PHASES          = ("eval1", "eval2", "funded")
schema.PHASE_NEXT      = {"eval1": "eval2", "eval2": "funded"}
schema.PHASE_CHECK_SQL = "CHECK (phase IN ('eval1', 'eval2', 'funded'))"
```

It lives in `schema` rather than in `hedger` because `schema` is the one module
every other can import without a cycle — `copier/control.py` must not import
`hedge/`, since `hedge/factory.py` imports `control`. And it sits beside the
CHECK constraint it builds, so the vocabulary and the thing enforcing it cannot
drift.

The two dashboard `<select>`s still carry the words as markup. They are a form
offering a choice, not a rule, and a phase missing from a dropdown is a
visible gap rather than a silent one.

## 2 · The phase COUNT — not fixed, and not cheap

`firm` stores each phase's numbers as **columns**:

| phase | target | max loss |
|---|---|---|
| eval1 | `eval_p1_target_pct` | `eval_fail_pct` |
| eval2 | `eval_p2_target_pct` | `eval2_fail_pct` |
| funded | `funded_lock_pct` | `funded_fail_pct` |

`hedger.stage_params` maps phase → column with an `if/elif` chain. So adding a
word to `schema.PHASES` buys nothing on its own: the new phase has no target
and no fail line, and `stage_params` falls off the end of its chain.

**A three-step firm** needs: two new columns, a new word, a `stage_params`
branch, a `REQUIRED_FIRM_FIELDS` entry, and two form fields. Mechanical, about
an hour, and a migration — but every existing firm row stays valid because the
new columns are nullable for firms that do not use the step.

**A one-step firm** is the harder one, and the tempting shortcut is wrong.

## 3 · Why faking a one-step firm is worse than not supporting one

The obvious hack is to set `eval_p2_target_pct = 0` so eval2 passes
immediately. Four things break, and three of them are money:

- **`advance` opens a stage for it.** `hedger.start_stage` re-strikes K at
  every stage boundary (invariant I5), so a phantom eval2 means K is re-struck
  twice for one real evaluation — on a `sunk_cost` that now includes a stage
  that never traded.
- **The journey draws it.** One panel per stage, so the lineage shows a stage
  with no events, no prop movement and a base nobody ever traded against.
- **`effectiveness` counts it as passed.** The pass rate the whole economic
  argument rests on is measured per stage, and a free pass inflates it.
- **`graduate`'s carry** reads the sunk accumulated across stages, so the
  phantom stage's zero-trade friction allowance still lands in the total.

The honest shape is `PHASE_NEXT = {"eval1": "funded"}` **per firm** — the
successor map becomes a property of the firm row rather than a module
constant. That is the real change, and it is the one that should be made when
a one-step firm is actually bought, not before: it turns a dict lookup into a
per-firm read in `advance`, `open_lineage`, `stage_params`, the journey and the
funnel, and doing it speculatively means five code paths carrying a
generalisation nothing exercises.

## 4 · What is NOT affected

- **The simulator.** `engine/pipeline.py` has its own `STAGES` and builds the
  ladder from `defaults.yaml`'s `phases:` block, which is already a list — it
  has been count-agnostic since the P1/P2/Funded flattening. Nothing in
  `tradesync/models/` or `tradesync/engine/` reads the live vocabulary, and
  nothing should: the two are separate ladders that happen to agree today.
- **`notify.PHASE_SHORT`** is a display map (`eval1 → P1`). A missing key
  degrades to the raw word, which reads fine.
- **The hedge arithmetic.** K, φ, the carry and the daily line are all per
  stage and know nothing about how many stages there are.

## 5 · Verdict

Vocabulary: **done**, one constant, no behaviour change.
Count: **three steps costs an hour and a migration; one step costs a per-firm
successor map.** Neither is urgent, and neither should be built until a firm
that needs it is bought — but the shortcut for the one-step case must not be
taken, for the reasons in §3.
