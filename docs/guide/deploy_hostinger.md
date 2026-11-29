# Deploying to a Hostinger KVM VPS

The runbook for putting `tradesync.live.api:app` on a Hostinger KVM box. It is the
Hostinger-specific wrapper around [`tradesync/live/deploy.sh`](../../src/tradesync/live/deploy.sh);
the API's own reference is [`tradesync/live/README.md`](../../src/tradesync/live/README.md) and the
staging plan is [`docs/plans/copier/production_plan.md`](../plans/production_plan.md).

Target: **Ubuntu 24.04, SSH already working, root access.**

---

## 1. The topology, which is not the obvious one

**This box already runs the MT5 terminals.** It is a Hostinger desktop template
with Wine, five terminals at `/root/.wine/drive_c/MT5-1` … `MT5-5`, and XRDP for
the GUI. So the API and its clients end up on the *same machine*, and that is
the single most important fact about this deployment:

```
                         31.97.125.105
  ┌──────────────────────────────────────────────────────────┐
  │  SLAVES MT5-1…5 (Wine) ──http://127.0.0.1:8080──▶ uvicorn │
  │        ▲                                            │     │
  │        │ XRDP :3389                                 │     │
  │        │                              Caddy :443 ───┘     │
  └────────┼─────────────────────────────────┼───────────────┘
           │                                 │
      your RDP client        your browser (TLS)   MASTER MT5 (TLS)
                                                  on the trader's own
                                                  machine, off this box
```

**The SLAVES must use `http://127.0.0.1:8080`, not the public name.** Wine shares
the host network stack, so loopback inside the terminal is loopback on the box.
The request never touches a network, and that is why **the slave endpoints carry
no credential at all** — a key there would have authenticated a call from this
box to itself. Caddy answers 403 on those paths from the outside, so the
loopback assumption is enforced rather than assumed: point a slave at
`https://sync…` and it fails loudly instead of trading over the internet.
Going out and back in would also be slower and would depend on DNS and the
certificate, for no gain.

**The MASTER is the exception, and it is a different machine.** It is where the
trader places trades — most likely a demo, in their own terminal, wherever they
are — so it posts to `https://sync…` and carries `TRADESYNC_MASTER_KEY`. Its paths
(`/trades/open`, `/trades/modify`, `/trades/close`, `/orders/*`, `/master/sync`)
are therefore *not* refused at Caddy; they are published and guarded, because an
unauthenticated `/trades/open` on the internet is a signal-injection endpoint for
the whole fleet.

**The master is not part of the fleet.** No seat, no ladder rung, no phase, no
drawdown limit, and its balance is not in the bankroll. `fleetctl node bind`
refuses it. **Its lot size is not copied either** — each slave sizes from its own
account's `risk_pct` applied to the master's stop distance.

**TLS is therefore for the browser only.** Caddy on 443 serves the control
centre to you; uvicorn binds `127.0.0.1` and is not reachable from outside at
all. That is what `DOMAIN=` already does — no special mode.

**What stays off the box: the Streamlit research dashboard.** `dashboard.py` is
the simulator — it runs a model, not the fleet, and has no authentication of its
own. The live fleet is drawn by the control centre, which serves the *same*
Vega-Lite calendar spec through `tradesync/store/live.py`, so nothing is lost.

### Sizing is a real constraint here, unlike on a bare API box

Two vCPU against a SQLite file and a poll every few seconds is nothing. Two
vCPU against **five MT5 terminals, a desktop session and Wine** is not: measured
on this box with only **two** terminals up, load average sat at ~1.0 — half the
machine, for 40% of the fleet. The API will not be what tips it over, but five
terminals might. Watch `uptime` as you bring MT5-3…5 up; if load rides above
~2.0 the terminals start missing polls, and that looks like a copier fault
rather than a full CPU. The fix is a bigger plan or fewer terminals per box.

### The firewall will cut your desktop off unless you tell it not to

`deploy.sh` enables ufw and allows SSH plus the API's ports. On this box XRDP
(3389) and VNC (5900) are also in use, so they have to be named explicitly or
the deploy takes your GUI down with it:

```powershell
.\tradesync\live\push.ps1 -VpsHost 31.97.125.105 -Domain sync.yourdomain.com `
                    -AllowPorts "3389/tcp,5900/tcp"
```

> Leaving 3389 and 5900 open to the whole internet is a deliberate choice made
> here, not an oversight. Both accept the root password, RDP is scanned
> continuously, and this box holds live trading credentials. The safer shape is
> an SSH tunnel — `ssh -L 3389:127.0.0.1:3389 root@31.97.125.105`, point the RDP
> client at `localhost:3389`, and drop both ports from ufw.

---

## 2. Before the first deploy

### 2.1 SSH keys, and turn passwords off

A box with password SSH on a published IP is enumerated within hours. Never put
a server password in a repo file — a credential in a document is a credential in
every clone and backup of that document.

```powershell
# from Windows, if you have not already
ssh-copy-id root@<vps-ip>          # or: type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh root@<vps-ip> "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
ssh root@<vps-ip>
```

Then on the box, in `/etc/ssh/sshd_config`, set `PasswordAuthentication no` and
`systemctl restart ssh`. **Confirm a new session works before closing the one
you have open.**

### 2.2 There may be THREE firewalls, and the script only knows about one

`deploy.sh` configures **ufw**. Two other layers can silently override it:

1. **An `nftables` ruleset on the box** (`/etc/nftables.conf`), which on this
   VPS was a hand-written hardening config with `policy drop` allowing only 22,
   3389 and 5900. **This is what actually blocked 80/443 on the first deploy.**
   ufw said the ports were open, Caddy was listening on both, and Let's Encrypt
   still timed out — because ufw and this table are independent hooks and
   whichever drops first wins. Check it before blaming the provider:

   ```bash
   nft list ruleset | sed -n '/chain input/,/}/p'
   ```

   The fix is a rule placed **before** the blocklist drops, so an address banned
   for hammering RDP does not also lose the dashboard:

   ```bash
   nft -a list chain inet firewall input | grep 'dport 22'   # get the handle
   nft add rule inet firewall input position <handle> tcp dport { 80, 443 } accept
   ```

   Then persist it in `/etc/nftables.conf`. Do **not** re-apply that file with
   `nft -f` to pick the change up: it starts with `flush ruleset`, and on Ubuntu
   24.04 iptables is nft-backed, so that would drop ufw's tables too.

2. **Hostinger's panel firewall** (hPanel → VPS → your server → *Firewall*). A
   default VPS has none assigned, meaning everything is open and the on-box
   layers decide. If you attach one, it is ANDed with them.

**Diagnosing which layer:** a *timeout* means a DROP somewhere (ufw, nftables or
the panel); *connection refused* means the packet arrived and nothing was
listening. `deploy.sh` reporting the service healthy on `127.0.0.1` while
`push.ps1` cannot reach it from outside is always a firewall, never the service.

Whichever layers exist must allow:

| Port | Why |
|---|---|
| 22/tcp | SSH. **Add this first, or you lock yourself out.** |
| 80/tcp | Let's Encrypt's HTTP-01 challenge, and Caddy's redirect to HTTPS |
| 443/tcp | The control centre in your browser |
| 3389/tcp, 5900/tcp | XRDP and VNC, if you keep reaching the MT5 desktop directly |

**8080 is never opened on this box.** uvicorn binds `127.0.0.1`; the terminals
are local and Caddy is the only thing in front of it.

> **Watch the RDP/VNC rate-limiter.** The nftables config bans a source address
> for an hour after 6 new connections a minute to 3389/5900 — and a plain port
> scan trips it. Doing that from your own workstation locks *you* out of the
> desktop. Clear it with:
> `nft delete element inet firewall blocklist4 { <your-ip> }`

### 2.3 A name — for the dashboard, not for the terminals

Because the terminals are on this box and use loopback, TLS is **not** what
stands between the trading path and the internet; the loopback interface is —
and there is no credential on that path to protect. What the certificate
protects is the *browser* path: the **dashboard key**, the one credential in the
system, which can seat accounts, set risk and stand a node down, and which you
would otherwise be typing into a page served over plain HTTP.

That is still worth a domain, and it is the reason this deployment waits for
one rather than opening 8080 in the meantime.

Any registrar works, and a subdomain of something you already own is fine.
Create a single **A record**:

| Type | Name | Value | TTL |
|---|---|---|---|
| A | `sync` (→ `sync.yourdomain.com`) | `31.97.125.105` | 300 |

Check it from here before deploying — `deploy.sh` will refuse anyway, but
knowing why costs one command:

```powershell
Resolve-DnsName sync.yourdomain.com -Type A
```

`deploy.sh` refuses to run with `DOMAIN=` set until that record resolves to the
box — because if it doesn't, Caddy fails to get a certificate *after* uvicorn
has already moved to localhost and 8080 has closed, and the API is then
unreachable from everywhere with no obvious cause.

---

## 3. Deploy

From the **repo root** on Windows:

**Wait for the A record**, then deploy once, with TLS from the start:

```powershell
.\tradesync\live\push.ps1 -VpsHost 31.97.125.105 -Domain sync.yourdomain.com `
                    -AllowPorts "3389/tcp,5900/tcp"
```

There is no interim HTTP step on this box and none is needed: the terminals are
*here*, so they reach the API on loopback whether or not a certificate exists.
Deploying on `:8080` first would open a port to the internet that nothing was
ever going to use.

**To start before the domain arrives**, deploy loopback-only — the terminals
work fully, nothing is exposed, and adding TLS later is one re-run that only
puts Caddy in front:

```bash
# on the box, from the unpacked package
LOCAL_ONLY=1 TRADESYNC_SKIP_FIREWALL=1 TRADESYNC_ALLOW_PORTS=3389/tcp,5900/tcp \
  bash tradesync/live/deploy.sh
```

`LOCAL_ONLY=1` binds `127.0.0.1` and opens no port. `TRADESYNC_SKIP_FIREWALL=1` leaves
ufw exactly as it is, so a first deploy cannot disturb a live RDP session; drop
it once you have confirmed the port list. Reach the dashboard meanwhile with:

```powershell
ssh -L 8080:127.0.0.1:8080 root@31.97.125.105    # then browse http://localhost:8080
```

`push.ps1` packs `tradesync/` into a tarball, **refuses to upload if the archive
contains `tradesync.db`, `bootstrap_admin_key.txt` or any `.env`**, ships it,
runs `deploy.sh`, and then checks the health endpoint from your machine as well
as from the box. Those are two different questions — a service that is up but
firewalled off passes one and fails the other.

On the server `deploy.sh` installs Python and sqlite3, builds a venv, writes
`/opt/tradesync/tradesync.env` (mode 600), installs the systemd unit, **stops
the service, swaps the code, restarts**, sets up Caddy and ufw, and installs a
15-minute backup timer. It prints a rollback line and exits non-zero if the
service does not answer afterwards.

### Pointing the terminals at it

**The five on this box are SLAVES.** In each of MT5-1 … MT5-5, on `Trade_S`'s
inputs tab:

| Input | Value |
|---|---|
| `API_URL` | `http://127.0.0.1:8080` — **not** the public name |
| `SLAVE_ID` | the node id you bound in §4. It rides out as `X-Node-Id` and is what `/trades/active` routes on — a wrong one is served nothing. |
| `NO_STOP_LOTS` | `0` — skip a master trade that has no stop loss. There is no distance to size from, and the master's own volume is not a substitute. |

No key input: these endpoints never leave the box.

**The MASTER runs on the trader's own machine**, on `Trade_M`:

| Input | Value |
|---|---|
| `API_URL` | `https://sync.yourdomain.com` — **the public name.** It is off this box. |
| `MASTER_ID` | any name, e.g. `Master_01`. Identity for the audit trail; do **not** bind it to an account — `node bind` refuses. |
| `MASTER_KEY` | `TRADESYNC_MASTER_KEY` from `tradesync.env`. Required, or every post 401s. |

Whatever lot size the master trades is irrelevant: each slave sizes from its own
account's `risk_pct` against the master's entry and stop.

Then **MT5's WebRequest allowlist**, per terminal: Tools → Options → Expert
Advisors → *Allow WebRequest for listed URL* → add `http://127.0.0.1:8080` on the
slaves and `https://sync.yourdomain.com` on the master. It is matched against the
URL string, so the entry has to match `API_URL` exactly — a mismatch fails every
request with error 4014 and no other symptom.

`Trade_M.mq5` goes on the master terminal, `Trade_S.mq5` on the slave. They
ship as source and are compiled ON THE BOX, never by copying a `.ex5` from
elsewhere -- and it does not need the GUI. MetaEditor compiles headlessly under
Wine, which is how the 20 Nov 2026 rebuild was done:

```bash
# from the repo, ship the current source
ssh root@HOST 'mkdir -p /root/.wine/drive_c/ff-build'
scp mql5/copier/Trade_M.mq5 mql5/copier/Trade_S.mq5 root@HOST:/root/.wine/drive_c/ff-build/

# compile with the box's own MetaEditor; neither EA has an #include, so they
# build standalone wherever they sit
ssh root@HOST 'export DISPLAY=:20 WINEDEBUG=-all
  ME=/root/.wine/drive_c/MT5-1/MetaEditor64.exe
  for n in M S; do
    wine "$ME" /compile:"C:\ff-build\Trade_$n.mq5" /log:"C:\ff-build\c_$n.log" >/dev/null 2>&1
    tr -d "\0" < /root/.wine/drive_c/ff-build/c_$n.log | grep -a Result | tail -1
  done'
```

**MetaEditor's exit code is the FILE COUNT, not an error count** -- the log's
`Result:` line is the only truth, and the log is UTF-16, hence the `tr -d`.
A missing source file produces no `Result:` line at all rather than an error.

Install into `MQL5/Experts/TradeSync/` on the terminal that needs it, and point
`startup.ini` at it: `Expert=TradeSync\Trade_S` with
`ExpertParameters=trade_slave.set`. **Both halves have to agree with the disk.**
On 20 Nov 2026 every terminal read `ExpertParameters=wwa_slave.set` while the
file was `trade_slave.set`: the rename moved the file and left the reference, so
the EA loaded with its COMPILED DEFAULTS -- no `SLAVE_ID`, therefore an unknown
node id, therefore routed nothing. It only worked at all because the EAs had
been re-attached by hand, which the next restart would have undone.

---

## 4. First-run setup, in order

Everything below is on the box: `ssh root@31.97.125.105`.

> **Always use the `tradesync` wrapper, never `./venv/bin/python -m tradesync.live.…`
> directly.** The raw command inherits no environment, so `db.py` falls back to
> `<package>/tradesync.db` and **silently creates a second database**. systemd
> gives the service `TRADESYNC_DB` out of `tradesync.env`, so it opens
> `/opt/tradesync/tradesync.db` — your commands would be writing somewhere else
> entirely. This happened on the first run of this very deployment: a fleet
> policy went into the fallback file while the running service
> reported "no policy" and refused every slave with a 503. The wrapper sources
> the same env file systemd does, so there is one database by construction.

```bash
# 1. A policy, FIRST. Routing is unconditional and there is no fallback:
#    until a policy exists every slave is refused with a 503. That is
#    deliberate -- serving everything instead would silently be copy-all,
#    which checks/doctrine.py measures as paying the bleeder $0 in 19 runs
#    out of 25.
tradesync fleetctl policy import --file ./tradesync/config/defaults.yaml

# 2. Register the accounts, then seat them.
tradesync fleetctl account add --firm 1 --login <login> --server <broker-server>
tradesync fleetctl seat --account 1 --phase eval1

# 3. Confirm the fleet is revolving rather than copying. ~10% is the target.
tradesync fleetctl overlap

# 4. Register each terminal and bind it to the account it trades. The node id
#    here is what the EA sends as X-Node-Id; they must match exactly.
tradesync fleetctl node bind --node Slv_1 --account 1

# 5. The two keys. deploy.sh minted both on the first install and never touches
#    them again.
grep -E 'TRADESYNC_(DASHBOARD|MASTER)_KEY' /opt/tradesync/tradesync.env
```

Paste the dashboard key into the control centre once; the browser remembers it in
localStorage. Paste the master key into the master EA. **The slaves need no key**
— see §1. There used to be six per-node keys here, minted with a `keys.py` CLI
and pasted into five terminals; they authenticated a loopback call to itself and
cost a re-issue on every rebuild. `tradesync/live/auth.py` records the reasoning, and
the master key is the exact condition it named for a key coming back: a terminal
that is no longer on this box.

---

## 5. Verify

```bash
curl https://sync.yourdomain.com/health          # public, thin, by design
journalctl -u tradesync -f                       # follow the service
tradesync fleetctl recon
tradesync fleetctl alerts -v
```

`/health` reports **degraded** when either key is unset (`dashboard_auth` /
`master_auth`: `"OPEN"`), when a critical alert is open, or when risk is halted.
Point an uptime monitor at it.

Check the boundary while you are here — it is what replaced the per-node keys, so
it is worth seeing it hold rather than assuming it. Three questions:

```bash
# 1. a SLAVE path through the domain -> 403, loopback only
curl -o /dev/null -w '%{http_code}
' https://sync.yourdomain.com/trades/active
# 2. the same path on the box -> 200
curl -o /dev/null -w '%{http_code}
' -H 'X-Node-Id: Slv_1'      http://127.0.0.1:8080/trades/active
# 3. a MASTER path through the domain -> 401 (published but guarded), NOT 403
curl -o /dev/null -w '%{http_code}
' -X POST -d '{}'      -H 'Content-Type: application/json' https://sync.yourdomain.com/master/sync
```

If #3 comes back 403 the master will never post a trade: the Caddy matcher has
the master's paths on the wrong side.

**Then rehearse.** `tradesync/live/rehearse.py` drives a synthetic fleet through the
real router and the real seating rules. Run it, reset it, and run it again — the
two bugs that only ever appeared in this area appeared on the *second* run.

**And rehearse a restore**, before real money is attached. An untested backup is
not a backup:

```bash
ls /var/backups/tradesync
sqlite3 /tmp/restore-test.db ".restore '/var/backups/tradesync/<file>.db'"
sqlite3 /tmp/restore-test.db "SELECT COUNT(*) FROM signal;"
```

---

## 5b. The five MT5 terminals, and why they go invisible

The terminals are not part of the systemd service — they are Wine processes
drawing into an X session — so they have their own two traps.

**A terminal belongs to the desktop session that started it, forever.** An X
client cannot be moved to another display, so a terminal launched inside one RDP
session is unreachable from the next one. It keeps running, keeps copying and
keeps reporting telemetry; it simply cannot be seen. That is not a crash and
looks nothing like one.

**xrdp shipped `Policy=UBDI`, which is one desktop per user *per IP address and
per window size*.** Reconnect from a different IP, or with the RDP window a
different shape, and you get a brand-new empty desktop while the terminals stay
behind in the old one. Three sessions accumulated that way on this box before
anyone noticed. It is now `Policy=Default` — one session per user — in
`/etc/xrdp/sesman.ini`, with the original kept beside it as `.bak.<date>`.
Changing it needs `systemctl restart xrdp-sesman`, which drops every existing
session, so do it before you have terminals you care about.

```bash
mt5 status          # who is running, on which display, and whether you can see it
mt5 start           # all five, in order, each waited for
mt5 start 3         # just terminal 3
mt5 stop 1
mt5 restart         # the way to fix a scrambled taskbar
mt5 label           # re-title the running ones MT5-N, without restarting
```

**The taskbar reads `5054313107 · 5054312140 · …` — five account numbers in no
order, none of which says which terminal it is.** Both halves of that are fixed
here, and they are separate problems:

- **Order is when the WINDOW APPEARED**, not when the process started, and Wine
  plus MT5's splash plus a broker login takes ten to twenty seconds and varies
  per terminal. A fixed `sleep 4` between launches did not order anything — the
  five raced. `mt5 start` now waits for each window to map before starting the
  next, so they come up left to right. Only a restart re-orders them; nothing
  can reorder a taskbar after the fact except dragging the buttons.
- **The title is the LOGIN**, which is the one thing that does not identify the
  terminal. `mt5 start` and `mt5 label` prefix it: `MT5-3 · 5054313063 —
  MetaQuotes`. Run `label` again if a terminal rewrites its own title.

Both need **`apt install -y wmctrl`** — without it the script says so, falls back
to a 20-second wait per terminal and skips the labelling. If your XFCE panel has
*Window Buttons → Sorting order* set to anything but **Timestamp**, set it back,
or it will re-sort them regardless of launch order.

`mt5 status` names the display each terminal is on and compares it to the one
you are sitting in, because "running" and "visible" are different questions and
only the second one is what you are actually asking.

Two things the script gets right that a hand-typed `wine terminal64.exe` does
not:

- **`/portable`.** Each terminal is a self-contained install at `C:\MT5-N` with
  its own `Config`, `Profiles`, `logs` and `MQL5\Experts\the reference architecture`. Without the flag
  MT5 keeps its data in an AppData folder instead — a *different* MQL5 tree,
  where the EA you distributed to `MT5-N` is not, and the terminal comes up with
  no Expert to attach.
- **It targets the session you are in**, taking `$DISPLAY` when there is one and
  otherwise the newest live X socket. Launched with no display at all a terminal
  dies silently.

- **`/config:C:\MT5-N\startup.ini`, which attaches the EA.** MT5 writes chart
  state only on a **clean exit**, so an Expert dragged onto a chart in the GUI
  is lost the moment the process is killed — and the terminal comes back
  logged in, trading enabled, pinging nothing, looking entirely healthy. The
  startup file names the Expert, the symbol and a per-terminal preset
  (`MQL5/Presets/trade_slave.set`, carrying `SLAVE_ID=Slave_0N` and the loopback
  `API_URL`), so the attachment is a file rather than a gesture. The terminals
  are `MT5-N ↔ Slave_0N`, which is also how their logins are arranged.

`~/.config/autostart/mt5-fleet.desktop` brings all five up when a desktop
session opens, and `~/Desktop/MT5-1..5.desktop` starts them one at a time. Note
what that means: **the terminals come up when you log in, not when the box
boots.** After a reboot, connect once. Making them survive with nobody logged in
means a dedicated X display per terminal under systemd, which is not what is
deployed here.

**The WebRequest allowlist is the one thing still done by hand**, in each
terminal's Tools → Options → Expert Advisors. It lives encrypted in
`Config/common.ini` and survives restarts, but there is no supported way to
write it from outside the GUI. A terminal missing it reports telemetry fine and
copies nothing.

---

## 6. Redeploying, and getting back

Re-run `push.ps1` with the same arguments. It is safe to repeat:

- The code is **staged and swapped**, so a file deleted from the repo is gone
  from the server rather than lingering as an importable stale module.
- The previous tree is kept at `/opt/tradesync/tradesync.old`.
- `tradesync.env` is **not** rewritten — it holds the Telegram credentials and
  the dashboard key. Regenerating it would turn alerting off while everything
  still looked fine, and would log you out of your own control centre with no
  warning. Edit it by hand and `systemctl restart tradesync`.
- `tradesync.db` is never touched by a deploy.

Rollback, printed by the script at the end of every run:

```bash
systemctl stop tradesync
rm -rf /opt/tradesync/tradesync && mv /opt/tradesync/tradesync.old /opt/tradesync/tradesync
systemctl start tradesync
```

---

## 7. What this deployment does not solve

Stated rather than hidden, because each is a real exposure and none is a bug:

- **The service runs as root.** Changing it to a dedicated system user is the
  right move and touches file ownership, the backup script and every documented
  `cd /opt/tradesync && ./venv/bin/python …` line. Worth doing before the fleet
  gets large; not done here.
- **RDP and VNC are open to the internet**, both accepting the root password.
  This is a deliberate choice, recorded here so it stays visible: it is the
  largest attack surface on a machine that holds live trading credentials, and
  it is larger than anything the API exposes. `ssh -L 3389:127.0.0.1:3389` and
  dropping the ports from ufw closes it whenever you want to.
- **The root password has been shared in plain text** and is unrotated.
  `passwd root` on the box, whenever you get to it.
- **One box is now a single point of failure for the whole system**, not just
  the API — the terminals, the router and the database all die together. That
  is the trade for loopback: no network between them, but no independence
  either. The EAs' behaviour when the API is unreachable is the thing to
  understand before you rely on this — see the EA sections of
  `tradesync/live/README.md`.
- **Two vCPU is shared with five MT5 terminals.** See §1: the API is not what
  will exhaust it, but something might, and a starved terminal looks like a
  copier bug rather than a full CPU.
- **SQLite is a single writer.** Correct at this fleet size and simple to back
  up, which is why it was chosen; it is not what to grow into.
- **Backups live on the same disk** (`/var/backups/tradesync`). That covers a
  bad write or a bad deploy, not the disk. Pull a copy off the box periodically:
  `scp root@<vps-ip>:/var/backups/tradesync/<file>.db .`
