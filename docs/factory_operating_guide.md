# Running the factory — the operating guide

*2026-10-12, with §3 re-measured 2026-10-18*

How a challenge goes from bought to paid out, what each button does to the
money, and how to rehearse the whole thing on the two Exness accounts you
already have.

Every number in here was produced by running the live code against **your** firm
(`FTMO-100k-Hedge`) and **your** policy (hedge ratio 1.0, N = 3/3/5), not by
arithmetic in a document.

---

## 1. What a lineage is

**One lineage = one challenge attempt, from the moment you pay for it to the
moment it is settled.** It is a single prop account's whole life.

Concretely it is a `prop_account` row plus its `hedge_ledger` row, and it ends
exactly one of three ways:

| Ending | What it means | Button |
|---|---|---|
| **blown** | the account hit its max loss. A real loss, counted in the pass rate | ▼ |
| **paid out** | a funded account withdrew. The lineage has done its job | 💰 |
| **deleted** | it should never have existed — a rehearsal, a typo, a wrong firm | 🗑 |

The word matters because the hedge is sized against the lineage's **sunk cost**:
the fee you paid, plus what the hedge spent getting through each stage it
passed. A new lineage starts its sunk cost over from its own fee. Nothing
carries across.

A lineage moves through up to three **stages** — `eval1`, `eval2`, `funded` —
and **K is frozen for the whole of each one**. K is the hedge in dollars per 1%
of prop drawdown, and it is recomputed only when a stage changes.

---

## 2. The flow

```
                    ┌─────────────────────────────────────────┐
                    │  ＋  BUY A CHALLENGE                     │
                    │  fee 600 → sunk 600 → K 66.67           │
                    │  hedge = 0.0667 lots per prop lot        │
                    └────────────────┬────────────────────────┘
                                     │
                            ┌────────▼────────┐
                            │  eval1  TRADE   │◄─── you trade the prop account
                            │  target +10%    │     by hand or by EA.
                            │  max loss  −9%  │     The agent mirrors every
                            └───┬─────────┬───┘     fill onto the personal one.
                   hit +10% ────┘         └──── hit −9%
                       │                         │
          ┌────────────▼────────────┐   ┌────────▼─────────────────────────┐
          │ ▲ PASSED                │   │ ▼ BLOWN                          │
          │ books 666.67 premium    │   │ hedge has returned 600           │
          │ sunk 1,266.67 → K 140.74│   │ LINEAGE NET ≈ $0 ──────┐         │
          │ books reset to 100k     │   │ account closed         │         │
          └────────────┬────────────┘   └────────────────────────┼─────────┘
                       │                                         │
              ┌────────▼────────┐                                │
              │  eval2  TRADE   │                                │
              │  target  +5%    │                                │
              │  max loss −9%   │                                │
              └───┬─────────┬───┘                                │
          +5% ────┘         └──── −9% ──► ▼ BLOWN, net ≈ $0 ─────┤
              │                                                  │
   ┌──────────▼──────────────┐                                   │
   │ ▲ PASSED                │                                   │
   │ books 703.70 premium    │                                   │
   │ sunk 1,970.37 → K 197.04│                                   │
   └──────────┬──────────────┘                                   │
              │                                                  │
      ┌───────▼─────────┐                                        │
      │ funded  TRADE   │                                        │
      │ lock     +5%    │                                        │
      │ max loss −10%   │                                        │
      └───┬─────────┬───┘                                        │
   +5% ───┘         └──── −10% ──► ▼ BLOWN, net ≈ $0 ────────────┤
      │                                                          │
┌─────▼───────────────────────────┐                              │
│ 💰 PAYOUT                        │                              │
│ withdraw at the firm FIRST,      │                              │
│ then type the NET you received   │                              │
│ lineage retired, hedging stops   │                              │
│ LINEAGE NET ≈ +2,030             │                              │
└─────┬────────────────────────────┘                             │
      │                                                          │
      └──────────────► ＋ BUY THE NEXT CHALLENGE ◄───────────────┘
```

---

## 3. Your numbers, stage by stage

`FTMO-100k-Hedge`: $600 fee, $100k, +10% / +5% targets, −9% eval max loss,
−10% funded max loss, 80% split. Policy N = 3/3/5, hedge ratio 1.0.

**These are the FRICTIONLESS figures** — K = sunk ÷ max-loss%, with nothing
subtracted for what the hedge costs to run. Read them first, because they are
the shape of the design; §3a has what the broker actually charges.

| stage | sunk | **K** | lots per prop lot | target | max loss | risk/trade | RR | hedge per trade | **a FAIL returns** | a PASS costs |
|---|---|---|---|---|---|---|---|---|---|---|
| eval1 | 600.00 | 66.67 | 0.0667 | +10% | −9% | 3.00% | 3.33 | 200.00 | **600.00** | 666.67 |
| eval2 | 1,266.67 | 140.74 | 0.1407 | +5% | −9% | 3.00% | 1.67 | 422.22 | **1,266.67** | 703.70 |
| funded | 1,970.37 | 197.04 | 0.1970 | +5% | −10% | 2.00% | 2.50 | 394.07 | **1,970.37** | 985.19 |

Read the two bold columns together. **A full max-loss breach returns exactly
what has been sunk** — that is the entire claim the system makes, and it is why
a blown lineage settles at $0 instead of at −$600:

| blown at | sunk | hedge returns | **lineage NET** |
|---|---|---|---|
| eval1 | 600.00 | 600.00 | **0.00** |
| eval2 | 1,266.67 | 1,266.67 | **0.00** |
| funded | 1,970.37 | 1,970.37 | **0.00** |

---

## 3a. What it actually cost — six settled stages, measured

The table above is true with zero friction, and friction is not zero. Every
hedge pays a spread to get in, **another to get out**, commission, swap, and
whatever the fill gives up to the quote it was sized against. Over the six
stages settled 12–16 Oct 2026:

| stage | acct | prop move | K | K × move | the hedge returned | ratio |
|---:|---:|---:|---:|---:|---:|---:|
| 2 | 13 | −9.83% | 66.67 | 655.27 | 627.89 | 0.965 |
| 3 | 14 | −9.16% | 68.79 | 630.23 | 573.98 | 0.926 |
| 4 | 15 | −8.90% | 68.58 | 610.01 | 568.44 | 0.947 |
| 5 | 16 | +10.19% | 68.42 | −697.05 | −703.91 | 1.003 |
| 6 | 16 | −8.94% | 148.20 | 1325.22 | 1247.56 | 0.949 |
| 8 | 18 | −8.94% | 68.38 | 611.56 | 588.58 | 0.970 |
| | | | | **3,135.24** | **2,902.54** | **0.940** |

**94% of a promise of 100%.** Five fees of 600 went out and 3,121.12 came back:
**−478.88**, about **−20 an attempt** where the design says zero. It was on the
Economics tab the whole time as `mean blown hedged −19.49`; nothing connected
that number to K.

The cause: K's friction allowance priced the commission and the **entry**
spread, and nothing else. It allowed 0.23 points of the 9; the real cost was
0.53. Since 18 Oct the control host measures it from the **outcome** instead —
what a settled stage returned against what K promised — so it covers every cost
there is, including the ones no field records. Live today:

```
measured shortfall  5.21%   (5 clean stages)
allowance           0.1987 → 0.4685 points of the 9
K at eval1          68.03  → 70.33          lots per prop lot 0.0703
a full max-loss     returns 600.00 against 600.00 sunk
```

It is self-correcting from here: every settled stage without a refusal teaches
it, and the figure is on the Factory tab as **Measured shortfall**, next to the
two λs it supersedes.

> **A stage with a refusal teaches it nothing.** Stage 5 above is the reason —
> one prop trade went unhedged, so the prop balance moved with nothing opposite
> it, and the 1.003 is a measurement of the refusal rather than of friction.
> This is one more reason a red badge on the **Refusals** sub-tab matters.

And the winning path: payout gross $5,000 → net $4,000 after the 80% split,
minus the $600 fee and the premiums the hedge paid along the way.

> **Verified end to end:** lineage NET **+2,029.63** after eval1 and eval2
> premiums. The funded stage's own premium (up to 985.19) comes off that as the
> hedge pays it, so a realistic finish is **≈ +1,050 to +2,030** depending on
> how much the hedge actually spends while you clear the funded 5%.

### What the agent places

```
prop 0.50 lots  →  hedge 0.0333 lots      prop 3.00 lots  →  hedge 0.2000 lots
prop 1.00 lots  →  hedge 0.0667 lots      prop 5.00 lots  →  hedge 0.3333 lots
```

`hedge_lots = prop_lots × lots_per_prop_lot`. No stop distance is involved —
the price move cancels on both sides.

**Two ceilings, and they answer different questions.**

| | | |
|---|---|---|
| `max_hedge_lots` | **6.0**, typed into the policy form | What policy permits. Applies to the **whole book**, not per trade — it was per trade until 30 Oct 2026, so three concurrent positions made a 6.00 "safety limit" permit 18 lots. Refuses, never clamps. |
| `capacity_lots` | **derived** from the hedge float's equity | What the money can actually carry: the lots at which a $15 adverse move in gold consumes 80% of equity. `max_hedge_lots` bounds nothing about the account the hedges are *held on* — at $1,362 of equity a single lot of gold is liquidated by $13.62. Computed by the control host, shipped on the mandate, drawn on the gate. |

`capacity_action` is **`warn`** by default, not `refuse`: a refusal does not
remove the risk, it moves it — the prop trade happens either way, so refusing
converts "a hedge on a thin float" into *no hedge at all*. Which is worse
depends on your float, so it is one field on the policy form rather than a
decision the agent makes for you.

---

## 4. The buttons, and what each does to the money

All of them are on the Factory tab's header, above the sub-tabs.

### ＋ Buy a challenge
Creates the account, books the fee as `eval_fee` cash out, sets sunk = fee, and
freezes K for eval1. **This is the only place the fee is entered**; if you typed
it wrong, use ✎ rather than deleting.

### ▲ PASSED — press it when the prop account hits the target
1. Books what the hedge **actually** paid this stage into sunk (not the
   theoretical figure — the real one, so the next K is sized against what
   really happened).
2. Freezes a **new, larger K** for the next stage.
3. **Resets the account's books to the stage's starting balance** — balance,
   peak, trough and the daily-loss anchor all go back to 100,000.
4. Bumps the mandate version; the agents pick up the new K within 60 seconds.

### ▼ BLOWN — press it when the account breaches its max loss
Settles the lineage, closes the account, revokes the mandate so the agent stops
opening new pairs, and reports the net. **It should read about $0.** If it does
not, the Journey tab will show you which stage it drifted on.

### 💰 PAYOUT — only on a funded account
Asks for the **NET you actually received** after the split. Then it books that
cash in, credits it against the sunk cost, retires the lineage, and stops
hedging. The account "leaves the factory" — it is no longer the factory's
problem, and seating it in the ladder is a separate, manual decision.

### 🗑 DELETE — only for a lineage that should never have existed
Erases it. **This is not "blown".** A rehearsal recorded as a loss poisons the
pass rate, the friction estimate and the net the whole model is judged by.
Refuses outright if a payout was ever booked against it.

### ✎ EDIT — fix the fee, the label or the login
The fee re-derives K, so a wrong price is a wrong hedge size for the whole
lineage. Correcting it shifts sunk by the **difference**, so premiums a passed
stage already booked survive.

---

## 5. "It gave me $5k profit — do I withdraw?"

Yes, and the order matters:

1. **Withdraw at the prop firm first.** Request the payout, wait for it to
   actually land, and note the **net** figure — after the split, after any
   wire fee.
2. **Then press 💰 and type that net.** Not the gross, not the expected number:
   what hit your account. The dialog asks for the net on purpose.
3. The system books it, credits it against sunk, and retires the lineage.
4. **Press ＋ and buy the next challenge.** That is the loop — the factory's
   output is a stream of paid-out accounts, one at a time.

On a funded account the default lock is 5% of 100k = **$5,000 gross → $4,000
net**. If you leave profit running past 5% and withdraw more, type the larger
number; the model does not care, it just needs the truth.

**What the system does NOT do:** move your money. Every withdrawal, deposit and
transfer happens in your broker and prop-firm panels. The factory records what
you tell it, and reads the hedge account's balance from the agent.

---

## 6. Why only one lineage at a time

Three reasons, and the third is the binding one:

1. **The sequential rule is the design.** Concurrency belongs to the ladder,
   *after* graduation — the factory's job is to manufacture funded accounts one
   at a time, not to run a portfolio of challenges.
2. **K is per lineage.** The agent holds one mandate. Two live lineages would
   need two mandates, two sizings and a rule for which prop fill belongs to
   which — and getting that wrong is how the 2.9× over-hedge happened.
3. **Your hedge account could not fund two.** Here is the arithmetic that
   decides it:

```
   The premiums one WINNING journey asks of the personal account:
     eval1   666.67
     eval2   703.70
     funded  985.19
     ───────────────
     total 2,355.56   ← paid out of $3,000, BEFORE the $4,000 payout arrives
```

That is **79% of your hedge account**, at its deepest, on a journey that is
going *well*. The payout repays it afterwards, but the hedge account has to
survive the gap. Two concurrent lineages would ask for ~$4,700 of a $3,000
account, which is not a risk — it is an impossibility.

> **This is the number to watch**, and it is the one lever you have: `hedge_ratio`
> (⚙ Settings). At 1.0 you have full cover and pay the full premium stream. At
> 0.5 the premiums halve and so does the recovery — a blown lineage then settles
> at about −$300 instead of $0, and the account survives a far worse run. The
> policy default is 0.50; you are running 1.0.

---

## 7. Rehearsing it on your two Exness accounts

Your setup is exactly right for this, and it is how the whole thing should be
proven before a real $600 is spent:

| account | role | stands in for |
|---|---|---|
| Exness Standard, $100,000 | **prop** | the FundedNext/FTMO challenge account |
| Exness Raw Spread, $3,000 | **hedge** | your personal execution account |

The prop agent is logged into the first and **cannot trade it** — every write
path raises in-process. You trade it by hand. The hedge agent is logged into
the second and places the mirrors.

### The rehearsal loop

1. **＋ Buy a challenge.** Fee 600. The dashboard will show K 66.67 and
   `0.0667 lots per prop lot`.
2. **Check the Preflight sub-tab** — it must be green before you place
   anything. A red row there means the next trade will not be hedged.
3. **Trade the 100k account** toward +10%. Risk 3% a trade is what the plan
   assumes (3 losses = the 9% max loss).
   * After each fill, look at **Now → Live pairs**: the prop ticket, the hedge
     ticket, and the **basis** between the two fills. Basis is the one number
     that says the hedge is tracking. It is counted in the **hedge broker's
     points** — one point of `XAUUSDr` is $0.001 — so the measured median of
     160 pts is $0.16, about 5% of a median $3.15 stop. The Phase 0 gate wants
     the median under 300; the per-fill alarm sits at 500.
4. **At 110,000, press ▲ PASSED.** Then do at the broker what the system has
   just done to its own books: **reset the Exness balance to 100,000.** That is
   exactly the step you are already doing, and it is correct — a real firm
   issues a fresh account at the stage's starting balance.
5. **Trade eval2 to +5%** (105,000). Press ▲ again. K is now 197.04 and the
   hedge is 0.1970 lots per prop lot — nearly 3× the eval1 size, because the
   sunk cost it has to recover is nearly 3× larger.
6. **Trade funded to +5%.** Press 💰 and enter 4000 as the net.
7. **Read the Journey tab.** Three stage rows with their own K, pairs, and what
   the hedge paid; one attempt row with the net. That is the whole experiment,
   recorded.

### Also rehearse failing — it is the half that matters

Buy a challenge, then deliberately take the 100k account down to −9%
(91,000) and press ▼ **BLOWN**. The lineage net should read **≈ $0**. If it
reads −600 the hedge was not working; if it reads +600 you were over-hedged and
failing would be profitable, which breaks the model in the dangerous direction.

**Do this one at least twice before trading real money.** It is the only test
that proves the thing the system exists to do.

Expect it to read a few dollars either side of zero rather than exactly zero —
friction is measured, not predicted, and the estimate moves as stages settle.
A consistent drift in one direction across several attempts is the signal: look
at **Economics → Measured shortfall**, which is what K's denominator is built
from.

### When you are done rehearsing

Delete the rehearsal lineages with 🗑, not ▼. They were never real losses, and
the pass rate is measured off these rows.

---

## 8. Where to look while it runs

| Sub-tab | Answers |
|---|---|
| **Now** | is the rig ready, what is on the line, what is open right now |
| **Preflight** | *will the next prop trade be hedged?* — the only pre-trade question. A red badge means no |
| **Refusals** | a prop trade that got **no** hedge. A red badge means a position is unhedged **right now** |
| **Journey** | every attempt, stage by stage, and the hedge account's equity |
| **Economics** | K, friction, latency, and whether the insurance is paying for itself. **`mean blown hedged` is the number this whole system is judged by — it should read ≈ 0** |
| **Agents** | both agents' process health, terminal health, login, balance and equity |

The one habit worth forming: **look at Preflight before you place a prop
trade.** Everything else can be read afterwards.

---

## 9. What is NOT automatic

The system reads everything it can from the agents — balances, equity, logins,
fills, closes, latency. Four things it cannot know, and will never guess:

1. **That a stage passed or blew.** The firm decides that, in its own dashboard,
   on its own rules. You press ▲ or ▼.
2. **What a payout actually paid.** You type the net.
3. **What you paid for the challenge.** You type the fee (it defaults to the
   firm's list price, which is often not what you paid).
4. **Resetting the broker account** between stages, in your rehearsal. The
   system resets its own books; the broker is yours.

Everything else — account balances, trade mirroring, sizing, pair state, the
journey, the equity curve — happens without anyone typing anything.

---

## 10. When something is wrong

| What you see | What it means | What to do |
|---|---|---|
| one amber **WAITING** line, repeating every 5 min | the broker will not close a hedge — a shut market, a session break. The pair is still `closing` and will settle itself when the venue reopens | nothing. It is not a fault |
| a red badge on **Refusals** | a prop trade has **no** hedge right now | close the prop position by hand. The factory may not touch it |
| **Preflight** red before you trade | the next prop trade will not be hedged | fix the named row first. Do not place the trade |
| `mandate lineage` ≠ the live one | the hedge is the wrong size. **Over-hedging is the dangerous direction** — a full max-loss would then pay out more than was sunk, which makes failing profitable | set the lineage to `auto` on the Control host page |
| the daily card shows ⏳ and a figure | the terminal is still on the previous account; that reading is being ignored on purpose | switch the terminal over. It takes over by itself |
| `/health` degraded | an open critical alert. The Safety tab names it | — |

The deeper reference, including every invariant and the full audit:
[`wwa_simulator/docs/funding_factory_reference.md`](../../wwa_simulator/docs/funding_factory_reference.md).
