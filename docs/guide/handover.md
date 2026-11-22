# Handover — giving this system to someone else

A step-by-step for the person doing the handing over. The person *receiving* it
reads [`install.md`](install.md) and nothing else.

---

## 1. What they get, and what they must bring

**They get:** a clone of this repository. That is the whole deliverable. There
is no image, no archive, no prebuilt box.

> **Do not ship a VPS snapshot**, however much faster it looks. An image
> carries your keys, your database and your broker credentials unless scrubbed
> — and "unless scrubbed" is exactly the kind of guarantee that fails
> silently. If you ever do build one, it needs the same leak-guard `push.ps1`
> already has, which refuses to upload an archive containing `tradesync.db`, a
> `.env` or `bootstrap_admin_key.txt`.

**They bring**, and you cannot do any of it for them:

| # | what | why it is theirs |
|---|---|---|
| 1 | a VPS (2 vCPU, 4GB, Ubuntu 24.04) and a domain with an A record on it | a purchase, and the box must be in their name on their IP |
| 2 | a prop firm challenge, with the **investor password** | a purchase; the credentials arrive by email |
| 3 | a **funded** hedge account at a retail broker | an unfunded one authorises and then reports `trade_allowed=False` with balance 0.00 |
| 4 | the firm's eight rule numbers, from the firm's own terms | they have no defaults, deliberately |
| 5 | a Telegram bot and a supergroup with Topics on | `@BotFather`, their account |
| 6 | their own capital figure | `fleetctl cash add --kind deposit` |

---

## 2. The steps

```
1.  Confirm §4 below -- the rules question -- BEFORE anything else.
2.  Give them the repository. A clone, a fork, or a zip of a clean checkout.
3.  Point them at docs/guide/install.md and nothing else.
4.  They run:  python onboard.py --dry-run,  then  python onboard.py
5.  They check:  bash deploy/provision_vps.sh --doctor   -> 0 findings
                 python onboard.py --doctor --stage 7    -> the matrix
6.  They sit in SHADOW for three to four weeks.
7.  They arm it themselves, having read their own numbers.
```

That is the whole flow. If they come back to you for anything in stages 4–5,
that is a gap in the installer and it should be fixed there rather than
answered by email.

---

## 3. What you must check before you hand anything over

**Run this against your own checkout.** It is the difference between handing
over a system and handing over your accounts:

```bash
python -m checks.operator
```

It asserts the three things that matter:

1. no operator literal survives in a file that *reads* one — no login, no IP,
   no control URL;
2. the four templates are tracked and the four real files are **not**;
3. `operator_id` is reported and never joined on.

**And know what it cannot fix: the git history.** `agents/prop.yaml` and
`agents/hedge.yaml` were tracked, with real broker logins in them, until
2026-11-22. Untracking a file does not remove it from history, and anyone you
give a clone to gets the history. Three options, and this is a decision rather
than a default:

- **leave it** — defensible if those accounts are closed or were trial accounts;
- **rotate** the accounts, which makes the history worthless;
- **rewrite** history, which breaks every existing clone.

Nothing here chooses for you.

---

## 4. The question to settle first, and it is not technical

**Is this person trading their own accounts, with their own capital, taking
their own payouts?**

If yes, hand it over; one deployment each satisfies the firms' device/IP rule
completely and nothing else arises.

If what is actually wanted is **their name on accounts you trade**, stop. That
misstates who the counterparty is on a contract the firm KYC'd them for, the
separate box exists to defeat the firm's own correlation checks, and the
liability and the payouts land on their name. The capital ceiling that usually
prompts it has a real answer — **a second firm, in your own name** — which is
[`profile_layer_plan.md` §2.2](../plans/profile_layer_plan.md) and is mostly
already built.

Two further rules are the *firm's*, not this system's, and separate boxes do
not settle them: the **copy-trading clause** (`firm.copy_trading_allowed`, and
it is unset — fill it in from their terms) and whatever the firm says about
account management. Settle those before, not after.

---

## 5. If you are selling it

Beyond §4, three things this repository does not currently have:

- **a LICENSE file.** There is none, which means default copyright: they have
  no granted rights at all. Decide what you are granting before money changes
  hands.
- **a support boundary.** "Without coming back to you" is the stated goal of
  the installer and §1 means it cannot be absolute. `factory doctor` produces
  a pasteable report, which is the cheap middle ground — agree what you will
  and will not answer.
- **a statement of what it does not promise.** This system mirrors trades and
  manages risk; it does not make a losing trader profitable, and the
  simulator's own measurements say so plainly — see the archetype table in
  [`CLAUDE.md`](../../CLAUDE.md), where three of the five shipped traders are
  genuinely negative-expectancy. Hand that over too.

Read [`production_readiness.md`](../reference/production_readiness.md) before
you promise anyone anything: it lists the open gaps, ranked, including two that
are live on the current box.
