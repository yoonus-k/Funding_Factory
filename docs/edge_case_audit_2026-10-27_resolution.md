# Edge-case audit — what was done about it

**30 October 2026.** Every finding in `edge_case_audit_2026-10-27.md`, closed,
with the evidence for the close and the reasoning where a judgement was made.
Read beside the audit, not instead of it: the audit says why each one costs
money, and that argument is not repeated here.

Two findings are answered differently from the way the audit proposed. Both are
marked **CHANGED** and the reasoning is in full, because a fix that quietly
substitutes a weaker behaviour for the one that was asked for is worse than no
fix at all.

---

## The one-page answer

| # | Sev | State | Where |
|---|---|---|---|
| F1 | 🔴 | **fixed, CHANGED** — ceiling derived and shipped; advisory by default | both |
| F2 | 🔴 | **was already fixed** before this pass | agent |
| F3 | 🔴 | **fixed** — one property, and a test over the deployed transport | agent |
| F4 | 🟠 | **fixed** — `reported` passed; threshold put in the right unit | host |
| F5 | 🟠 | **fixed, CHANGED** — recorded, alerted, warned; no synthetic stop | both |
| F6 | 🟠 | **fixed** — slippage in money, converted per symbol | agent |
| F7 | 🟠 | **fixed** — result checked, debt retried, volume reconciled | agent |
| F8 | 🟠 | **fixed** — the ceiling is on the whole book | agent |
| F9 | 🟠 | **fixed** — a grace period, matching the host's own | agent |
| F10 | 🟡 | **fixed** — the fill mask is read | agent |
| F11 | 🟡 | **fixed** — any bus but `local` needs a control host | agent |
| F12 | 🟡 | **fixed** — counted always, degrades when it means something | host |
| F13 | 🟢 | **fixed** — a daily clock in the supervisor | agent |
| F14 | 🟢 | **fixed** — `publish` drains in order instead of jumping the queue | agent |
| F15 | 🟢 | **fixed** — measured on the heartbeat, drawn when it matters | host |
| **F16** | 🔴 | **NOT in the audit** — the two brokers do not quote to the same precision, and an unrounded price is F2's failure mode reachable by changing prop firm | agent |

**Agent** — 331 tests, plus `Tools/audit_benchmark.py`: **83 claims, each a
restatement of a finding's broken behaviour.** Run it before touching any of
the code it names; it caught two bugs in these fixes that the unit tests did
not.

**Control plane** — schema **v34**, all ten `checks/` suites green, five new
invariant suites in `factorycheck`.

The schema sequence, because it is one unit error being chased out and the
intermediate steps are confusing on their own:

| | |
|---|---|
| **v32** | capacity ceiling columns; `basis_alert_points` 400 → 300 |
| **v33** | `basis_ready_points` added at 30 — the Phase 0 gate stops sharing the alarm's column |
| **v34** | gate → **300**, alarm → **500**. The v33 literal was the plan's own unit error; see §F4. |

**Measured outcome, 1 Nov 2026.** The model's core claim is no longer a
backtest figure: over **17 settled lineages**, a blown attempt settles at
**−$24.72** against **−$600.00** unhedged — 96% of the fee recovered, fifteen
times. Pass rate 0.12 against a 0.18 break-even, so hedging is EV-positive by
a $3,243 swing, and `effectiveness` reads *"HEDGE IS EARNING ITS KEEP"*.

---

## F1 — the float could not carry the hedges 🔴 **CHANGED**

**What was built.**

1. **A ceiling derived from the float's own equity**, computed by the control
   host in `hedger.capacity_lots` and shipped on the mandate as
   `capacity_lots`:

   ```
   lots = equity × hedge_capacity_equity_share
          ────────────────────────────────────
          hedge_capacity_excursion × $-per-$1-of-instrument-per-lot
   ```

   The `$-per-$1` term is read from what the agent reports open rather than
   assumed — 100 for gold, because a lot is 100 ounces — and falls back to 100.
   Defaults 15.0 and 0.80: *survive a $15 move against the whole book on four
   fifths of equity*. On the 27 Oct float that is **0.72 lots against a policy
   ceiling of 6.00**, which is the finding, stated as a number the system now
   holds.

2. **The preflight row compares**, with three readings and nothing drawn for
   the third:

   | | |
   |---|---|
   | past the ceiling | `bad` — `1.00 of 0.72 lots`, and `$13.62 of adverse movement takes the float to zero` |
   | one more prop lot would cross it | `warn` — `0.60 of 0.72 hedge lots are open, and one more prop lot would make it 0.80` |
   | comfortably inside | nothing at all |

   The middle one is the useful warning: it is the state you can still do
   something about, and the one this row exists to catch before it becomes the
   first. One prop lot is the unit for the same reason `covers` uses it — it is
   a size a person can reason about, and the real next trade's size is not
   knowable from here. Nothing is drawn on a healthy float, because a permanent
   fourth line in the margin tile is a line nobody reads.

3. **Two alerts**, so the question is answered while nobody has the page open:
   `hedge_float_thin` (warn) when the book is past the ceiling, and
   `hedge_margin_level` (critical) under the broker's stop-out floor. Both
   clear themselves, and both go quiet when the hedge heartbeat is stale —
   a dead agent's last words are not the present tense.

4. **The aggregate is F8**, below: the ceiling is measured against open
   exposure plus the proposed trade, not against the trade alone.

**What was changed, and why.** The audit asked for `size_hedge` to **refuse**
above the ceiling, "loudly, the way it already refuses everything else it
cannot do honestly." It does not, by default. `hedge_capacity_action` is
`warn`, and `refuse` is one field on the policy form.

The reasoning, because this is the one place where the fix is weaker than the
finding:

* A refusal does not remove the risk, it **moves** it. The prop trade happens
  either way — the prop side is read-only and this system cannot stop it — so
  refusing converts "a hedge on a float that may be liquidated" into "no hedge
  at all", which is the exposure the entire system exists to remove. On the
  live numbers the ceiling is 0.72 lots and the hedge is 0.20; a strict reading
  would be fine today and would refuse everything the moment three trades were
  open.
* The two outcomes are not comparable without knowing the float and how the
  account is traded. That is the operator's information, not the agent's.
* It is consistent with the standing rule already in force for the daily-loss
  guard: **monitor, do not act.**

So the number is measured, shipped, drawn, and alerted on — every part of the
finding except the irreversible one, which is now a switch rather than a
default. A ceiling the agent silently enforces against a float nobody has
looked at is how you discover it at the worst moment.

**The fourth recommendation — "decide the float deliberately"** — is not a code
change and has not been made. `funded 6020.08, balance 1457.78`: $4,610 has
been withdrawn, and the system now says so on the gate rather than assuming
otherwise. Either the float goes back up or the hedge ratio comes down.

## F2 — a requote left the prop trade unhedged for ever 🔴 — already fixed

Verified rather than assumed, because the audit is three days old:
`LIVE_STATES` carries `unhedged`, `_open` writes it on `res.retryable or
res.venue_shut`, and `PairGuard` branch 3b retries the open on the 0.25s→60s /
5s→900s ladder. No change needed.

## F3 — the stand-down was dead code in the deployed transport 🔴

`DirectBus.last_mandate_answered` added, and the stand-down is now driven
**over `DirectBus`** in `tests/test_direct_bus.py`, not only over `HttpBus`.

The lesson is written into the property's docstring, because it will produce
the next one of these: *anything read off a bus with `getattr(..., default)`
degrades silently to that default on a bus that has not been taught it, and a
safety flag whose default means "do nothing" degrades in the dangerous
direction.*

## F4 — the basis was stored 10× too small 🟠

`reported=ev.get("basis_points")` now passed on the `HEDGE_PLACED` recompute —
the only call that ever has both prices, and the only one that was not passing
it.

Pinned in `checks/factorycheck.py` by delivering the real sequence: a market
fill with no hedge price (nothing computed), then `HEDGE_PLACED` carrying
`159.99999999985448`, and asserting the row reads **160**, not 16.

**The guess is gone entirely** (schema v33). There is no constant that could
fix the fallback: the right divisor is the *hedge* broker's point and the
control host has no connection to that broker. The column now stays NULL and
`basis_unmeasured` names the cause, because a number in an unknown unit is
worse than no number. The one exception needs no unit — identical prices are
zero points apart whatever a point is, which is the mirrored pending's
designed happy path, and the first version of this refused even that.

### The blast radius was narrower than the audit said — a correction

The audit says this column feeds *"`lambda_basis`, the friction estimate, the
cost-aware denominator that sizes K, and the Phase 0 readiness gate… all four
running on a number that is an order of magnitude wrong."* **Three of those
four are untrue**, and I repeated the claim in three comments in `factory.py`
before checking it.

`lambda_basis` is a **ratio**, and `observe_trade` is handed price units on
both sides — derived from `prop_entry`/`hedge_entry`/`prop_sl` at the
`HEDGE_CLOSED` call site, precisely so the two halves cannot drift apart. It
never reads `basis_points` at all. **K, the friction allowance and the
cost-aware denominator were never touched by this.**

What was actually wrong: the column itself, the threshold compared against it,
and the Phase 0 exit gate. That is bad enough without the embellishment, and
the corrected comments are in `_recompute_basis` and its two call sites.

### And both thresholds were still wrong after v32 — see also the arithmetic

`basis_alert_points` went 400 → 300 in v32 and then → **500** in v34;
`basis_ready_points` arrived at 30 in v33 and became **300** in v34. The whole
sequence is one unit error being chased out:

| | | |
|---|---|---|
| **gate** (`basis_ready_points`) | **300** | the MEDIAN, against the plan's economic bound: 10% of a median $3.15 stop = $0.315 = 315 pts. The plan's literal "30 pts" is $0.03 — the same unit error as the ×100. |
| **alarm** (`basis_alert_points`) | **500** | EACH FILL, against the measured distribution: 88 pairs, median 160, p90 325, max 693. At 300 it fired on one fill in seven, which is noise. $0.50 is about a sixth of a median stop and fires on the top 3%. |

Two statistics, two questions, two columns — the readiness block read the
alarm's column for both until v33, so the exit gate was satisfied by anything
at all. `on_basis_blowout` stays `alert` throughout, so none of this can close
a leg.

## F5 — the hedge is unbracketed for the opening seconds 🟠 **CHANGED**

1. **The server records the mirror's brackets** from `PROP_MODIFIED`, swapped
   (`hedge_sl = prop_tp`, `hedge_tp = prop_sl`), and only for a pair that has a
   hedge ticket — writing brackets against a hedge that does not exist would be
   inventing cover. `hedge_sl` was NULL on 57 of 57 pairs; it is now written on
   the path that has the numbers.
2. **An alert and a gate row.** `hedge_unbracketed`, warn, cleared when the
   brackets land. Warn and not critical on purpose: the hedge **is** in place
   and **is** the right size and side, and `hedge_naked` means something
   strictly worse. The two must stay distinguishable or neither is read.

   **The condition is `prop_sl IS NULL`, and the first version shipped got
   this wrong on the live box.** It asked `hedge_tp IS NULL` — measure the
   mirror — and raised against prop `2152920550` four minutes after the
   deploy, on a pair whose `prop_sl` was 3897.551 and `prop_tp` 3921.623.
   That hedge *is* bracketed: `PairGuard._reconcile_mirror` compares the leg
   the broker holds against `mirrored_brackets(prop_sl, prop_tp)` on every
   sweep and re-sends any disagreement. What was NULL was **this host's
   column**, which is only written from `PROP_MODIFIED` and had had no
   modification to write from since the deploy. The alert said "the hedge will
   not self-terminate at the broker" about a hedge that would.

   That is F9's fault in a new place, and it was caught by reading the live
   gate after deploying rather than by any test: a warning that fires on a
   healthy pair is one an operator learns to dismiss, and the real one is
   dismissed with it. So the question asked is the one this host can answer
   from its own data — **is there anything to mirror?** A prop trade with no
   stop has no exit for the hedge to copy, which is the whole of F5. When the
   prop leg *does* have a stop, the agent is the authority on whether the
   mirror carries it, and the agent already warns on its own account when the
   broker disagrees. Both the false positive and the true positive are pinned
   in `checks/factorycheck.py`.
3. **The agent says it once per pair** when a prop trade arrives with no stop —
   which the comment above `stop_points` has promised all along and which
   nothing did.

**What was changed, and why.** The audit's fourth suggestion — "consider a
protective stop on the hedge even when the prop has none, set from the capacity
ceiling" — has **not** been implemented, and should not be without a separate
decision.

A stop on the hedge that is not the mirror of a prop stop is a stop that can
fire **while the prop position is still open**. That is one leg closing on its
own, which is precisely the state the pairing invariant exists to forbid, and
it would be triggered by the market moving in the prop account's favour — the
most ordinary thing that can happen. It converts "the float might be
liquidated" into "the prop trade is reliably naked after a move of X", and does
it automatically, with no operator in the loop.

The honest answer to an unbracketed hedge on a thin float is F1's: say that the
float is thin. That is what was built.

## F6 — `deviation: 20` is two cents of gold 🟠

`Mt5Session.slippage_price = 0.40`, converted per symbol in `_deviation`:
400 points on a three-decimal gold symbol, 40 on a two-decimal one, with a
floor of 10 points so a coarse-point symbol does not inherit the same bug in
the other direction. Applied to `place_market` and `close`.

## F7 — a failed partial close still shrank the lot count 🟠

`_reduce_hedge` replaces the two lines that ignored the result. `pair.lots`
moves **only on a yes**; a no is recorded as `reduce_lots` on the pair, and
`PairGuard` branch 3c retries it on the standard ladder. A shut venue is a
`waiting`/warning, not a critical — nobody can shed a lot into a closed market.

Two further things from the same finding:

* `round(x, 2)` is now the broker's `lot_step`, rounded **down**, via
  `HedgeRole._to_step`.
* **Volume is reconciled against the broker** in `_reconcile_mirror`, which
  compared price and brackets and never size. Reported, not corrected: closing
  the difference means trusting our record over the broker's own position, and
  if the record is what is wrong, that trade is irreversible.

## F8 — no aggregate exposure cap 🟠

`size_hedge(already_open_lots=...)`, summed from `store.live_pairs()`. The
refusal names both figures — `over ceiling 0.10 with 0.06 already open — 0.04
lots of room left` — because "over ceiling 6.00" on a 0.06-lot hedge reads as a
bug until you know what else is open.

Conservative by construction: a pair in `closing`, or one held through the new
naked grace, still counts.

## F9 — a normal exit raised a spurious naked critical 🟠

`PairGuard.naked_grace_seconds = 60.0`, matching the host's
`NAKED_GRACE_SECONDS` so the two halves of the same judgement agree. The pair
is **held in its live state** while the grace runs rather than closed, so
nothing is lost by waiting: a prop leg that goes in the meantime settles
quietly, and a genuine orphan escalates with the elapsed time named in the
alert.

## F10 — `type_filling` hardcoded to IOC 🟡

`SymbolSpec.filling_mode` carries the broker's `SYMBOL_FILLING_*` mask, and
`_filling` picks IOC → FOK from it. A resting order keeps RETURN, which is the
only policy that means "leave the remainder on the book".

## F11 — `validate()` let the direct bus run with no control host 🟡

`bus != "local"` now requires both `control_url` and the dashboard key, and the
message says why a local transport still needs a remote host: `direct` changes
where the **events** go, not where authority comes from.

## F12 — a critical notification could be dropped silently 🟡

`notify.health` counts `dropped_critical` **always**, including when
`configured()` is false — which was the early return that made the one endpoint
able to report it the one place guaranteed not to.

It degrades on that count only when the channel **has delivered from this
database before**. An install that has never configured Telegram is
unconfigured on purpose and the dropped row is the documented way to read what
would have gone out; one that has delivered and is now dropping has lost its
environment. Degrading on the first would hold `/health` permanently red, which
is the same mistake `FAILED_WINDOW_HOURS` exists to undo.

## F13 — the outbox was never pruned 🟢

`Store.prune_sent()` on a daily `Clock` in the supervisor.

## F14 — events could arrive out of order after an outage 🟢

`HttpBus.publish` drains the queue in order, this event included, instead of
posting past whatever is waiting. An event can still arrive **late**; it can no
longer arrive **before** something queued ahead of it. The common path — an
empty queue — is still exactly one POST, which is asserted.

## F15 — clock skew between the two hosts 🟢

`factory.heartbeat` measures each agent's own `at` against the host's clock and
stores `clock_skew_ms` in its facts; the gate draws a `clocks` row when the two
agents are more than 500ms apart. Measured and reported, not corrected: a clock
is not something a control plane should be adjusting, and `_snapshot_covers` is
already deliberately conservative about missing information.

---

## F16 — the two brokers do not quote to the same precision

**Not in the audit.** Found while closing F4, and it is the same fault one
layer down.

The live prop account is an Exness **Standard** account and the hedge is Exness
**Raw** — both quote gold to three decimals, so every price that crosses
between them already fits and nothing has ever bitten. **That pairing is a
rehearsal.** The real prop side is a firm — FundedNext, FTMO, Funding Pips —
quoting gold to **two or three** decimals depending on the firm and the server.

`mirrored_brackets` is a straight swap, and `place_market`, `place_pending` and
`modify` all did `float(sl)` on the result. So the hedge broker is handed a
price spelled by a different broker's feed. One digit too many and MT5 answers
**10015 INVALID_PRICE** or **10016 INVALID_STOPS** — and neither is in
`_RETRYABLE` nor `_VENUE_SHUT`, so `_open` writes `refused`, which is not a
live state, `PairGuard` never looks at the pair again, and **the prop position
runs uncovered for the rest of its life.**

That is F2's failure mode, reachable by nothing more than signing up with a
different prop firm.

**What was built:**

1. **`Session._px(symbol, price)`** rounds every outgoing price to the hedge
   symbol's own `digits`, applied at all six call sites across the three
   request builders. `None` passes through, because an absent bracket is not a
   price and `mirrored_brackets` returns `None` whenever the prop leg has no
   stop.
2. **The guard compares what it asked for.** `_reconcile_mirror` weighed the
   broker's leg against the prop side's *unrounded* number, which is the wrong
   comparison: the leg can only ever hold what we actually sent.

   **A correction, because the first version of this section overstated it.**
   It claimed a two-digit mismatch would walk through
   `bracket_tolerance_points` and re-send the same modification twenty times a
   second. It cannot:

   | | moves a price by | tolerance | |
   |---|---|---|---|
   | rounding to `digits` | ≤ point/2 | 1.0 × point | **always within half** |
   | snapping to a coarse `tick` | ≤ tick/2 | 1.0 × point | **exceeds it when tick > 2·point** |

   A digit mismatch is always inside half the tolerance, independent of how
   many digits the prop side carries — the ratio is 1:2 by construction. I
   wrote the test for the hammering, it **passed with the fix removed**, and
   that is how the error was caught. A claim that cannot fail is not a claim.

   What *can* outrun the tolerance is `trade_tick_size` coarser than two
   points — a symbol quoting five decimals and trading in half-pips. So `_px`
   snaps to the tick and then trims to the digits, because the division
   reintroduces binary noise. Measured on `XAUUSDr` 30 Oct: tick == point ==
   0.001 and `stops_level` 0, so **this account is in the safe case today and
   the prop firms are the unknown.** The new test uses a 0.05 tick against a
   0.001 point and fails without the guard's rounding.

   The *rejection* risk was never overstated and is unchanged: an unrounded
   price is 10015/10016, neither retryable nor venue-shut, so `refused` and a
   prop trade uncovered for life.

   The fake also had no `_px` at all, so this branch had never been executed
   by any test — and the fake's gold is 2-decimal while production's is 3, so
   that divergence was there the whole time. Same argument the codebase
   already makes about `modify` and a resting order: the one bug neither the
   fake nor the real session can show is the one where they agree.
3. **The `×100` guess is gone from the host.** `_recompute_basis` had no
   correct constant available to it: the right divisor is the *hedge* broker's
   point and the control host has no connection to that broker. It now records
   **NULL** and raises `basis_unmeasured` naming the cause. A number in an
   unknown unit is worse than no number — that is the whole of F4.
4. **The agent reports the unit.** `hedge_point`, `hedge_digits`,
   `hedge_contract_size` and `hedge_filling_mode` ride on the heartbeat, so the
   host never has to guess any of them again.
5. **The Phase 0 gate stopped sharing the alarm's threshold** (schema v33, and
   the second half of F4). `readiness` read `basis_alert_points` — the level a
   loose fill gets shouted about, 400 on this box — for *"basis tight enough
   for the model's numbers to be achievable"*. So the exit gate was satisfied
   by anything at all. With the basis finally in the right unit the two cannot
   be reconciled: an alarm at 30 fires on every fill (the measured basis is
   ~160 pts) and a gate at 300 passes a basis six times looser than the
   figures the model's returns were computed against. `basis_ready_points`
   defaults to the plan's 30; `basis_alert_points` defaults to 300.

   The dashboard hint for that field read *"30 pts ≈ $0.30 on gold"*, which is
   wrong by exactly ten and is very likely where the whole confusion began.
   `XAUUSDr` quotes to three decimals: one point is $0.001 and thirty of them
   are three cents.

## §7, the pattern underneath

The audit named it: *a safety mechanism that is written, tested, and not wired
to the path that matters.* Four of the fourteen were that shape, and the
defence it proposed — **test against reality, not against the record** — is what
the new tests do:

* F3 is driven over `DirectBus`, the transport both agents actually run, not
  over `HttpBus` where it already passed.
* F4 is pinned by delivering the real two-event sequence in the real order,
  not by calling `_recompute_basis` directly.
* F7 is pinned by making the broker refuse and then asserting the **record**
  did not move.
* F1 is pinned on the live numbers of 27 Oct, so the ceiling it computes is
  checkable against the float that prompted the finding.

One more was added to the list by this pass, and it is worth keeping: a
`sqlite3.Row` column name that does not exist raises only when the branch runs
(`volume` for `lots` in `_check_unbracketed`), and a policy key absent from
`POLICY_DEFAULTS` reads as `None` through `policy()` rather than failing
(`hedge_margin_level_bad`). Both were caught by a check that ran the path. A
monitor that silently reads `None` and never fires is the §7 pattern wearing a
different hat.
