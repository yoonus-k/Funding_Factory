# Rewriting the money record, so the hedge system can be read on its own

> **STATUS 2026-10-18: applied.** The ledger of §3 is what the live box holds —
> the August deposit rewritten to 2,836.24 ("the five August fees exactly") and
> a separate 3,600.00 tagged to the hedging system. Verified by walking every
> `cash_flow` row by hand against `fleet.bankroll`; they agree to the cent. The
> sentence below is kept as it was written, and is no longer true.

Migration plan for review. Nothing in this document has been applied.

Live state read 2026-10-14. Attempts 13 and 14 both settled blown; hedge
accounts `…214` (retired) and `…154` (active).

---

## 0. First: how to withdraw, today

**Hedge tab → click the account → 💵 → Cancel.**

The prompt asks *in or out*: **OK** is funding it, **Cancel** is taking money
out. The amount is prefilled with the profit, because "take it back to what I
put in" is what you almost always mean. It refuses to take out more than the
broker is holding.

That writes a `hedge_withdrawal` row: the float drops, the bankroll rises, and
the reconciliation stops calling it drift — which is the whole reason it has to
be recorded even though withdrawing is optional.

---

## 1. What the ledger says now, and what is wrong with it

```
flow  account  hedge  firm             kind            amount    when
   1                                   deposit        3500.00    14 Aug
   2  3               fundednext-100k  eval_fee       -609.99    16 Aug
   4  4               ftmo-100k        eval_fee       -554.99    16 Aug
   5  5               ftmo-100k        eval_fee       -527.49    16 Aug
   6  1               ftmo-100k        eval_fee       -512.89    16 Aug
   7  2               ftmo-100k        eval_fee       -630.88    16 Aug
  14  13              FTMO-100k-Hedge  eval_fee       -600.00    12 Oct
  15  14              FTMO-100k-Hedge  eval_fee       -600.00    14 Oct
  16          1                        hedge_funding -3000.00    14 Oct 18:39
  17          2                        hedge_funding -3000.00    14 Oct 18:39
  18                                   adjustment     6000.00    14 Oct 18:41
```

Four problems:

1. **The August deposit is $663.76 more than the ladder ever spent.** 3,500.00
   against 2,836.24 of fees, so the ladder leaves a residue in every figure the
   factory is read through.
2. **The hedging system has no capital of its own.** Both `hedge_funding` rows
   came out of a bankroll that was never given the money to fund them with,
   which is why `available` went negative and needed…
3. **…the +6,000 `adjustment`**, which is a plug. It makes the arithmetic
   balance by asserting money that did not arrive.
4. **Both fundings are stamped 14 Oct 18:39** — when they were typed, not when
   the money moved. `…214` was funded on 12 Oct and emptied on 14 Oct; a ledger
   that puts both fundings after the account that was first was already closed
   cannot be read as a sequence.

And one thing that is **not** recorded at all: the 627.89 that came off `…214`
when you closed it.

---

## 2. What actually happened

From the equity series, which is independent of any of the above:

| | `…214` | `…154` |
|---|---|---|
| first seen | 12 Oct 19:06 at **3,000.00** | 14 Oct 13:23 at **3,000.00** |
| last seen | 14 Oct 07:17 at **3,627.89** | now, at **3,573.98** |
| carried | attempt 13 — 2 pairs, **+627.89** net | attempt 14 — 4 pairs, **+573.98** net |

Which matches your account of it exactly: 3,000 in, attempt 13 earns 627.89,
you take the profit out, attempt 14's fee comes from the bankroll, a new
account starts at 3,000 again.

---

## 3. The proposed ledger

Your numbers: **3,600.00** into the hedging system — 600 for the first fee,
3,000 for the float — and the August deposit cut to exactly what the five
challenges cost.

| when | kind | amount | attempt | hedge acct | available after |
|---|---|---|---|---|---|
| 14 Aug 16:46 | deposit | **+2,836.24** | | | 2,836.24 |
| 16 Aug ×5 | eval_fee | −2,836.24 | 1–5 | | **0.00** |
| 12 Oct 18:30 | deposit | **+3,600.00** | | | 3,600.00 |
| 12 Oct 18:31 | eval_fee | −600.00 | 13 | | 3,000.00 |
| 12 Oct 19:06 | hedge_funding | −3,000.00 | | …214 | **0.00** |
| 14 Oct 07:17 | hedge_withdrawal | **+3,627.89** | | …214 | 3,627.89 |
| 14 Oct 12:59 | eval_fee | −600.00 | 14 | | 3,027.89 |
| 14 Oct 13:23 | hedge_funding | −3,000.00 | | …154 | **27.89** |

The ladder reaches **exactly zero** on 16 August and never moves again, which
is what "track the hedge system purely" means: from that line down, every
figure is the factory's.

### Where it lands

| | |
|---|---|
| Available | **27.89** |
| In hedge accounts | **3,573.98** |
| Total | **3,601.87** |
| Put in | 3,600.00 |
| **Net** | **+1.87** |

And +1.87 is attempt 13's **+27.89** plus attempt 14's **−26.02**. The two
ledgers agree, which is the invariant the checks assert.

The 27.89 sitting in `available` is attempt 13's profit, already withdrawn —
the money that paid for attempt 14 and is still there after it.

---

## 4. The merge: I recommend against it, and here is why

You asked to merge `…214` and `…154` into one record. I would not, and the
reason is the week we have just had.

They are **two different Exness accounts**. Merging them writes a record saying
one account ran from 12 Oct to now, which is not what happened — and the moment
it stopped being true, on 14 Oct at 13:20, is the moment that produced:

* eleven real orders placed on the new account for prop trades that had closed
  two days earlier;
* a +244.20 booked to attempt 14 that belonged to an account it never traded;
* a reconciliation drift of −627.89 that was the previous account's profit.

Every one of those was the system failing to notice an account had changed. A
record that says it never changed removes the only evidence.

**What you actually want — one continuous view of the hedging float — you
already have**, and it does not need the records merged:

* `In hedge accounts` on the Hedge tab is the float as one number, across every
  account.
* The Journey is attempts, not accounts, and never splits at a broker change.
* `Net +1.87` spans both.

So: keep two rows, record the transfer between them, and make each one's story
complete. `…214` becomes *funded 3,000 → earned 627.89 → emptied 3,627.89 →
closed at 0.00*, with a note naming `…154` as its successor. Nothing is hidden
and nothing is invented.

**If you still want them merged**, say so and I will do it — but it needs the
equity curve to span two broker logins, it makes each account's book-vs-broker
check impossible (there is only one broker balance to compare against), and the
merged chart shows a 3,627.89 → 3,000.00 cliff on 14 Oct that reads as a loss
and is actually your withdrawal.

---

## 5. Two code changes this needs

### 5.1 A retired account is checked against its closing balance

`_hedge_account_row` compares the book to `balance` — the last thing the
heartbeat said. For `…214` that is **3,627.89, read before the withdrawal**,
because the agent was gone by the time you emptied it. After the migration its
book is 0.00, so it would report a permanent phantom drift of 3,627.89.

A retired account's broker figure is `closing_balance`, which is what the
operator states when retiring it. Book 0.00 against closing 0.00 agrees.

### 5.2 The factory scope needs the hedge rows

`bankroll(firm_ids=…)` currently keeps capital rows that carry no firm, which
would pull the ladder's August deposit into the factory's view. The rule
becomes: **a row is the factory's if its firm is a factory firm, or it names a
hedge account** — hedge accounts exist only here. The 3,600 deposit is tagged
`FTMO-100k-Hedge` so it is inside the scope; the August deposit carries no firm
and stays outside it.

After the migration the scoped and unscoped figures agree anyway, because the
ladder nets to zero — which is the point of §3.

---

## 6. The migration, step by step

All of it in one transaction, against a `.dump` backup taken first.

| # | what |
|---|---|
| 1 | `deposit` flow 1: **3,500.00 → 2,836.24**, note recording the old figure |
| 2 | delete the **+6,000 `adjustment`** (flow 18) — it was a plug for the capital that step 3 now supplies |
| 3 | insert `deposit` **+3,600.00** at 12 Oct 18:30, firm `FTMO-100k-Hedge` |
| 4 | re-time `hedge_funding` flow 17 (`…214`) to **12 Oct 19:06**, when it was first seen holding 3,000 |
| 5 | re-time `hedge_funding` flow 16 (`…154`) to **14 Oct 13:23**, likewise |
| 6 | insert `hedge_withdrawal` **+3,627.89** on `…214` at 14 Oct 07:17 |
| 7 | `…214`: `closing_balance` **3,627.89 → 0.00**, note naming `…154` as its successor |
| 8 | refresh both accounts' cached `funded` |
| 9 | audit row recording the whole rewrite, with the before state |

Then verify, and refuse to commit unless all of it holds:

* available **27.89**, in hedge **3,573.98**, total **3,601.87**, net **+1.87**
* `…214`: book **0.00** vs closing **0.00** — agrees
* `…154`: book **3,573.98** vs broker **3,573.98** — agrees
* the running balance never goes negative
* scoped and unscoped bankroll give the same `available`
* attempt 13 net **+27.89**, attempt 14 net **−26.02**

---

## 7. What this does not touch

* **`hedge_position`, `hedge_stage`, `prop_account`** — the trading record is
  right and is what the money is being made to agree with.
* **The five August fees** — real amounts actually paid.
* **Attempt 13 and 14's fees** — right amount, right date, right attempt.
* **The equity series** — the broker's own readings; the migration is written
  to agree with them, not the other way round.

---

## 8. One thing I need you to confirm

**Did the 3,000 that started `…154` come out of the 3,627.89 you took off
`…214`, or was it separate money?**

§3 assumes the first: you emptied `…214` into the bankroll and funded `…154`
from it, which is why `available` passes through 3,627.89 and lands at 27.89.

If instead you left 3,000 in `…214` and only withdrew the 627.89 profit, then
moved the account some other way, the withdrawal is **+627.89** rather than
+3,627.89 and `…214` retires at 3,000.00 holding money that went somewhere this
plan has not accounted for. Say which and I will adjust step 6.
