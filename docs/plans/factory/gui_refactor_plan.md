# The setup window, rebuilt

> **STATUS: shipped.** The window is `prop_hedge/gui/`, and
> `tests/test_setup_gui.py` builds the real thing offscreen. Two later fixes
> are not in this document: the log view trimmed its 4,000-line buffer one
> line at a time, which cost a full redraw per line and is what froze the
> window on 18 Oct, and the drain had no per-pass cap.

*2026-10-09*

The window works. Every button does what it says and the hard parts — probing a
terminal without stealing the agent's connection, keeping passwords out of the
YAML, reading a secret Windows has already forgotten to hand out — are right.
What is wrong is everything around them, and the cost is not cosmetic: the two
most expensive incidents this project has had were both *the window telling the
truth quietly enough that nobody heard it*.

This is the analysis, then the thing that replaces it.

---

## 1. What is actually wrong

### 1.1 It never answers the only question

The question an operator has, every single time they open this window, is:

> **If I place a trade on the prop account right now, will it be hedged?**

The window cannot answer it. It can tell you a terminal connected (if you press
a button, and wait). It can tell you a mandate exists (different button, also
wait). Whether the result of those two things is a hedge is left as an exercise.

Meanwhile the server grew `/factory/preflight` precisely to answer it — nine
rows, each one a failure that has actually happened, each failing row carrying
the fix. The dashboard draws it. The window, which is what you are looking at
when you are *about* to start trading, does not.

**That is the central design failure.** Everything else below is ordinary UI
work; this one is the reason the UI work is worth doing.

### 1.2 The status bar is where important things go to die

The screenshot shows it exactly: a 490-pixel white panel holding three lines of
stale text from a button pressed minutes ago, and down in an 18-pixel sunken
strip at the very bottom, in grey, the words `hedge starting...`.

The large area holds the least important thing on screen. The sliver holds the
state of a process that is about to place real orders on a real account.

### 1.3 It freezes

```python
r = subprocess.run([...], timeout=60)      # _test_mt5, on the UI thread
with urllib.request.urlopen(req, timeout=20)   # api(), on the UI thread
```

Every probe and every HTTP call runs inline. Press **Test this account** against
a terminal that is not running and the window is a dead white rectangle for a
full minute — Windows paints "Not Responding" over the title bar about twenty
seconds in. A user who has seen that once does not trust the next button.

This is not a styling problem and no amount of palette fixes it. It is the
single biggest reason the thing *feels* bad.

### 1.4 Four numbered tabs are a wizard in denial

`1 · Control host`, `2 · Prop account`, `3 · Hedge account`, `4 · Run`. Numbered,
so it is a sequence. But:

- nothing tells you which steps are done,
- nothing stops you starting at 4,
- and **Save configuration** — which writes the data you typed on 1, 2 and 3 —
  lives on tab 4, nowhere near any of it.

So the save button is invisible from every screen that has unsaved data on it.
There is no dirty indicator, which means the genuinely dangerous sequence

> edit the hedge login → go to Run → press **Start**

runs the *old* YAML, silently, and looks like it worked.

### 1.5 The arming controls are two checkboxes for a three-state thing

```
[ ] Place real orders (execute)
[x] Hold each hedge for a click on the dashboard
```

Two booleans, four combinations, one of which (`execute=off`,
`confirm=off`) is meaningless. The three states that exist in reality —

| | |
|---|---|
| **Shadow** | nothing reaches a broker |
| **Confirm** | every hedge waits for a click |
| **Live** | hedges go out by themselves |

— are not what the control shows. This is the control the user asked about
directly (*"why i need to approve the trades on the dashabord ? the hedge should
open immedaltiy ?"*). The answer is "because of this checkbox, and also an
identical one on the server", and the window said neither half.

It also never shows the server's half, so the state "I ticked execute and
nothing happens" has no explanation on screen.

### 1.6 A real layout bug, from the last change

```python
).grid(row=2, column=0, sticky="w", pady=(6, 0))   # local-mode checkbox
...
.grid(row=2, column=0, columnspan=3, pady=(6, 0))  # the 'two switches' text
```

Two widgets, same cell. tkinter stacks them and the taller one wins, so the
local-mode explanation collides with the paragraph underneath it. Mine, from the
local-mode patch. It is the kind of thing hand-managed `grid(row=N)` produces
every time a row is inserted, which is an argument for the layout primitives in
§3 rather than for being more careful.

### 1.7 Smaller cuts

- **Output is a monospace dump into a `tk.Text`.** Nine facts in a paragraph,
  no hierarchy, warnings in the same grey as everything else.
- **Passwords have no reveal toggle**, and "blank means unchanged" — a genuinely
  good rule — is written down nowhere a user will see it.
- **Start and Stop are both always enabled**, whatever the agent is doing.
- **The log is a black box** with no filter, no level colours, no search, no
  copy, no save. When something goes wrong this is the only evidence, and it is
  the least usable surface in the window.
- **`Account id`** is what the Lineage field is called. It is a lineage id.
- **No window icon, no remembered geometry**, default `winnative` ttk — grey
  1998 chrome around a system that moves real money.

---

## 2. What replaces it

### 2.1 One home screen that answers the question

The window opens on **Cockpit**, not on a form. Top of it, full width, is a
verdict:

```
┌─ ● READY ────────────────────────────────────────────────┐
│  The next prop trade will be hedged.                     │
│  lineage 9 · eval2 · K 150.00 · 0.15 hedge lots per lot  │
└──────────────────────────────────────────────────────────┘
```

or, when it will not be:

```
┌─ ● NOT READY ────────────────────────────────────────────┐
│  2 things would stop the next prop trade being hedged.   │
└──────────────────────────────────────────────────────────┘
   ✗  symbol map     XAUUSDr does not resolve at the hedge broker
      → fix the name in Factory settings — symbol map
   ✗  hedge agent    last seen 94s ago
      → the agent is not running, or cannot reach this host
```

Those rows are `/factory/preflight`, the same nine the dashboard draws, polled
every few seconds. When the control host is unreachable the window falls back to
the checks it can make locally and says that is what it is doing — degrading
honestly rather than going blank.

Below the verdict: the two agents as cards (state, login, uptime), the arming
control, and the transport control.

### 2.2 Three states, named

```
   Arming      ┌─────────┬───────────┬────────┐
               │ Shadow  │  Confirm  │  Live  │
               └─────────┴───────────┴────────┘
               Live — a hedge goes out the moment a prop fill is seen.
               The dashboard also says live, so this is armed.
```

One segmented control over the three states that exist, and underneath it, in
words, **what the server says too** — because both have to agree and the
cautious one wins. The sentence changes to "…but the dashboard is holding
hedges for a click, so that is what happens" when they disagree. That is the
question the user asked, answered in the place where it comes up.

Transport is the same shape: `Online | Local`, with the measured numbers
(~700 ms vs ~80 ms) under it rather than a grey paragraph.

### 2.3 Save stops being a place you go

A persistent footer, visible from every page:

```
 ● 3 unsaved changes                        [ Discard ]  [ Save ]
```

`Save` is accented only when there is something to save. Starting an agent with
unsaved changes asks first, instead of quietly running the old file. Validation
marks the offending field in red and jumps to its page rather than popping a
modal that names it in prose.

### 2.4 Results become rows, not prose

Every probe renders into the same row shape as preflight — mark, label, detail,
and a fix line when it fails:

```
 ✓  connected        474724154 on Exness-MT5Real8
 ✓  balance          2,881.40 USD · equity 2,881.40
 !  leverage         1:2000
 ✓  algo trading     on
 ✗  symbol           XAUUSDm is not listed on this broker
    → check the exact name in Market Watch — Exness raw suffixes gold
```

One vocabulary for *every* status in the window: preflight, probe results,
agent state, nav dots. Learn it once.

### 2.5 The log becomes usable

Role filter, level colouring, search, pause-autoscroll, copy, save-to-file, and
a bounded buffer so a long session does not eat the heap.

---

## 3. How it is built

```
prop_hedge/gui/
    theme.py     palette, font ladder, ttk restyle      ~1 screen of tokens
    widgets.py   Card · Field · Segmented · ResultList · LogView · ScrollPage
    system.py    terminals · MT5 probe · api · secrets · Agent · config i/o
    app.py       the shell and the five pages
prop_hedge/setup_gui.py        a shim, so the .bat and the console script still work
```

**Design tokens** — a dark, flat, bordered surface language. No gradients, no
fake rounding (tkinter cannot round a corner without a canvas, and a bad
rounded corner looks worse than a clean square one):

| token | value | |
|---|---|---|
| `bg` | `#0E1116` | the window |
| `surface` | `#151A21` | cards |
| `raised` | `#1B222B` | inputs, hover |
| `line` | `#262E3A` | 1px borders |
| `text` | `#E6EAF0` | |
| `dim` | `#97A3B4` | labels, hints |
| `accent` | `#4C8DFF` | the one colour that means "do this" |
| `ok` `warn` `bad` | `#35C77D` `#F5B544` `#FF5F57` | the status vocabulary |

Type is Segoe UI at 9/10/11/14/20 with Cascadia Mono for logs and numbers.
Spacing is a 4px grid. Focus is a 1px accent ring, drawn as the border of the
frame the entry sits in — tkinter has no focus ring of its own and the default
dotted one is invisible on dark.

**Layout** is `pack` inside small composed widgets, not one big hand-numbered
`grid`. §1.6 is what hand-numbered grids cost.

**Threading.** One rule, no exceptions: nothing that can block touches the UI
thread. `App.work(fn, then=...)` runs `fn` on a worker and delivers the result
back through the same queue the agent logs already use. Every probe, every HTTP
call, the preflight poll.

### What does not change

The parts that were already right, kept verbatim:

- probes stay in short-lived subprocesses (`MetaTrader5.initialize()` binds a
  process to one terminal for its lifetime — this is also why the agents are two
  processes);
- passwords go to the user environment, never the YAML;
- secrets are read from `HKCU\Environment`, not `os.environ`, because `setx`
  does not reach a process that already exists;
- blank password box means *unchanged*, never *erase*;
- `terminate()`, never `kill()`, so the supervisor flushes its outbox and leaves
  the hedges on their mirrored brackets;
- the YAML the window writes is byte-for-byte what it wrote before.

### One server change (done, 2026-10-09)

`/factory/preflight` is guarded by `DASHBOARD`. The window holds the *master*
key and deliberately does not hold the dashboard key — that one can halt the
fleet and reset the database, and asking the operator to paste a second secret
to see a health panel is how secrets end up in more places than they should be.

`auth._master` already accepts either key, for exactly this reason:

> *"`checks/`, the rehearsal and `curl` from the operator's own machine all post
> trades, and making them carry a second secret to exercise the wire would mean
> the master key ends up pasted into more places than the terminal that needs
> it."*

So preflight moved to `MASTER`. It exposes strictly less than
`/factory/mandate` — which is already on the agent wire and names the account
size, the stage and K — so this widened nothing that was not already open.
Verified live after deploy: master key 200, dashboard key 200 (the browser is
unaffected, because `_master` accepts it), no key 401.
