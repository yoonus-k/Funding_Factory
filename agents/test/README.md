# Rehearsal agents — real MT5 terminals, demo accounts, a test database

These configs run the system **exactly as it runs live**: real terminals, real
MT5 connections, real orders on demo accounts. The only things isolated are
the database (`storage\test\tradesync.db`) and the port (8082), so nothing
here can touch the live record or the VPS.

---

## The one thing that will bite you: ONE TERMINAL PER ACCOUNT

`mt5.initialize(login=...)` does not merely authenticate the calling process —
**it switches the terminal's account.** Two agents pointed at the same
`terminal_path` will log each other out, repeatedly, and the symptom is two
agents that each work for a few seconds at a time.

So each agent needs its own MT5 **installation**, not just its own login:

```
C:\MT5-prop-1\terminal64.exe
C:\MT5-prop-2\terminal64.exe
C:\MT5-hedge\terminal64.exe
```

Two ways to get them:

- **Install MT5 three times**, choosing a different folder each time. Simplest,
  and what the paths above assume.
- **Copy an existing installation** and run it with `/portable`, which keeps
  its data folder inside its own directory instead of `%APPDATA%`. Add
  `/portable` to the shortcut, start it once by hand, log in, then point the
  config at that `terminal64.exe`.

Start each terminal by hand once and log into its demo account **before**
starting the agents. Then the agent attaches to a terminal that is already
where it should be.

---

## Fill these in

| field | where it comes from |
|---|---|
| `lineage_id` | the **account id** the test dashboard shows after you buy that challenge |
| `terminal_path` | that account's own MT5 installation |
| `login` / `server` | the demo account, exactly as MT5 shows them |
| `password_env` | the NAME of an env var — never the password itself |
| `watch_symbol` | gold as **that** broker spells it (`XAUUSDm`, `XAUUSDr`, `XAUUSD`…) |
| `symbol_map` | `prop-spelling:hedge-spelling`, on the hedge config only |

Set the passwords in the same window that launches the agents, or
permanently with `setx`:

```powershell
$env:PH_TEST_KEY               = "test-only-rehearsal-key"
$env:PH_TEST_PROP_1_PASSWORD   = "..."
$env:PH_TEST_PROP_2_PASSWORD   = "..."
$env:PH_TEST_HEDGE_PASSWORD    = "..."
```

---

## Two rules the agents now enforce, which look like faults and are not

**`lineage_id: auto` is refused once two lineages are open.** It means "follow
whatever is open", which is one answer for one challenge and a coin toss for
two. The agent stands down and says so. Pin each prop role to its own account
id.

**The hedge config has no `lineage_id` at all.** That is the design — it is the
fan-in, holds one mandate per lineage, and sizes each fill from the lineage
that fill is on. A fill it has no mandate for is not handled, rather than
sized from somebody else's K.

---

## Start with `execute: false`

The hedge config ships that way. The agent computes every hedge, reports it,
and sends nothing. Watch one full prop trade arrive on the page first — the
pair, its lineage, its `k_at_open` — and only then set `execute: true`.

On a demo account the cost of being wrong is nothing. The cost of learning the
wiring on a live one is the thing this whole rehearsal exists to avoid.
