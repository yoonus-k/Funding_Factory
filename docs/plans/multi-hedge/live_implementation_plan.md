# Multi-hedge, live: what is missing and the plan to build it

Written 7 Dec 2026, after the simulator's Compare work. It reads the live system
(`src/tradesync/live/`, `src/prop_hedge/`) against what the simulator
(`docs/plans/research/hedge_engine.js`) assumes. It also reads it against the
rules in [allocator_contract.md](allocator_contract.md). Status words:

- **live**: built and running;
- **partial**: built, but not the rule the simulator measures;
- **missing**: not built.

## 0. Decided 8 Dec 2026, and built (live schema v54)

The operator's answers to §5:

| # | decision | answer |
|---|---|---|
| D1 | copier only? | **Both.** Copier and hand-traded accounts. Each account card carries the next trade's risk and RR and shows its need, whether it fits, and its rank before the trade is placed. A hand trade is never refused. |
| D2 | instruments | Gold first, but **built for several instruments and several hedges at once in a session**. |
| D3 | trailing firms | **Accepted, with dynamic K.** No refusal. |
| D4 | graduating while owing | An account **graduates once its losses, fees and buffer are back**; a payout short of that keeps the hedge and starts a new funded cycle. |
| D5 | stale float | Manual accounts: warn, never refuse. (The copier sends nothing to the factory on a stale reading; that is routing, not a refusal of a hedge.) |
| D6 | copies | **One account per signal**; several trades on different instruments and accounts at once is allowed. |
| D7 | routing | Every rule selectable; the operator's override for the next signal. |

What was built, in order of the gaps in §4:

- **G1, G2, G3, G4, G5**: `hedge/fleetrules.py` (the rules, parity-tested
  against the simulator) and `hedge/fleetroute.py` (the snapshot, the gate,
  the routing, missed signals, deadlock), called from `router.evaluate` and
  recorded by `router.route`. Policy: `factory_route_mode` (on), `routing`
  (adaptive), `tight_at` 3, `route_streak` 3, `route_fanout` 1,
  `float_floor` 0, `gate_cost_pct` 2.3, `gate_leverage` 2000,
  `gate_stale_seconds` 120, `max_open_per_symbol` 1, `plan_default_rr` 2.
- **G6, G7**: per-phase line types on `firm`, `hedger.restrike_check` on every
  prop snapshot, `restrike_mode` (on), `hedge_restrike` log; the mandate
  carries `dynamic_k` / `restrike_due` and the agent re-fetches a lineage's
  mandate after a close before hedging its next entry. The daily
  reconciliation's I5 allows one K per applied re-strike.
- **G9**: one open factory trade per symbol, never the opposite side at the
  same firm, contract size per symbol. Instrument-free sizing was already
  live.
- **G10**: `factory.graduate` keeps the lineage open while it still owes.
- **G14**: account cards with the plan fields; the routing panel on
  Factory > Now (next signal, ranked fleet, override, settings, missed
  signals, re-strikes); per-phase line types on the firm form; Arabic for
  every new string.
- **G15**: `tests/suites/test_fleet_parity.py`, `test_fleet_routing.py`.

Not built, and why: the next-trade purchase admission (G11; the simulator
measured it changes nothing under adaptive), per-account `drawn` (G12), and
the measurement export (G13). The rest of this document is the plan as it was
written on 7 Dec.

---

## 1. Verdict in one page

Most of the *plumbing* for several accounts on one hedge exists. The keyspace,
the mandate set, one agent per prop account, the hedge fan-in, matching an
account by login, the allocator record and the float-short hold are all built
and tested (`multi_hedge_build.md` Phases 0–3).

**What is missing is the decision logic the simulator is about.** Every figure
the simulator gives you assumes these five things. Live does none of them:

1. **One signal goes to ONE account.** Live sends every signal to every
   eligible factory account (`router.evaluate` gives each one a `copy`
   verdict). With two or more lineages, that is the "copies = N" case the
   simulator measured as the worst for the float. On FN 1-Step, 2 copies
   deadlocked 82.7% of fleets against 4–5% for one. **This is the single most
   dangerous gap, and it is live today the moment a second lineage opens.**
2. **Each trade is gated before it is placed.** The simulator lets a trade go
   only when its own need fits the free float, after every open trade's need
   is taken off. Live checks the float on the heartbeat, against each
   account's whole climb. When it is short it holds the NEWEST lineage, not
   the one the routing rule would skip, and nothing checks the next trade
   itself.
3. **The routing rule, adaptive with `tight_at` 3** (decided 7 Dec). Nothing
   live ranks the accounts.
4. **One position per account; a signal that comes while a trade is open goes
   to another flat account** (decided 7 Dec). Nothing live stops the copier
   adding a second position to an account that already holds one.
5. **A trailing line re-strikes K** (end of day, or on each close). Live K is
   frozen for every firm. The firm table has one yes/no for "trailing" and
   nothing per phase. On FTMO's end-of-day line, a frozen K leaves about 10×
   more of the sunk cost behind.

Around those five, there are also gaps in:
- missed-signal and deadlock reporting;
- firm rules the simulator has and the firm table does not;
- several instruments, needed for 3 trades a session;
- the dashboard surfaces;
- the "graduate while still owing" decision;
- the four live measurements the float depends on.

All are in §3.

**The good news that shapes the whole plan:** the copier can already feed a
factory account. `router.evaluate` keeps a factory lineage as a candidate when
its prop agent is watching it. So the place where "who gets this signal, and
may it go at all" must be decided *already exists*. It also runs before the
order reaches the prop account, so a blocked account really does not trade.
The simulator's "block and wait" is enforceable live. A hand-placed trade is
the exception (see D1).

---

## 2. How a trade flows today

```
trader ── places on MASTER (Trade_M) ──► /trades/open ──► router.route(signal)
                                                              │
     router.evaluate: one verdict per candidate account       │
       halted → news → node → closed → locked → recon         │
       factory account? → prop_is_watching? (else skip)       │
       daily room → fail-line proximity → risk sizing → TP trim
       _apply_fleet_cap                                       │
                                                              ▼
     EVERY factory account that passes  ──►  decision = copy  (copy-all)
                                                              │
     Trade_S on each prop terminal polls /trades/active ──► opens the order
                                                              │
     prop agent (read only) sees the fill ──► event ──► hedge agent (fan-in)
     hedge agent: lots = prop lots × K×100/size  (mandate per lineage)
                                                              │
     heartbeat ──► factory.allocation (climb reservation) ──► float-short hold
```

There is a second path that still works: the trader places a trade by hand on
a prop terminal. Nothing can gate it, because the system never writes to a
prop account. If the float cannot carry it, the hedge refuses it and the prop
trade runs naked. That is F7, the refusal lock.

---

## 3. Every simulator setting against live

### 3.1 Fleet (how signals are spent)

| simulator | meaning | live | gap |
|---|---|---|---|
| `fanout` 1 | one signal → one account | **copy-all** among factory accounts | **G1** |
| `order` adaptive, `tightAt` 3 | who gets the trade | none | **G3** |
| `policy` block | short float → the account waits | partly: the newest lineage is locked on the heartbeat | **G2** |
| `reserve` trade | gate on the next trade's need | allocator reserves the climb; a `reserve_mode='trade'` exists but only on the heartbeat | **G2** |
| `whileOpen` another | one position per account | none | **G4** |
| `sessions` × `perSession` | k signals a session, each to its own flat account | the copier sends each signal on; the k-different-accounts rule is missing | **G4, G9** |
| `floor` | float never drawn below it | none (`hedge_float_target` is the LEVEL, not a floor) | **G2** |
| `shared` true | one float for all | live (one hedge account) | none |
| `payouts` refill | a payout first refills what this account drew | `transfer_offer` prompts; nothing tracks a per-account `drawn` | **G12** |
| `admit` 0 | buy a new challenge at once | `open_lineage` checks the allocator (the climb), not the next trade | **G11** |
| `corr` | trades copied to all | the copy-all above makes this **1** live | G1 |
| `fit` skip | a trade that does not fit is passed on | refusal or hold | G2 |
| `maxDays` | horizon | n/a | none |

### 3.2 Trading and hedge

| simulator | live | gap |
|---|---|---|
| `ratio` | `factory_policy.hedge_ratio` | live |
| `allowance` 4.24 | `friction_allowance` per lineage, measured from the outcome | live (better than the simulator) |
| `cost` 2.3% of the stop | not recorded per trade | **G13**, measure it |
| `kpol` stage (frozen K) | `hedger.start_stage` | live for static lines; **G6** for trailing |
| `grad` first | `graduate` at the first payout | live; **G10** for a payout that does not clear what is owed |
| `targetMode` track, `cushion` | `payout_buffer_pct`, `payout_plan` | live |
| `wd` (trades while waiting out minimum days) | tiny-risk orders (`risk_pct` 0.001) | live, by hand |
| `refuse`, `gapChance`, `gapSize` | refusals counted; gaps not | **G13** |
| `lots`, `lotStep`, `price`, `lev` | the agent rounds to the step; `hedge_news_cap_leverage` | live |
| `dllUse` 98% | `router.daily_floor` (proximity + one trade's risk + buffer) | live, and stricter |
| win rate / edge | the trader | n/a |

### 3.3 The product (firm rules), simulator against the `firm` table

The simulator and Firm Lab (`firmlab.py` profiles, v52) have the same full
model **per phase**. The `firm` table that live accounts are measured against
has far less:

| rule | simulator / Firm Lab | `firm` table | gap |
|---|---|---|---|
| target per phase | ✓ | p1, p2, funded lock | live |
| max loss per phase | ✓ | eval, eval2, funded | live |
| **line type per phase** (static / eod / close / intraday) | ✓ | one `drawdown_is_trailing` flag | **G6, G7** |
| line stops at the start (`lock`) | ✓ | none | G7 |
| daily loss per phase | ✓ | one `daily_loss_pct` | G7 |
| minimum days per phase | ✓ | one `min_trading_days` | G7 |
| time limit | ✓ | none | G7 |
| firm max risk per trade | ✓ | none (only `max_risk_pct` on the copier policy) | G7 |
| consistency, day cap | ✓ | one `consistency_max_day_pct` | G7 |
| split, payout cycle | ✓ | ✓ | live |
| min / max payout, payout buffer | ✓ | none | G7 |
| **payout lag** (days for the money to arrive) | ✓ | none | **G7, G13** |
| refund of the fee | ✓ | `eval_fee_refundable` | live |
| activation fee, monthly fee | ✓ | none | G7 |

### 3.4 What the simulator draws that the live dashboard should show

| simulator | live |
|---|---|
| lanes: one row per account, one cell per day (trading / waiting / blocked / funded / graduated / liquidated) | Factory tab has per-lineage cards; no lanes and no "blocked, waiting its turn" state |
| float chart: balance, lowest in the day, needed for the next trades, floor | ⚖ The float, shared: the climb reservation only |
| "Trade next" ranking | missing |
| deadlock, with "Float short: add $X" | missing |
| missed signals (no flat, affordable account) | missing |
| need per trade, gate verdict per signal | missing |

---

## 4. The gaps, ranked by what they can cost

### G1. Copy-all among factory accounts *(the dangerous one)*

`router.evaluate` returns `copy` for every factory account that passes the
safety gates, so a signal is opened on all of them. With N lineages:

- every hedge loses together, which is correlation 1;
- the float needs N times one trade's need at once;
- the accounts climb in lockstep, which is the deadlock shape.

The simulator's numbers are for one account per signal.

**Fix:** a factory step at the end of `evaluate`. Gather the factory accounts
that passed every safety gate, and keep exactly `fanout` (1) of them, chosen
by the routing rule (G3), behind the gate (G2). Every other one gets a new
skip verdict, `factory_not_chosen`, which names the account that was chosen,
so the record says why. **Until this exists, `max_lineages` must stay at 1,
whatever the policy row says.** Add that as an interlock: refuse a second open
lineage while `factory_route_mode` is off.

### G2. No per-trade gate

The simulator rule (contract §4.3–4.4) is:

```
need(A)  = K_A × (take + cost × stake) + margin(A)     stake, take in % of A's size
free     = hedge equity − floor − Σ need of every OPEN pair
A may take the signal  ⇔  need(A) ≤ free
```

All of it is computable *at routing time, on the control host, in one
transaction*. That covers rule 4 of build plan §3.3: one writer, no race (F5).

- `stake` is `risk_amount / size`.
- `take` is `stake × |tp − entry| / |entry − sl|`, using the trimmed TP when
  there is one.
- `margin` is lots × contract × price ÷ the news-cap leverage
  (`hedge_news_cap_leverage`, never `order_calc_margin`).
- An open pair's need is recorded when it opens, and released when it settles.

Today:

- the allocator reserves the *climb* on the heartbeat (`reserve_mode` full,
  or `trade` from the last closed balance);
- when that is over, `_block_the_overflow` locks the **newest** lineage.

Both stay as the **path** guard (F2, liquidation) and as the monitor. The
*entry* decision moves to the gate.

**Fix:**

- a `need()` function, and a `gate()` that reads the open pairs' needs;
- each pair records its need (`hedge_position.need`, or a new `factory_gate`
  table that holds one row per open reservation);
- a stale or missing float reading means **no approval**;
- a `floor` setting.

### G3. No routing rule

The rule is adaptive with `tight_at` 3. `tight` means:

```
free < tight_at × Σ next-trade need of every account that is live,
       not waiting its days, not daily-locked
```

When the float is tight, the order is `closest`:

1. funded before evaluations, phase 2 before phase 1;
2. then the fewest trades left, which is `(target − now) / take` from
   `fleet.headroom`;
3. then the turns order.

Otherwise the order is `turns`: round robin from a stored pointer.

The first account in that order whose need passes the gate gets the signal.

**Fix:**

- `hedge/fleetrules.py`: one pure module with `need`, `trades_left`, `rank`,
  `tight` and `pick`.
- A parity test that feeds the same snapshot to `hedge_engine.js` and checks
  the same order comes out, for every `routing` value. This is the same pattern
  `test_firmlab.py` already uses.
- The turns pointer is stored in the policy state.

### G4. One position per account, and a signal while a trade is open

A factory account that holds an open position or a resting order is not a
candidate (contract §4.5.1).

- The facts are already on the server: `execution` rows that are open or
  pending for that account, and resting orders delivered and not cancelled.
- Several signals in one session then naturally land on different flat
  accounts.
- When there are none: skip with `factory_all_busy` or `factory_float_short`,
  and record the signal as **missed** (G5).

### G5. Missed signals and deadlock are invisible

**Fix:**

- **Missed signals.** A signal that no factory account took is recorded with
  its reason, either everyone busy or the float short.
- **Deadlock.** It is when every live account is blocked by the float, none is
  waiting out its days, and no payout is in flight. Raise a `critical` alert,
  **"Float short: add $X"**, where X is the smallest blocked need minus the
  free float. The Telegram alerts topic carries it. Never trade unhedged to
  break a deadlock.

### G6. A trailing line, with K frozen

FTMO 1-Step is end of day, on both its evaluation and funded stages. The
contract §4.2 table shows what a frozen K on a trailing line leaves behind, in
the "not returned, 1 in 20" column: **673 against 72** on end of day, and 803
against 71 on each close.

**Fix:**

- a line type per phase, on the firm (G7);
- `hedger.restrike(account)` at the firm's day close (eod), and on a flat
  winning close (close);
- each re-strike is a new mandate version, audited with old K, new K, room,
  owed and the closing ticket;
- `restrike_pending` while the account is not flat;
- **the agent refuses an entry whose mandate version is older than the last
  close.** An old K after a win is too big, which is over-cover, invariant 4.
- Shadow first: compute and log, do not apply.
- **Until it is on, refuse to open a factory lineage on a firm whose line
  trails.** A frozen K there is a known 10× leak.

### G7. The `firm` table cannot hold the rules

Firm Lab's profile already holds the whole product, per phase.

**Fix:** make the profile the source.

- `firm.profile_id` points at a Firm Lab profile.
- `hedger.stage_params` reads per phase from it: line type, lock, daily loss,
  minimum days, max risk, consistency, day cap, time limit, payout lag,
  payout min/max, activation fee and monthly fee.
- The old columns stay as the fallback for a firm with no profile.

One product definition then feeds Firm Lab, the simulator (export and import)
and the live ledger, which is invariant 10.

### G8. Hand-placed trades cannot be gated

Through the copier, a blocked account does not trade. By hand, it trades
**naked**.

**Fix:** decision D1. Make the copier the only way into a factory account.
- A hand trade there is flagged at once as `trade_outside_router`, with an
  alert at critical, and goes through the existing refusal path.
- The prop terminal needs the trading login for Trade_S; the prop agent stays
  read-only in its own process, as it is now.
- `prop_is_watching` already proves the two are on the same login.

### G9. Several trades a session needs several instruments

Three trades a session on gold are three correlated gold trades. The simulator
assumes independent outcomes. Live needs:

1. **The slave maps symbols per instrument.** Check how Trade_S resolves a
   master symbol on a different broker.
2. **The hedge `symbol_map` covers every instrument.** It is already a map in
   `core/config.py`.
3. **Friction is measured per symbol.** Today it is per lineage, which means
   gold.
4. **Contract size and margin per symbol** feed `need()`.
5. **Guards:**
   - at most one open trade per instrument;
   - a cap per correlated group (dollar pairs, metals, indices);
   - two accounts at the same firm never hold opposite positions on the same
     instrument (a firm's own anti-hedging rule).

**Fix:** go live with **1 trade a session, gold** (contract §4.5.2's proposed
path). Raise k only after the decided rules run clean, and one instrument at a
time.

### G10. Graduating while still owing (I11)

`graduate` retires the hedge at the first payout, whatever is still owed. On
FundingPips 2-Step, 69% of lineages still owe at that point (mean $475). The
simulator models the same thing (`grad: first`), so the two agree. The loss
is real, though, and nobody is told about it.

**Fix:** D4.

### G11. Buying the next challenge

`open_lineage` admits a lineage if the climb reservation fits. The simulator's
`admit` asks the next-trade question instead. It is a guard and not the fix:
the simulator measured that it changes nothing under closest or adaptive.

**Fix:** keep the climb check as a warning. Add an "admit only if the float
carries its first trade" setting, off by default, to match the simulator
default `admit 0`.

### G12. Per-account `drawn`, refill and sweep

The simulator tracks what each account drew from the float. A payout first
refills that, and a death sweeps back what stands above the level.

**Fix:**
- a `drawn` per lineage, computed from its pairs' realised P&L;
- `transfer_offer` amounts read from it (contract §4.7–4.8).

Low risk; the money already moves by hand.

### G13. The four numbers that decide the float are not measured

These are cost per trade (as a share of the stop), refusal rate a week, gap
size at the stop, and payout lag per firm.

**Fix:**
- record them per closed pair and per payout;
- show them beside the simulator's defaults;
- add an "export to simulator" button that writes them into a Compare
  scenario. That is the measured-live scenario, filled from the box rather
  than typed.

### G14. Dashboard

Build these, reusing the simulator's pictures where they fit:

- **Fleet lanes:** one row per account, coloured by state.
- **Float bar:** equity, floor, open needs, free.
- **Trade next card:** the ranking, `tight` or not, and each account's need
  against free.
- **Signal log:** the gate verdict for each signal (chosen, skipped, missed and
  why).
- **Deadlock banner** with the amount to add.
- **Settings form** for the new policy fields (§6).
- **Telegram:** a missed signal goes to activity; deadlock and
  `trade_outside_router` go to alerts.

### G15. Parity: one rule, two implementations

The simulator is JavaScript and live is Python. Following the Firm Lab
pattern, add `tests/suites/test_fleet_parity.py`. It runs the JS engine and
the Python module on fixed snapshots and must agree on:

- the routing order for every value;
- `need`, `tight`, the gate verdict;
- a re-strike's new K;
- the deadlock amount.

Change a rule in one and the test fails until the other has it.

---

## 5. Decisions needed before building

| # | decision | recommendation | why |
|---|---|---|---|
| **D1** | Must factory accounts be fed only by the copier? | **Yes.** Hand trades on a factory account are flagged critical. | It is the only way "blocked means waits" is true live. Otherwise every block is a naked trade. |
| **D2** | Trades a session at launch | **1, gold only**, then add instruments | The k > 1 speed-up assumes uncorrelated instruments, which live has not measured |
| **D3** | Firms with a trailing line before dynamic K is live | **Refuse to open them** | A frozen K leaves about 10× more behind |
| **D4** | Graduating while still owing (I11) | Keep hedging until the next payout **for products where it is common** (FundingPips); write it off, out loud, elsewhere | Matches what the simulator should model; never silent |
| **D5** | Gate default when the float reading is stale | **Refuse** (fail closed) | Build plan §3.4 |
| **D6** | `copies` (fanout) above 1 | **Not at launch** | Only worth it with a large float; the simulator says it is the worst choice on a tight one |
| **D7** | Who may override the routing pick | The operator, from the Trade next card, for the **next** signal only, still gated | Contract §4.5: may override, the gate still applies |

---

## 6. New settings (`factory_policy`), with defaults

| column | default | meaning |
|---|---|---|
| `factory_route_mode` | `off` | `off` (today) / `shadow` (compute and record, change nothing) / `on` |
| `routing` | `adaptive` | the only live value; the others stay in the simulator (contract §4.5) |
| `tight_at` | 3 | adaptive threshold |
| `fanout` | 1 | accounts per signal |
| `float_floor` | 0 | the float is never gated below this |
| `gate_cost_pct` | 2.3 | cost per trade, % of the stop, until measured (G13) |
| `gate_stale_seconds` | 30 | an older float reading approves nothing |
| `max_open_per_symbol` | 1 | G9 guard |
| `admit_next_trade` | 0 | G11 |
| `restrike_mode` | `off` | `off` / `shadow` / `on`, for eod and close lines (G6) |

Every new column goes into the same carry-forward list the copier's
`LIVE_POLICY_COLUMNS` uses, so a policy change cannot silently reset them.

---

## 7. The build, in order

Shadow first, then on, with the switch thrown by a person who has looked at
the numbers (build plan Part 0). Each phase lists what it ships, how it is
proven, and how to roll it back.

### Phase L0: prerequisites (operational, no code)

- The reconciliation fortnight is clean (`readiness.recon_clean_days` ≥ 14).
- Decide D1–D7.
- Size the float from the simulator's **Float vs accounts** tab, at the
  account count planned, deadlock under 1 in 100, using the routing and
  session settings decided.

### Phase L1: one rule module, parity-tested *(no behaviour change)*

- `hedge/fleetrules.py`: `need`, `trades_left`, `rank` (every routing value,
  for parity), `tight`, `pick`, `gate` and `deadlock_amount`. Pure functions
  over a snapshot.
- `snapshot(conn)` builds that input from live tables: lineages, K, headroom,
  open pairs and their needs, float equity and free margin, policy.
- `test_fleet_parity.py` (G15) against `hedge_engine.js`.
- Recording for G13: cost per trade, gap at the stop, payout lag.
- **Proof:** parity green, and planted bugs caught (a wrong tie-break, a
  missing open need, a stale reading approving).
- **Rollback:** delete the module; nothing calls it.

### Phase L2: firm rules per phase *(no behaviour change)*

- `firm.profile_id`, and `stage_params` reading the profile per phase (G7),
  with the old columns as fallback.
- The firm form on the dashboard picks or creates a Firm Lab profile.
- A refusal to open a trailing-line lineage while `restrike_mode` is off
  (D3).
- **Proof:** every existing firm reads the same numbers as before; a
  migration test for each.

### Phase L3: shadow routing *(no behaviour change)*

- `evaluate` computes the factory pick, the gate verdict, the one-position
  rule, and missed / deadlock, but **still returns today's verdicts**. It
  writes what it would have done (`routing_decision.shadow_pick`,
  `shadow_reason`, the need, and free).
- Dashboard: the Trade next card and the signal log, marked "shadow".
- Interlock: `max_lineages` above 1 is refused while `factory_route_mode` is
  `off` (G1).
- **Proof:** a week of signals with the shadow pick beside what happened. With
  one lineage, every shadow pick must equal the real one. Every disagreement
  is explained before L4.

### Phase L4: routing on, two lineages, same firm, gold, 1 a session

- `factory_route_mode = on`: one account per signal, gated, flat only; missed
  signals recorded; the deadlock alert.
- Open the second lineage (build plan Phase 2), hand-watched, float sized per
  L0.
- Hand trades on factory accounts raise `trade_outside_router` (D1).
- **Proof:** both lineages cross a stage boundary. No signal ever reaches
  two factory accounts, and no account ever holds two positions (both are
  checks in `factorycheck`). The allocator's heartbeat reservations never show
  `over` while the gate approved.
- **Rollback:** `factory_route_mode = off` and `max_lineages = 1`; retire the
  second lineage through the normal path.

### Phase L5: dynamic K on end-of-day and on-close lines

- `restrike_mode = shadow`: compute and log every re-strike, apply none.
- Agent: the mandate carries a version, and an entry refuses a mandate older
  than the last close (contract §4.2.1 step 5).
- Then `on`; FTMO-type products may be opened.
- **Proof:** at zero friction a death returns everything, simulator and Python
  both (already a Firm Lab test); a re-strike never raises K above the exact
  figure.

### Phase L6: more accounts, then more instruments

- Raise `max_lineages` step by step, re-sizing the float from the simulator
  each time.
- Add one low-correlation instrument: slave symbol mapping, hedge
  `symbol_map`, friction per symbol, margin per symbol, the per-symbol and
  same-firm guards. Measure a month, then raise trades a session to 2, then 3.

### Phase L7: intraday trailing lines (last)

Covered as far as it can be: re-strike after each close, and show the worst
case per account. Only if a product that needs it is worth buying (Firm Lab
says).

---

## 8. Tests that must exist before each phase ships

- **L1:** parity (G15); `need`, `gate`, `tight` and `pick` on fixed
  snapshots; a stale float reading never approves; open needs add up.
- **L2:** every existing firm row gives the same `stage_params` through the
  profile as before; a trailing firm is refused while re-striking is off.
- **L3:** shadow writes never change a verdict (old and new verdict lists are
  equal); with one lineage the shadow pick is always that one.
- **L4:**
  - a signal never yields two `copy` verdicts on factory accounts;
  - an account with an open position is never chosen;
  - the deadlock alert fires with the right amount;
  - a hand trade on a factory account alerts.
- **L5:** a re-strike only on a flat, winning close; an old mandate refused
  at entry; zero-friction death returns everything.
- Each new check must first be shown failing on a deliberately broken input,
  as the build plan requires.

---

## 9. What this does not change

- **K stays per lineage** (I3). The shared float decides *whether* a trade
  goes, never *how big* its hedge is.
- **No automatic top-up** of the float, and no unhedged trade to break a
  deadlock.
- **The prop side stays read-only to the factory.** Orders reach a prop
  account only through the copier, which is the existing, gated path.
- The ladder's own accounts are untouched.
