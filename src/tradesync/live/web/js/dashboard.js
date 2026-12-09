/* The server moved to a newer build while this page was open, so the
   script running here may be the older one. The first build seen is the
   baseline: a stamp typed into this file could only go stale, and did. */
let firstBuild = null;

async function checkBuild() {
    try {
        const h = await fetch('/health').then(r => r.json());
        const box = document.getElementById('build-warning');
        if (!h || !h.build || !box) return;
        if (firstBuild === null) firstBuild = h.build;
        if (h.code_changed) {
            box.hidden = false;
            box.textContent = 'The server is running older code than the files '
                + 'on this PC. Close its window and start it again.';
            return;
        }
        box.hidden = h.build === firstBuild;
        if (!box.hidden) {
            box.textContent = `The server is now on build ${h.build}; this page `
                + `was loaded on ${firstBuild}. Reload it (Ctrl+Shift+R).`;
        }
    } catch (e) { /* never let a diagnostic break the page */ }
}
checkBuild();
setInterval(checkBuild, 60000);

        // Start Clock. In DISPLAY_TZ, not the browser's zone -- the header clock
        // is what every timestamp below it gets compared against, so the two
        // have to be the same clock or the comparison is nonsense.
        setInterval(() => {
            // The seconds and the zone are in their own spans so the phone
            // rules can drop them -- see `#clock .tz` in the stylesheet. They
            // are the widest and least-read part of the second header row,
            // and neither is information you go to the header for.
            const [hm, ss] = (fmtClock(new Date()) || '--:--:--').split(/:(?=\d\d$)/);
            document.getElementById('clock').innerHTML =
                `${hm}<span class="secs">:${ss}</span>`
                + `<span class="tz"> ${DISPLAY_TZ_LABEL}</span>`;
            // In the menu there is room for all of it, so the seconds and the
            // zone the bar drops on a phone are still one tap away.
            const full = document.getElementById('pm-clock');
            if (full) full.textContent = `${hm}:${ss} ${DISPLAY_TZ_LABEL}`;
        }, 1000);

        /* NUMBERS, FOR EVERY RENDERER ON THE PAGE.
           These were declared beside `renderFactory`, two thousand lines below
           the first renderer that now wants them -- and a `const` is in its
           temporal dead zone until its own line runs. `pollDashboard()` is
           called at the bottom of the terminals section, so `renderDashboard`
           reaching `fNum` worked only because the `await` in front of the
           fetch deferred the continuation past the declaration. That is not a
           thing anybody should have to reason about to add a column, so the
           shared formatters sit above everything that uses them. */
        /* **A RISK PERCENT IS NOT A TWO-DECIMAL NUMBER.** A day-count trade
           runs at 0.001%, which `toFixed(2)` renders as "0.00%" -- a column
           saying this account risks NOTHING, on an account that is about to
           trade. Two decimals for the ordinary case, and as many as it takes
           (up to five) for a figure that would otherwise round away to zero. */
        /* **AN R MULTIPLE IS NOT A CURRENCY.** `fNum(rr, 2)` rendered 2310 as
           "2,310.00" -- thousands separators and cents on a ratio. Two
           decimals where they carry information, whole numbers once the
           figure is large enough that they cannot. */
        const rrText = (v) => (v === null || v === undefined || !Number.isFinite(Number(v)))
            ? '—'
            : (Math.abs(Number(v)) >= 100 ? Math.round(Number(v)).toLocaleString()
                                          : Number(v).toFixed(2));

        const fRisk = (v) => {
            if (v === null || v === undefined || v === '') return 'not set';
            const n = Number(v);
            if (!Number.isFinite(n)) return 'not set';
            if (n !== 0 && Math.abs(n) < 0.005) {
                return n.toFixed(5).replace(/0+$/, '').replace(/\.$/, '') + '%';
            }
            return n.toFixed(2) + '%';
        };

        const fNum = (v, dp = 2) => (v === null || v === undefined)
            ? '—'
            : Number(v).toLocaleString(undefined,
                { minimumFractionDigits: dp, maximumFractionDigits: dp });
        const fSigned = (v, dp = 2) => (v === null || v === undefined) ? '—'
            : `<span class="${v > 0.005 ? 'good' : v < -0.005 ? 'bad' : ''}">${fNum(v, dp)}</span>`;

        function formatMoney(amount) {
            return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(amount);
        }

        function formatMoneyOrNA(amount) {
            return Number.isFinite(amount) && amount > 0 ? formatMoney(amount) : 'N/A';
        }

        function formatPercent(value) {
            if (!Number.isFinite(value)) return 'N/A';
            const sign = value >= 0 ? '+' : '';
            return `${sign}${value.toFixed(2)}%`;
        }

        /* THE SHARE BESIDE A DOLLAR FIGURE.

           A distance in dollars does not say how much room is left. $5,795 is a
           comfortable margin on a $250k account and nearly dead on a $25k one,
           and until now no column on this page could tell those two rows apart.
           Every rule these tables measure against -- the profit target, the fail
           line, the daily limit -- is published by the firm as a PERCENT, so the
           percent is the number that compares to the rule and the dollars are
           the number you feel.

           The dollars stay the value and the share stays the scale: dimmer,
           smaller, in parentheses. Two equally loud numbers in one cell read as
           two facts rather than as one fact and its context -- which is what the
           slave table's unbracketed trailing percent had already become.

           An absent share renders as NOTHING, not as "(NaN%)" and not as
           "(0%)". A firm that has not declared a daily limit has no share to
           show, and zero is a real reading that must stay distinguishable. */
        const share = (value, digits = 2, signed = false) => {
            const n = Number(value);
            if (value === null || value === undefined || !Number.isFinite(n)) return '';
            return `${signed && n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
        };
        const withShare = (rendered, value, digits = 2, signed = false) => {
            const s = share(value, digits, signed);
            return s ? `${rendered} <span class="pct-note">(${s})</span>` : rendered;
        };
        /* `money()` returns MARKUP -- an em-dash wrapped in a span for a null --
           and the double quotes in it close a title="" attribute, which silently
           truncates the tooltip and can spill an attribute into the row. Every
           tooltip that quotes a figure needs the plain text, so it gets its own
           name here rather than a .replace() repeated at six call sites. */
        const plainMoney = (v, digits = 0) =>
            v === null || v === undefined ? 'unknown'
                : String(money(v, digits)).replace(/<[^>]*>/g, '');

        function formatPips(price) {
            return price.toFixed(5).replace(/\.?0+$/, '');
        }

        // ============================ TIME =================================
        // EVERY TIMESTAMP THE SERVER STORES IS NAIVE UTC (`db.now`), and it was
        // being printed to the page as-is. The VPS runs UTC, the broker's
        // server runs its own zone, and the operator is in Riyadh — so a trade
        // placed at 22:34 read `19:34:40`, three hours in the past, on the one
        // screen used to decide whether something just happened or happened an
        // hour ago.
        //
        // STORAGE STAYS UTC. That is what makes the record comparable across a
        // broker, a VPS and a laptop, and what `ago()` below already depended
        // on. Only the rendering is local, and it goes through here so there is
        // one place that knows the zone — the previous two helpers each did
        // their own `String(ts).slice(...)`, which is how three more call sites
        // grew that did neither.
        //
        // Fixed to the OPERATOR's zone rather than the browser's, deliberately:
        // the same dashboard is opened over RDP on the VPS, where the browser
        // would report UTC and quietly disagree with the laptop beside it.
        // One line to change if the desk moves.
        const DISPLAY_TZ = 'Asia/Riyadh';
        const DISPLAY_TZ_LABEL = 'Riyadh';

        const _tzFmt = new Intl.DateTimeFormat('en-GB', {
            timeZone: DISPLAY_TZ, year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });

        // The server writes microseconds and the date grammar specifies three
        // fractional digits, so the parse that has been working was leniency
        // rather than agreement. Trimmed, and the zone stated outright.
        function utcDate(ts) {
            if (!ts) return null;
            if (ts instanceof Date) return isNaN(ts) ? null : ts;
            const s = String(ts).trim().replace(' ', 'T')
                                .replace(/\.\d+/, '').replace(/Z$/, '');
            const d = new Date(s + 'Z');
            return isNaN(d) ? null : d;
        }

        function _tzParts(ts) {
            const d = utcDate(ts);
            if (!d) return null;
            const p = {};
            for (const part of _tzFmt.formatToParts(d)) p[part.type] = part.value;
            return p;
        }

        // Full stamp, local. Returns null on anything unparseable so each caller
        // keeps its own em-dash rather than printing "Invalid Date".
        function fmtWhen(ts) {
            const p = _tzParts(ts);
            return p && `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
        }

        // Just the time, local. Inside one trade every timestamp is the same day.
        function fmtClock(ts) {
            const p = _tzParts(ts);
            return p && `${p.hour}:${p.minute}:${p.second}`;
        }

        // Date and time to the minute — for a ledger, where seconds are noise.
        function fmtMinute(ts) {
            const p = _tzParts(ts);
            return p && `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
        }

        // **THE WAY BACK.** One control on this page ASKS for a time -- the
        // manual blackout -- and it asked for it in UTC, on a page where every
        // time shown is Riyadh. Typing the window you can see on the calendar
        // put the blackout three hours off.
        //
        // The offset is measured rather than assumed. Riyadh is UTC+03:00 all
        // year and has no daylight saving, so a constant would be correct
        // today; measuring it keeps DISPLAY_TZ a one-line change for a zone
        // that does.
        function _tzOffsetMinutes(d) {
            const p = {};
            for (const part of _tzFmt.formatToParts(d)) p[part.type] = part.value;
            const asUtc = Date.UTC(+p.year, +p.month - 1, +p.day,
                                   +p.hour, +p.minute, +p.second);
            // Rounded: formatToParts has second resolution, so a Date
            // carrying milliseconds measures 179.99 rather than 180.
            return Math.round((asUtc - d.getTime()) / 60000);
        }

        // "YYYY-MM-DD HH:MM" as the operator reads it -> the same instant in
        // UTC, which is the only thing the server stores. Null on anything it
        // cannot parse, so the caller refuses rather than inventing a window.
        function localToUtc(text) {
            const m = String(text).trim().replace('T', ' ')
                .match(/^(\d{4})-(\d{2})-(\d{2}) (\d{1,2}):(\d{2})/);
            if (!m) return null;
            const guess = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
            const off = _tzOffsetMinutes(new Date(guess));
            return new Date(guess - off * 60000).toISOString().slice(0, 16);
        }

        // **HOW LONG IT WAS HELD.** The record carried an opening time and a
        // closing time and left the reader to subtract them -- across two
        // columns, in their head, on every row. Holding period is half of what
        // a trade result means: -$2.56 over four minutes and -$2.56 over four
        // days are different events, and the page could not tell them apart.
        //
        // Both ends are the naive-UTC strings the server writes, so the
        // subtraction is zone-free and `utcDate` is the one parser. Null when
        // either end is missing -- an open position has no duration yet, and
        // guessing one from `now` would make the number move on every poll.
        function held(from, to) {
            const a = utcDate(from), b = utcDate(to);
            if (!a || !b) return null;
            const secs = Math.round((b.getTime() - a.getTime()) / 1000);
            if (secs < 0) return null;
            if (secs < 60) return `${secs}s`;
            if (secs < 3600) {
                const s = secs % 60;
                return `${Math.floor(secs / 60)}m${s ? ' ' + s + 's' : ''}`;
            }
            if (secs < 86400) {
                const m = Math.round((secs % 3600) / 60);
                return `${Math.floor(secs / 3600)}h${m ? ' ' + m + 'm' : ''}`;
            }
            const h = Math.round((secs % 86400) / 3600);
            return `${Math.floor(secs / 86400)}d${h ? ' ' + h + 'h' : ''}`;
        }

        // `ago` is unaffected by the zone — an elapsed time is the same number
        // everywhere — but it parses the same naive-UTC string, so it uses the
        // same reader. Getting this wrong reported the master as "in 3h".
        function ago(stamp) {
            if (!stamp) return null;
            const then = utcDate(stamp);
            if (!then) return null;
            const seconds = Math.max(0, Math.round((Date.now() - then.getTime()) / 1000));
            if (seconds < 60) return `${seconds}s ago`;
            if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
            if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
            return `${Math.floor(seconds / 86400)}d ago`;
        }

        // Is the master there, and is anything coming from it?
        //
        // Two questions, and they fail separately. `status` comes from the
        // server's own `fleet.node_status`, so "online" here means exactly what
        // it means in the fleet table. The last signal is reported but never
        // drives the colour: a master can be perfectly connected and quiet for
        // a week, because that is a trader who has not traded.
        /* THE BANNER IS AN ALARM, so it is drawn only when it is ringing.
           Returns TRUE when it took the page -- `renderDashboard` then leaves
           the master out of the terminals table, because the same terminal
           described twice on one screen is how you stop reading either.

           A healthy master is a row in that table. This panel exists for the
           one failure nothing else on the page can show: every slave holding a
           balance, pinging green and copying nothing because there is no
           master. A permanent red-bordered panel above a working fleet is how
           that alarm stops being read. */
        function renderSignalSource(data) {
            const panel = document.getElementById('signal-source');
            const masters = data.master_accounts || [];
            const last = data.last_signal;
            const signalLine = last
                ? `#${last.seq} · ${last.symbol} · ${ago(last.received_at) || last.received_at}`
                : 'none yet';

            // ...and a master that is merely OFFLINE is still a failure: its
            // trades are not arriving. Only "every master online" is quiet.
            const loud = masters.length === 0
                      || masters.some(m => m.status !== 'online');
            panel.style.display = loud ? '' : 'none';
            if (!loud) { panel.innerHTML = ''; return false; }

            if (masters.length === 0) {
                panel.className = 'glass-panel signal-source absent';
                panel.innerHTML = `
                    <div class="ss-head">
                        <span class="ss-dot bad"></span>
                        <span class="ss-title">No master connected</span>
                        <span class="acc-role role-master">Signal source</span>
                    </div>
                    <p class="ss-msg">No terminal has ever reported in as the master, so
                       <strong>nothing is being copied</strong>. Every slave below can hold a
                       balance, ping green and trade nothing at all — this panel is the only
                       place that says so.</p>
                    <p class="ss-hint">Attach <code>Trade_M.mq5</code> to a chart on the
                       trader's own terminal with <code>API_URL = ${location.origin}</code> and
                       <code>MASTER_KEY</code> set to <code>TRADESYNC_MASTER_KEY</code> from the
                       server's <code>tradesync.env</code>, and add that URL to that terminal's
                       WebRequest allowlist.</p>`;
                return true;
            }

            const openByMaster = {};
            (data.master_live_trades || []).forEach(t => {
                openByMaster[t.master_id] = (openByMaster[t.master_id] || 0) + 1;
            });

            // Worst status wins the panel's border: with two masters registered,
            // one of them dark is the fact worth colouring for.
            const anyStale = masters.some(m => m.status !== 'online');
            panel.className = 'glass-panel signal-source' + (anyStale ? ' stale' : '');

            panel.innerHTML = masters.map(m => {
                const online = m.status === 'online';
                const seen = ago(m.last_ping);
                return `
                <div class="ss-master">
                    <div class="ss-head">
                        <span class="ss-dot ${online ? 'ok' : 'warn'}"></span>
                        <span class="ss-title">${m.master_id}</span>
                        <span class="acc-role role-master">Signal source</span>
                        <span class="ss-state">${online
                            ? `connected · last seen ${seen}`
                            : `<strong style="color:#FFAB00">${m.status}</strong> — last seen ${seen || 'never'}. Trades placed now may not reach the fleet.`}</span>
                        <span class="spacer"></span>
                        <!-- Every id an EA has ever sent in X-Node-Id leaves a row,
                             so a renamed terminal or a changed MASTER_ID shows up
                             here as a second master forever. Two masters on the page
                             is the alarming state this panel exists to raise, so the
                             one that is not a real terminal has to be removable or
                             the alarm becomes noise. Offered only on a node that is
                             NOT online: a live one re-registers on its next sync. -->
                        ${online ? '' : `<button class="icon-btn danger"
                                title="Forget this terminal — its trades and telemetry stay"
                                onclick="forgetNode('${m.master_id}')">✕</button>`}
                    </div>
                    <div class="ss-grid">
                        <div class="ss-field"><span class="k">Broker</span><span class="v">${m.broker}</span></div>
                        <div class="ss-field"><span class="k">Balance</span><span class="v">${formatMoney(m.balance)}</span></div>
                        <div class="ss-field"><span class="k">Equity</span><span class="v">${formatMoney(m.equity)}</span></div>
                        <div class="ss-field"><span class="k">Margin level</span><span class="v">${fNum(m.margin_level, 2)}%</span></div>
                        <div class="ss-field"><span class="k">Open positions</span><span class="v">${openByMaster[m.master_id] || 0}</span></div>
                        <div class="ss-field"><span class="k">Last signal</span><span class="v">${signalLine}</span></div>
                    </div>
                </div>`;
            }).join('') + `
                <p class="ss-note">Not part of the fleet: no seat, no ladder rung, no phase and no
                   drawdown limit. Its balance is not fleet money and its lot size is not copied —
                   each slave sizes from its own risk %, applied to the master's entry and stop.</p>`;
            return true;
        }

        // FORGETTING A TERMINAL IS NOT DELETING ITS HISTORY, and the dialog has
        // to say which it is. The node row and its live-state caches go; the
        // executions, the telemetry and the alerts stay, because they carry the
        // id as text and never as a foreign key -- a forgotten terminal's trades
        // keep naming it and no join breaks.
        async function forgetNode(nodeId) {
            const plan = await getJSON(`/control/nodes/${encodeURIComponent(nodeId)}/forget`);
            if (!plan || !plan.ok) { toast(plan && plan.error || 'cannot read that node', 'bad'); return; }
            const going = (plan.clears || []).filter(c => c.rows)
                .map(c => `${c.rows} × ${c.table}`).join(', ') || 'nothing but the terminal row';
            const kept = (plan.keeps || []).map(k => `${k.rows} × ${k.table}`).join(', ');
            const lines = [
                `Forget ${nodeId}?`,
                ``,
                `It last reported ${fmtWhen(plan.last_ping) || 'never'} `
                + `(${plan.status}).`,
                `Removed: ${going}.`,
                kept ? `KEPT: ${kept} — the record stays.` : `It has no trades or telemetry on file.`,
                ``,
                `If its EA is still running it will simply register again on its next sync.`,
            ];
            if (!await yes(lines.join('\n'))) return;
            const result = await post(`/control/nodes/${encodeURIComponent(nodeId)}/forget`, {});
            if (!result) return;            // the refusal is already on screen
            toast(`forgotten: ${nodeId}`, 'good');
            invalidate();
            refreshFleet(true);
        }

        function toggleRow(ticket) {
            const masterRow = document.getElementById(`master-${ticket}`);
            const slaveRow = document.getElementById(`slave-${ticket}`);
            
            masterRow.classList.toggle('expanded-master');
            slaveRow.classList.toggle('expanded');
        }

        // MQL5's order types. THE FOURTH COPY OF THIS VOCABULARY -- the others
        // are `control.ORDER_TYPES`, `Trade_M.mq5` and `Trade_S.mq5` -- and when
        // stop-limit support went in, three of the four were updated. A real
        // BUY STOP LIMIT then drew as "UNKNOWN" on this panel while the trade
        // history two tabs away, which reads the Python map, named it correctly.
        //
        // Kept as ONE function with the colour derived from the number rather
        // than written out per case: MQL5 numbers buys even and sells odd, so a
        // type added later cannot end up with the wrong colour even if nobody
        // adds its name here.
        const ORDER_TYPE_NAMES = {
            0: 'BUY',        1: 'SELL',
            2: 'BUY LIMIT',  3: 'SELL LIMIT',
            4: 'BUY STOP',   5: 'SELL STOP',
            6: 'BUY STOP LIMIT', 7: 'SELL STOP LIMIT',
        };
        function getOrderTypeStr(type) {
            const cls = (Number(type) % 2) ? 'type-sell' : 'type-buy';
            // A bare "UNKNOWN" hides WHICH type it was, so the next one costs a
            // database query to identify. The number is the whole diagnosis.
            const name = ORDER_TYPE_NAMES[type] ?? `TYPE ${type}`;
            return `<span class="${cls}">${name}</span>`;
        }

        // --- The dashboard key -------------------------------------------
        // The ONE credential in the system, and it is this browser's. The page
        // itself is public (an empty shell); /dashboard/data and every control
        // route are not. Asked for once, kept in localStorage so it survives a
        // refresh and a reboot, and sent as a header rather than a query string
        // so it stays out of the proxy's access log and the browser's history.
        //
        // The terminals carry no key at all -- they reach the API over
        // loopback. See tradesync/live/auth.py.
        /* **THE KEY CARRY-OVER IS GONE, AND LEAVING IT IN WAS THE BUG.**
           It copied nine remembered values from their pre-rename names to
           their current ones and then deleted the originals. The rename that
           created the new names rewrote BOTH SIDES of its map, so every pair
           became `x -> x` -- and the loop then read `x`, skipped the copy
           because `x` was already set, and removed `x` anyway.

           So the page wiped the dashboard key, the language, the active tab,
           both sub-tabs, the hedge pick, the journey state and the rail on
           EVERY LOAD: it prompted for the key every time and came back in
           English on tab one. Exactly what the old comment here said the
           function existed to prevent.

           It is deleted rather than repaired because repairing it means
           naming the old keys again, and that name is not coming back. The
           cost is one re-entry of the dashboard key per browser; everything
           after that sticks, which is more than the function was managing.
           Values stored under the old names are simply left where they are.
        */
        const KEY_STORE = 'tradesync_dashboard_key';

        function apiKey() {
            let key = localStorage.getItem(KEY_STORE);
            if (!key) askForKey();
            return key ? key.trim() : '';
        }

        /* A browser prompt blocked the whole page and could not show what it
           was for. One dialog, once, and the page loads again with the key. */
        let keyAsked = false;
        function askForKey() {
            if (keyAsked) return;
            keyAsked = true;
            setTimeout(async () => {
                const got = await ask('Sign in', [
                    { name: 'key', label: 'Dashboard key', type: 'password',
                      required: true,
                      hint: 'asked once, then remembered on this browser' },
                ], 'Sign in');
                if (got && got.key) {
                    localStorage.setItem(KEY_STORE, got.key);
                    location.reload();
                } else {
                    keyAsked = false;
                }
            }, 0);
        }

        function forgetKey() {
            localStorage.removeItem(KEY_STORE);
            location.reload();
        }

        /* ONE BADGE, TWO LOOPS, AND IT ONLY EVER LISTENED TO ONE.
           `setStatus` was called from `fetchDashboardData` alone.
           `pollControl` -- which fetches /factory/state, /control/accounts,
           /control/trades and the rest -- ended in
           `catch { console.error(...) }`, so if any of those started failing
           the panels kept showing their LAST GOOD snapshot, the equity figure
           stopped moving, the daily-loss card froze at whatever it last said,
           and the header went on reading a green "Live Sync".

           On a page whose entire job is to notice things, that is the failure
           the daily-loss guard was built for, one level up: nothing noticed.
           So the badge is the WORSE of the two loops, and it names which one
           broke -- "Control stale" is a different fix from "Offline". */
        const syncHealth = { data: true, control: true, why: '' };

        function setStatus(text, colorVar) {
            const statusEl = document.getElementById('sync-status');
            statusEl.innerHTML = '<div class="pulse-dot" style="background:var(' + colorVar +
                                 ');box-shadow:0 0 8px var(' + colorVar + ')"></div> ' + text;
            statusEl.style.color = 'var(' + colorVar + ')';
            /* **THE CONNECTION HAD A WIDGET AND NOW IT HAS A COLOUR.** The
               reading itself moved into the profile menu, which would have
               hidden it -- a page that has quietly stopped updating is the one
               thing on this bar you must not have to open something to learn.
               So the dot on the button carries it: green answering, amber one
               loop stale, red offline. Same source, same instant, no second
               definition of "live". */
            const dot = document.getElementById('profile-dot');
            if (dot) {
                dot.style.background = 'var(' + colorVar + ')';
                dot.style.boxShadow = '0 0 7px var(' + colorVar + ')';
            }
            const button = document.getElementById('profile-btn');
            if (button) button.dataset.sync = text;
        }

        function syncStatus(which, ok, why) {
            syncHealth[which] = ok;
            if (!ok) syncHealth.why = why || '';
            if (!syncHealth.data) {
                setStatus('Offline', '--accent-red');
            } else if (!syncHealth.control) {
                // The fast loop is answering, so the box is up and the terminals
                // panel is honest. Everything the slower loop draws is not.
                setStatus('Control stale', '--accent-amber');
            } else {
                setStatus('Live Sync', '--accent-green');
            }
            const el = document.getElementById('sync-status');
            if (el) el.title = (syncHealth.data && syncHealth.control)
                ? 'Both polls are answering.'
                : ('The page is showing the last good values for whatever this '
                   + 'loop draws. ' + (syncHealth.why || ''));
        }

        /* ---- WHAT TO DO NEXT -------------------------------------------
           ONE LIST, AND EVERYTHING READS IT. The badge and every button glow
           come from `factory.next_step`, so a path added later is one entry
           on the server rather than a condition copied into three renderers
           that drift apart -- which is a fault this page has shipped before,
           a light computed from one column while the sentence beside it came
           from another.

           It rides `/dashboard/data`, the two-second poll that runs on every
           tab, because the Factory tab is the one place the condition would
           have been visible anyway. */

        /* Which tone a step's button wears. The two buttons that mean the
           attempt WON are green, the one that means it is over is red, and
           the money and admin steps are amber -- they are work, not news. */
        const NEXT_TONE = {
            'btn-factory-passed': 'call-good',
            'btn-factory-graduate': 'call-good',
            'btn-factory-blown': 'call-bad',
        };
        /* Every button this can ever light, so the class is cleared from the
           others on each pass. A glow left behind on a button whose turn has
           passed is worse than no glow: it is an instruction to do something
           already done. */
        const NEXT_BUTTONS = ['btn-factory-passed', 'btn-factory-graduate',
                              'btn-factory-blown', 'btn-factory-open',
                              'btn-hedge-withdraw', 'btn-hedge-fund',
                              'btn-offer-record'];

        /* WHERE THE PANEL GOES, measured rather than guessed. Below the
           badge when the viewport has room, above it when it does not --
           which is what "put it where I can read it" actually requires on a
           header that sits at the top on a desktop and wraps on a phone.
           Called on open rather than on the poll, so a panel nobody is
           looking at costs nothing. */
        function placeNextPop() {
            const badge = document.getElementById('next-badge');
            const pop = document.getElementById('next-pop');
            if (!badge || !pop) return;
            /* **PORTALLED TO <body> ON FIRST OPEN.**
               position:fixed was not enough and z-index never could be. An
               ancestor of the badge opens a stacking context -- a
               backdrop-filter, a transform or an opacity anywhere up the
               chain is enough, and no position property is required -- and a
               z-index set INSIDE one is clamped to it however large the
               number. The panel kept painting under the gate chips with
               z-index 2147483000.
               Moving the node out from under every ancestor is the only fix
               that does not depend on auditing the whole chain, and it stays
               moved: this runs once. */
            if (pop.parentElement !== document.body) {
                document.body.appendChild(pop);
            }
            // Measure with it laid out but still invisible, or the height is
            // zero and the flip decision is made on nothing.
            pop.style.visibility = 'hidden';
            pop.style.display = 'block';
            const b = badge.getBoundingClientRect();
            const h = pop.offsetHeight;
            const w = pop.offsetWidth;
            const pad = 8;
            const below = b.bottom + pad;
            const room = window.innerHeight - below;
            // Below if it fits; otherwise above; and if neither fits, pin it
            // to the top edge rather than let it run off the screen.
            let top = (h <= room) ? below : (b.top - pad - h);
            top = Math.max(pad, Math.min(top, window.innerHeight - h - pad));
            let left = b.right - w;
            left = Math.max(pad, Math.min(left, window.innerWidth - w - pad));
            pop.style.top = top + 'px';
            pop.style.left = left + 'px';
            pop.style.insetInlineStart = '';
            pop.style.display = '';
            pop.style.visibility = '';
        }

        let lastSteps = [];
        function renderNextStep(steps) {
            steps = lastSteps = Array.isArray(steps) ? steps : [];
            const badge = document.getElementById('next-badge');
            const pop = document.getElementById('next-pop');
            const count = document.getElementById('next-count');
            if (!badge || !pop) return;

            const now = steps.filter(x => x.urgency === 'now');
            badge.classList.toggle('has-work', now.length > 0);
            if (now.length > 1) {
                count.style.display = ''; count.textContent = String(now.length);
            } else {
                count.style.display = 'none';
            }
            badge.title = steps.length
                ? (steps[0].title + ' — hover for the rest')
                : 'Nothing waiting';

            pop.innerHTML = steps.length
                ? steps.map((x, i) => `<div class="step ${x.urgency === 'soon' ? 'soon' : ''}">
                        <div class="step-title"><span class="n">${i + 1}.</span>
                            ${escapeHtml(x.title)}</div>
                        <div class="step-what">${escapeHtml(x.what)}</div>
                        ${x.tab ? `<div class="step-where">on the ${escapeHtml(x.tab)} tab</div>` : ''}
                    </div>`).join('')
                : `<div class="step"><div class="step-title">Nothing waiting</div>
                     <div class="step-what">No attempt needs settling and the
                     books agree. If one is running, the next thing to do is
                     trade it.</div></div>`;

            /* ONE BUTTON AT A TIME. The list is ordered by the order the work
               actually happens, so lighting all of them at once would point
               at step three while step one is undone. The first step that
               names a button gets it; `broker_reset` names none, because the
               fix for that one is at the broker and no button here does it. */
            glowNext();
        }

        /* **THE GLOW BELONGS TO THE ACCOUNT ON SCREEN.** A step for another
           one never lights a button here: pressing it would act on this
           account. Its own tab in the switcher carries a dot instead. */
        function glowNext() {
            const now = lastSteps.filter(x => x.urgency === 'now' && x.button);
            const lit = (now.find(x =>
                (x.account_id == null || x.account_id === shownLineage())
                && (x.hedge_account_id == null || !hedgePick
                    || Number(x.hedge_account_id) === Number(hedgePick)))
                || {}).button || null;
            NEXT_BUTTONS.forEach(id => {
                const el = document.getElementById(id);
                if (!el) return;              // not every tab is built yet
                const want = (id === lit);
                const tone = NEXT_TONE[id] || 'call-warn';
                el.classList.toggle(tone, want);
                // ...and strip the other two, so a button that changes
                // meaning between polls cannot keep yesterday's colour.
                ['call-good', 'call-bad', 'call-warn']
                    .filter(c => c !== tone)
                    .forEach(c => el.classList.remove(c));
            });
        }

        /* Hover, focus and touch all open it, and all three measure first.
           The panel lives on <body> now, so opening and closing is ours to
           do -- and it stays open while the pointer is over the PANEL, or a
           three-line step could never be read. */
        function openNextPop() {
            const pop = document.getElementById('next-pop');
            if (!pop) return;
            placeNextPop();
            pop.classList.add('open');
        }
        function closeNextPop() {
            document.getElementById('next-pop')?.classList.remove('open');
        }
        (function wireNextPop() {
            const badge = document.getElementById('next-badge');
            const pop = document.getElementById('next-pop');
            if (!badge || !pop) return;
            badge.addEventListener('mouseenter', openNextPop);
            badge.addEventListener('focusin', openNextPop);
            badge.addEventListener('click', openNextPop);
            // A short grace period, so crossing the gap between the badge
            // and the panel does not close it.
            let timer = null;
            const leave = () => {
                clearTimeout(timer);
                timer = setTimeout(() => {
                    if (!badge.matches(':hover') && !pop.matches(':hover')
                        && !badge.matches(':focus-within')) closeNextPop();
                }, 180);
            };
            badge.addEventListener('mouseleave', leave);
            badge.addEventListener('focusout', leave);
            pop.addEventListener('mouseenter', () => clearTimeout(timer));
            pop.addEventListener('mouseleave', leave);
            document.addEventListener('keydown',
                e => { if (e.key === 'Escape') closeNextPop(); });
            // The badge moves on a resize or a scroll; a panel left at the
            // old coordinates is worse than one that is closed.
            window.addEventListener('resize', () => {
                if (pop.classList.contains('open')) placeNextPop();
            });
            window.addEventListener('scroll', () => {
                if (pop.classList.contains('open')) placeNextPop();
            }, { passive: true });
        })();

        async function fetchDashboardData() {
            try {
                const response = await fetch('/dashboard/data', {
                    headers: { 'X-API-Key': apiKey() }
                });

                if (response.status === 401 || response.status === 403) {
                    // A stored key that stopped working is worse than no key:
                    // it retries silently forever. Drop it and ask again.
                    localStorage.removeItem(KEY_STORE);
                    setStatus('Auth failed', '--accent-red');
                    console.error('Dashboard auth failed - key cleared, reload to re-enter.');
                    return;
                }
                if (!response.ok) throw new Error('HTTP ' + response.status);

                const data = await response.json();
                syncStatus('data', true);
                // The header badge and every button glow, on every tab.
                renderNextStep(data.factory_next_step);
                renderDashboard(data);
            } catch (error) {
                console.error("Dashboard Sync Failed:", error);
                syncStatus('data', false, '/dashboard/data: ' + error.message);
            }
        }

        function renderDashboard(data) {
            // The news badge rides the poll the page already makes, so it is
            // there whichever tab you are on. It has to: a blackout that only
            // announces itself on the News tab announces itself to nobody.
            renderNewsBadge(data.news);

            // Same poll, and for the plainest reason of all: every figure
            // below belongs to exactly one operator's fleet, and until this
            // was drawn the page never said which.
            renderOperator(data.operator);

            // The terminals ride their OWN endpoint, not this payload: it is
            // filesystem state that changes when somebody changes it, so
            // polling it alongside the fleet twice a second would be a cost
            // with no payer. This only asks when the tab is open.
            refreshTerminals(false);

            // Same poll, same reason, and here it is stronger: a halt is the one
            // state where every panel below carries on looking exactly as it did
            // while the fleet was trading. The switch and its band are the only
            // things that say otherwise, so they cannot be one tab away.
            renderKillSwitch(data.risk);

            // 1. Calculate Globals
            let totalBalance = 0;
            let totalEquity = 0;
            let totalProfit = 0;

            // Sort all arrays for stable rendering
            data.master_accounts.sort((a, b) => a.master_id.localeCompare(b.master_id));
            data.slave_accounts.sort((a, b) => a.slave_id.localeCompare(b.slave_id));
            data.master_live_trades.sort((a, b) => a.ticket - b.ticket);
            data.slave_executions.sort((a, b) => a.slave_id.localeCompare(b.slave_id) || a.slave_ticket - b.slave_ticket);

            // THE MASTER IS NOT IN THESE TOTALS. It is where the trader places
            // trades -- a demo, most likely -- so its balance is not money we
            // have and its floating P&L is not money we stand to make. The
            // lot sizes it posts are not even copied: each slave sizes from its
            // own `risk_pct`. Summing it in put imaginary money in the headline
            // figure and made the fleet look larger than the seats it holds.
            // What the fleet was HANDED, which is what every headline below is
            // worth measuring against. It is the sum of the initial balances
            // and not of the current ones, so the denominator holds still while
            // the numerator moves -- dividing by today's balance would make a
            // losing fleet's loss shrink as it got worse.
            let totalInitial = 0;
            data.slave_accounts.forEach(acc => {
                totalBalance += acc.balance;
                totalEquity += acc.equity;
                if (Number.isFinite(acc.initial_balance) && acc.initial_balance > 0) {
                    totalInitial += acc.initial_balance;
                }
            });

            let totalSlaveFloating = 0;
            data.slave_executions.forEach(t => totalSlaveFloating += t.profit);

            totalProfit = totalSlaveFloating;

            // innerHTML, not textContent: the share rides in a span so it can
            // be dimmed. Balance and equity are shown as their CHANGE from what
            // the fleet started with -- "$503,523" answers nothing on its own,
            // and "(-1.17%)" is the whole standing at a glance.
            const drift = (value) => totalInitial ? (value - totalInitial) / totalInitial * 100 : null;
            document.getElementById('global-balance').innerHTML =
                withShare(formatMoney(totalBalance), drift(totalBalance), 2, true);
            document.getElementById('global-equity').innerHTML =
                withShare(formatMoney(totalEquity), drift(totalEquity), 2, true);

            const profitEl = document.getElementById('global-profit');
            // Floating P&L is already a change, so it is divided directly
            // rather than run through drift().
            profitEl.innerHTML = withShare(formatMoney(totalProfit),
                totalInitial ? totalProfit / totalInitial * 100 : null, 2, true);
            profitEl.className = 'metric-value ' + (totalProfit >= 0 ? 'profit-pos' : 'profit-neg');

            // 2. Render Accounts
            const accGrid = document.getElementById('accounts-container');
            let accHtml = '';

            // The banner only when something is wrong with the master; when
            // it is healthy it is a ROW in the table below. Returns whether it
            // took the banner, so this renderer knows not to draw the row too.
            const masterIsLoud = renderSignalSource(data);

            const slaves = data.slave_accounts || [];

            // What each terminal is actually holding. The cards showed equity
            // and balance, which are equal whenever nothing is open — so the
            // one state worth watching was the one they could not show.
            const openCount = {}, floatSum = {};
            (data.slave_executions || []).forEach(t => {
                openCount[t.slave_id] = (openCount[t.slave_id] || 0) + 1;
                floatSum[t.slave_id] = (floatSum[t.slave_id] || 0) + t.profit;
            });

            // Same rule the fleet table applies to its `firm` column: with one
            // broker on the fleet every cell reads "MetaQuotes Ltd.", and a
            // column that cannot vary carries no information. It comes back the
            // moment a terminal reports a different one.
            const brokers = new Set(slaves.map(s => s.broker).filter(Boolean));
            document.getElementById('slaves-table')
                    .classList.toggle('hide-broker', brokers.size < 2);
            document.getElementById('slaves-note').innerHTML = slaves.length
                ? (brokers.size === 1 ? `All ${slaves.length} terminals are on
                     <strong>${[...brokers][0]}</strong>. ` : '')
                  + `Floating P&amp;L moves with the market; balance only changes when a
                     position closes.`
                : '';

            /* THE MASTER, AS A ROW. Same columns, because the question is a
               comparison: it simply has no `initial` -- it is not an
               evaluation, holds no seat and has no drawdown limit -- which
               prints as a dash rather than as a number that would invite
               being read alongside the prop accounts'. The facts it has and
               they do not (margin level, the last signal) go in its group
               header, which is where a fact about THE MASTER belongs. */
            const masters = data.master_accounts || [];
            const openByMaster = {};
            (data.master_live_trades || []).forEach(t => {
                openByMaster[t.master_id] = (openByMaster[t.master_id] || 0) + 1;
            });
            const last = data.last_signal;
            if (masters.length && !masterIsLoud) {
                accHtml += `<tr class="tgroup"><td colspan="10">Master — signal source
                    <span class="what">where the trades are placed · last signal ${last
                        ? `#${last.seq} ${last.symbol} ${ago(last.received_at) || ''}`
                        : 'none yet'}</span></td></tr>`;
                masters.forEach(m => {
                    const live = m.status === 'online';
                    const seen = ago(m.last_ping);
                    const open = openByMaster[m.master_id] || 0;
                    accHtml += `
                    <tr>
                        <td class="lead">${m.master_id}</td>
                        <td class="${live ? 'hint' : 'seen-bad'}"
                            title="${fmtWhen(m.last_ping) || 'never reported'}">
                            ${live ? '' : '⚠ '}${seen || 'never'}</td>
                        <td class="broker-col hint">${m.broker || '—'}</td>
                        <td class="num unset" title="The master is not an evaluation: no seat, no phase, no drawdown limit, and its lot size is not copied.">—</td>
                        <td class="num">${formatMoney(m.balance)}</td>
                        <td class="num">${formatMoney(m.equity)}</td>
                        <td class="num ${open ? '' : 'unset'}">${open || '—'}</td>
                        <td class="num unset">—</td>
                        <td class="num unset">—</td>
                        <td class="num hint">${fNum(m.margin_level, 2)}%</td>
                    </tr>`;
                });
            }
            if (slaves.length) {
                accHtml += `<tr class="tgroup"><td colspan="10">Slaves — copying it
                    <span class="what">${slaves.length} terminal${slaves.length === 1 ? '' : 's'},
                    one per prop account</span></td></tr>`;
            }

            slaves.forEach(s => {
                const initial = Number.isFinite(s.initial_balance) && s.initial_balance > 0
                    ? s.initial_balance : NaN;
                const pnl = initial > 0 ? s.equity - initial : NaN;
                const pct = initial > 0 ? (pnl / initial) * 100 : NaN;
                const pnlCls = Number.isFinite(pnl) ? (pnl >= 0 ? 'good' : 'bad') : '';
                const open = openCount[s.slave_id] || 0;
                const floating = open ? (floatSum[s.slave_id] || 0) : 0;
                // `status` is the SERVER's verdict (fleet.node_status), so this
                // column and the fleet table's cannot drift apart.
                const live = s.status === 'online';
                const seen = ago(s.last_ping);
                accHtml += `
                    <tr>
                        <td class="lead">${s.slave_id}</td>
                        <td class="${live ? 'hint' : 'seen-bad'}"
                            title="${fmtWhen(s.last_ping) || 'never reported'}">
                            ${live ? '' : '⚠ '}${seen || 'never'}</td>
                        <td class="broker-col hint">${s.broker || '—'}</td>
                        <td class="num hint">${formatMoneyOrNA(initial)}</td>
                        <td class="num">${formatMoney(s.balance)}</td>
                        <td class="num">${formatMoney(s.equity)}</td>
                        <td class="num ${open ? '' : 'unset'}">${open || '—'}</td>
                        <td class="num ${open ? (floating >= 0 ? 'good' : 'bad') : 'unset'}">${
                            open ? formatMoney(floating) : '—'}</td>
                        <!-- One figure and its scale, not two figures. The
                             bare trailing percent read as a second column of
                             its own -- same size, same row, no relationship
                             stated -- which is the reading the brackets fix. -->
                        <td class="num ${pnlCls}">${Number.isFinite(pnl)
                            ? withShare(formatMoney(pnl), pct, 2, true)
                            : '<span class="unset">—</span>'}</td>
                        <td class="num hint">${fNum(s.margin_level, 2)}%</td>
                    </tr>
                `;
            });
            accGrid.innerHTML = accHtml
                || '<tr><td colspan="10" class="hint">No terminal has reported yet.</td></tr>';

            // 3. Render Trades Linker
            const tbody = document.getElementById('trades-tbody');
            
            // Get currently expanded rows to preserve state
            const expandedRows = new Set();
            document.querySelectorAll('.expanded-master').forEach(row => {
                expandedRows.add(row.id.replace('master-', ''));
            });

            let tradesHtml = '';
            
            // Map mapped slaves
            const mappedSlavesByMaster = {};
            data.slave_executions.forEach(se => {
                if(se.master_ticket > 0) {
                    if(!mappedSlavesByMaster[se.master_ticket]) mappedSlavesByMaster[se.master_ticket] = [];
                    mappedSlavesByMaster[se.master_ticket].push(se);
                }
            });

            // Iterate Master Trades
            data.master_live_trades.forEach(mt => {
                const slaves = mappedSlavesByMaster[mt.ticket] || [];
                const isExpanded = expandedRows.has(mt.ticket.toString());
                const masterClass = isExpanded ? "master-row expanded-master" : "master-row";
                const slaveClass = isExpanded ? "slave-row expanded" : "slave-row";
                
                const profitClass = mt.profit >= 0 ? 'profit-pos' : 'profit-neg';

                tradesHtml += `
                    <tr class="${masterClass}" id="master-${mt.ticket}" onclick="toggleRow(${mt.ticket})">
                        <td>#${mt.ticket}</td>
                        <td><span class="symbol-badge">${mt.symbol}</span></td>
                        <td>${getOrderTypeStr(mt.type)}</td>
                        <td>${mt.volume.toFixed(2)}</td>
                        <td>${formatPips(mt.open_price)}</td>
                        <td>${slaves.length} Linked</td>
                        <td class="${profitClass}">${formatMoney(mt.profit)}</td>
                        <td><span class="chevron">▼</span></td>
                    </tr>
                    <tr class="${slaveClass}" id="slave-${mt.ticket}">
                        <td colspan="8">
                            <div class="slave-table-wrapper">
                                <table class="inner-table">
                                    <thead>
                                        <tr>
                                            <th>Slave ID</th>
                                            <th>Slave Ticket</th>
                                            <th>Exec Type</th>
                                            <th>Volume</th>
                                            <th>Exec Price</th>
                                            <th>SL</th>
                                            <th>TP</th>
                                            <th>Floating Profit</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                `;
                
                if(slaves.length === 0) {
                    tradesHtml += `<tr><td colspan="8" style="text-align:center; padding: 1rem; color:var(--text-muted)">Waiting for execution...</td></tr>`;
                } else {
                    slaves.forEach(s => {
                        const sProfitClass = s.profit >= 0 ? 'profit-pos' : 'profit-neg';
                        tradesHtml += `
                            <tr>
                                <td style="font-weight:600; color:#82B1FF;">${s.slave_id}</td>
                                <td>#${s.slave_ticket}</td>
                                <td>${getOrderTypeStr(s.type)}</td>
                                <td>${s.volume.toFixed(2)}</td>
                                <td>${formatPips(s.open_price)}</td>
                                <td>${formatPips(s.sl)}</td>
                                <td>${formatPips(s.tp)}</td>
                                <td class="${sProfitClass}">${formatMoney(s.profit)}</td>
                            </tr>
                        `;
                    });
                }
                
                tradesHtml += `
                                    </tbody>
                                </table>
                            </div>
                        </td>
                    </tr>
                `;
            });
            
            // Also display unmapped manual trades (master_ticket = 0)
            const manualSlaves = data.slave_executions.filter(se => se.master_ticket === 0);
            if(manualSlaves.length > 0) {
                 tradesHtml += `
                    <tr class="master-row">
                        <td colspan="8" style="text-align:center; padding: 2rem 1rem; color:var(--accent-red); font-weight:600; letter-spacing:1px; background:rgba(255,23,68,0.05); border-radius: 12px; margin-top: 1rem;">
                           ⚠️ ${manualSlaves.length} MANUAL / UNMAPPED SLAVE TRADES DETECTED ⚠️
                        </td>
                    </tr>
                `;
                manualSlaves.forEach(ms => {
                    const profitClass = ms.profit >= 0 ? 'profit-pos' : 'profit-neg';
                    tradesHtml += `
                        <tr class="master-row" style="border-left: 3px solid var(--accent-red)">
                            <td><span style="color:var(--text-muted)">Unmapped</span></td>
                            <td><span class="symbol-badge">${ms.symbol}</span></td>
                            <td>${getOrderTypeStr(ms.type)}</td>
                            <td>${ms.volume.toFixed(2)}</td>
                            <td>${formatPips(ms.open_price)}</td>
                            <td><span style="color:var(--accent-red)">Orphaned in <strong>${ms.slave_id}</strong></span></td>
                            <td class="${profitClass}">${formatMoney(ms.profit)}</td>
                            <td></td>
                        </tr>
                    `;
                });
            }

            if(data.master_live_trades.length === 0 && manualSlaves.length === 0) {
                tradesHtml = `<tr><td colspan="8" style="text-align:center; padding: 3rem; color:var(--text-muted)">No active trades found in the network.</td></tr>`;
            }

            tbody.innerHTML = tradesHtml;
        }

        /* TWO LOOPS, AND ONLY ONE OF THEM FOLLOWED THE RULE.
           `pollControl` says it plainly -- "Only the visible panel is
           rendered. Four tabs' worth of fetches on every tick would make the
           poll the slowest thing on the page, and three of them would be
           invisible." This one fetched and rendered the terminals tab every
           two seconds whatever you were looking at, into hidden DOM.

           It still FETCHES on every tick wherever you are, because two things
           it carries are not about this tab: the master-down banner and the
           fleet balance cards. What it no longer does is rebuild three tables
           nobody can see.

           And neither loop stopped for a backgrounded window. A browser tab
           left open overnight polled all night; `document.hidden` backs both
           off to 30 seconds, and `visibilitychange` brings them straight back
           so returning to the page does not mean waiting half a minute for a
           number. */
        const POLL_FAST_MS = 2000, POLL_SLOW_MS = 4000, POLL_HIDDEN_MS = 30000;
        function pollEvery(normal) {
            return (typeof document !== 'undefined' && document.hidden)
                ? POLL_HIDDEN_MS : normal;
        }

        async function pollDashboard() {
            await fetchDashboardData();
            // EVERY RENDER WRITES ENGLISH. The renderers build their panels
            // from template literals and know nothing about language, which is
            // deliberate -- one place decides, and it is here. Re-walking a
            // just-rebuilt panel is the cost of not threading `t()` through
            // four hundred string concatenations.
            if (lang === 'ar') translateTree(document.body);
            setTimeout(pollDashboard, pollEvery(POLL_FAST_MS));
        }

        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) { pollDashboard(); refreshFleet(true); }
        });

        pollDashboard();

        /* =====================================================================
           THE CONTROL CENTRE
           =====================================================================
           Two loops, deliberately different speeds.

           The terminal view polls every 2s because floating P&L moves every
           tick. The fleet view is driven by `/live/version` -- three counters
           (last signal seq, last execution id, open alert count) that between
           them move on every event that changes the picture. Only when one
           moves does anything refetch. Rebuilding a 20,000-cell chart because a
           price ticked would make the page unusable for the sake of a number
           already shown two panels up. */

        const api = (path, options = {}) => fetch(path, {
            ...options,
            headers: { 'X-API-Key': apiKey(), 'Content-Type': 'application/json',
                       ...(options.headers || {}) },
        });

        async function getJSON(path) {
            const response = await api(path);
            if (!response.ok && response.status !== 409) throw new Error('HTTP ' + response.status);
            return response.json();
        }

        /* Every write goes through here, so a refusal from `control.py` is
           surfaced instead of being swallowed. The API returns
           {ok:false, error:"..."} with a 400 -- that error text is written for
           a person to read, so show it verbatim. */
        /* `quiet` hands a structured refusal back to the caller instead of
           toasting it. Only for a refusal the caller can ANSWER -- the
           duplicate-transfer guard asks a question, and a toast is not a
           place to answer one. Everything else keeps the old behaviour, so
           no refusal can go silent by accident. */
        async function post(path, body, opts) {
            const response = await api(path, { method: 'POST', body: JSON.stringify(body || {}) });
            /* **AN UNHANDLED ERROR IS NOT JSON**, so `data` stays empty and
               every 500 read as the bare string "HTTP 500" -- which names
               the transport and says nothing about the cause. FastAPI
               answers "Internal Server Error" as plain text and the real
               reason is in the server log, so say BOTH: the status, and
               that the log is where the rest of it is. Read the body
               once, as text, and parse from that -- `response.json()`
               consumes the stream, so a failed parse leaves nothing to
               fall back on. */
            const raw = await response.text().catch(() => '');
            let data = {};
            try { data = raw ? JSON.parse(raw) : {}; } catch (e) { /* not JSON */ }
            if (!response.ok || data.ok === false) {
                const why = data.error || data.reason
                    || (response.status === 404
                        ? 'The server does not know this action. It is running '
                          + 'older code than this page: restart it.' : '')
                    || (response.status >= 500
                        ? `the server failed (HTTP ${response.status}). `
                          + `The reason is in its log: journalctl -u tradesync, `
                          + `or the window running serve.py`
                        : `HTTP ${response.status}${raw ? ' - ' + raw.slice(0, 160) : ''}`);
                if (opts && opts.quiet) return { ...data, ok: false, error: why };
                toast(why, 'bad');
                lastPostError = why;
                return null;
            }
            lastPostError = '';
            return data;
        }

        /* **WHY THE LAST WRITE FAILED, FOR A FORM TO SHOW.** A toast is
           gone in seconds and a dialog that simply stays open says only
           that something went wrong. The forms that keep themselves open
           on failure read this and put it where the operator is already
           looking. */
        let lastPostError = '';


        /* ---- THE TERMINALS ---------------------------------------------------
           NO BACKTICKS IN THESE COMMENTS. Some sit inside template literals,
           where a backtick ends the string and empties the whole page -- the
           defect 'checks/controlcheck.py' runs node --check for.

           THE PAGE KNEW ABOUT NODES AND NOT ABOUT TERMINALS. A node is an EA
           identity that has posted telemetry; a terminal is a directory with a
           startup.ini. A parked MT5-4 has no node row, so until this panel it
           could not appear anywhere on this page at all.

           It rides its OWN endpoint and not /dashboard/data, because this is
           filesystem state that changes when somebody changes it -- polling it
           twice a second alongside the fleet would be a cost with no payer. It
           refreshes while the tab is open, and at most every 4 seconds. */
        let termState = null;
        let termLastFetch = 0;
        let termBusy = false;

        async function refreshTerminals(force) {
            const panel = document.getElementById('panel-terminals');
            const sub = document.getElementById('tsub-box');
            /* Both: the tab has to be open AND its Terminals sub showing.
               Without the second test this kept reading the filesystem while
               somebody was looking at the trade linker. */
            if (!force && (!panel || !panel.classList.contains('active')
                           || !sub || !sub.classList.contains('active'))) return;
            if (!force && Date.now() - termLastFetch < 4000) return;
            if (termBusy) return;
            termBusy = true;
            try {
                const response = await api('/live/terminals');
                if (!response.ok) return;
                termState = await response.json();
                termLastFetch = Date.now();
                renderTerminals();
            } catch (e) { /* the next poll tries again */ }
            finally { termBusy = false; }
        }

        function renderTerminals() {
            const body = document.getElementById('terminals-tbody');
            if (!body || !termState) return;
            /* Do not redraw what someone is using: a refresh would destroy
               the button an open menu is anchored to. The fleet table has
               the same rule for the same reason. */
            if (document.querySelector('.row-menu')) return;

            const budget = document.getElementById('term-budget');
            if (budget) {
                const s = termState;
                const tight = s.running >= s.budget;
                budget.className = 'term-budget' + (tight ? ' tight' : '');
                budget.textContent = s.running + ' of ' + s.budget
                    + ' running · load ' + (s.load[0] || 0).toFixed(2)
                    + ' on ' + s.cores + ' vCPU';
                budget.title = tight
                    ? 'Past about 2.0 load the terminals start missing polls, '
                      + 'which reads as a copier bug rather than as a full machine.'
                    : 'Measured at roughly 0.35 of load per running terminal.';
            }

            body.innerHTML = termState.terminals.map(function (t) {
                const acct = t.account || {};
                const name = t.is_master ? 'master' : (acct.label || '—');
                const stateCls = t.state === 'running' ? 'good'
                    : t.state === 'parked' ? 'muted' : 'warn';
                const checks = t.warnings.length
                    ? '<span class="pill bad" title="'
                      + escapeHtml(t.warnings.join(' · '))
                      + '">⚠ ' + t.warnings.length + '</span>'
                    : '<span class="pill good">ok</span>';
                /* The role is derived server-side from the expert and the
                   preset, so this cell can never disagree with the files. */
                const roleCls = t.role === 'master' ? 'good'
                    : t.role === 'unknown' ? 'bad' : 'muted';
                /* A STALE MASTER KEY IS SILENT OTHERWISE. The terminal runs,
                   the EA is attached, every post is refused, and typing the
                   new key into the input box fixes it only until the next
                   restart. This is the one place it shows. */
                const keyPill = t.key_in_sync === false
                    ? ' <span class="pill bad" title="The MASTER_KEY in this '
                      + 'terminal\'s preset does not match the server. Its '
                      + 'posts are refused. Use ⋯ → Sync from the server.'
                      + '">key stale</span>'
                    : '';
                /* Spelled out on a terminal with no expert that is not the
                   master. A blank cell there invites exactly the "fix" that
                   attached the slave EA to the hedge broker. */
                const expert = t.expert
                    ? escapeHtml(t.expert) + (t.expert_installed ? ''
                        : ' <span class="pill bad">not installed</span>')
                    : (t.is_master ? '—'
                        : '<span class="muted">none — correct for a hedge terminal</span>');
                const busy = t.busy
                    ? ' <span class="pill">' + escapeHtml(t.busy) + '…</span>' : '';
                return '<tr>'
                    + '<td class="lead">MT5-' + escapeHtml(t.n) + '</td>'
                    + '<td><span class="pill ' + roleCls + '" title="'
                    + escapeHtml(ROLE_NOTE[t.role] || '')
                    + '">' + escapeHtml(t.role || '—') + '</span>' + keyPill + '</td>'
                    + '<td><span class="pill ' + stateCls + '">' + escapeHtml(t.state)
                    + '</span>' + busy + '</td>'
                    + '<td>' + escapeHtml(name)
                    + (acct.phase ? ' <span class="muted">' + escapeHtml(acct.phase)
                        + '</span>' : '')
                    + (acct.open_positions ? ' <span class="pill warn">'
                        + acct.open_positions + ' open</span>' : '') + '</td>'
                    + '<td>' + escapeHtml(t.login || '—')
                    + (t.has_password ? ''
                        : ' <span class="pill warn">no password</span>') + '</td>'
                    + '<td>' + escapeHtml(t.slave_id || '—') + '</td>'
                    + '<td>' + expert + '</td>'
                    + '<td>' + checks + '</td>'
                    + '<td class="right"><button class="row-dots" type="button" '
                    + 'data-term="' + escapeHtml(t.n) + '">⋯</button></td>'
                    + '</tr>';
            }).join('');

            /* A COUNT ON THE SUB-TAB. A panel one click away is a panel
               nobody is looking at, and these warnings are the kind that
               describe a terminal which starts, logs in and copies nothing.
               The Guardrails tab badges its subs for the same reason. */
            const faults = termState.terminals
                .reduce(function (n, x) { return n + x.warnings.length; }, 0);
            const badge = document.getElementById('badge-terminals');
            if (badge) {
                badge.textContent = faults;
                badge.style.display = faults ? '' : 'none';
            }

            body.querySelectorAll('[data-term]').forEach(function (b) {
                b.addEventListener('click', function () { openTerminalMenu(b); });
            });
        }

        function terminalRow(n) {
            if (!termState) return null;
            return termState.terminals.find(function (t) {
                return t.n === String(n);
            }) || null;
        }

        /* One menu, grouped, each item carrying the value it would change --
           the rule the fleet table's menu already follows. Seven unlabelled
           glyphs read as seven equal actions when the first edits a field and
           the last deletes a directory. */
        /* ---------------------------------------------------------- roles
           THE ROLE TABLE COMES FROM THE SERVER, so a role added to
           terminals.ROLES appears in all three selects -- new terminal,
           configure, change role -- with nothing changed here. Hardcoding
           the list in the browser is how a fourth role ends up half-added. */
        let ROLE_SPECS = null;

        async function roleSpecs() {
            if (ROLE_SPECS) return ROLE_SPECS;
            try {
                const r = await fetch('/live/terminal-roles',
                                      { headers: { 'X-API-Key': apiKey() } });
                const d = await r.json();
                ROLE_SPECS = d.roles || [];
            } catch (e) {
                ROLE_SPECS = [];
            }
            /* The table cell and the row menu read their tooltip from here,
               so it is fed from the same source as the selects rather than
               being a second copy of the same sentences. */
            ROLE_SPECS.forEach(function (s) { ROLE_NOTE[s.role] = s.note; });
            if (!ROLE_NOTE.unknown) {
                ROLE_NOTE.unknown = 'an expert this server has no role for';
            }
            return ROLE_SPECS;
        }

        function roleSpec(name) {
            return (ROLE_SPECS || []).find(function (s) { return s.role === name; });
        }

        const ROLE_NOTE = {};   /* filled from the server; see roleSpecs() */

        function fillRoleSelect(sel, chosen) {
            if (!sel) return;
            sel.innerHTML = (ROLE_SPECS || []).map(function (s) {
                return '<option value="' + escapeHtml(s.role) + '">'
                     + escapeHtml(t(s.label)) + '</option>';
            }).join('');
            if (chosen) sel.value = chosen;
        }

        /* An identity field that does not apply is HIDDEN, not left enabled
           and ignored -- a hedge terminal has no node id, and a box asking
           for one implies it does. */
        function syncRoleFields(role, labelEl, rowEl, hintEl, noteEl) {
            const s = roleSpec(role);
            if (noteEl) noteEl.textContent = s ? t(s.note) : '';
            if (!rowEl) return;
            const needs = !!(s && s.needs_ident);
            rowEl.style.display = needs ? '' : 'none';
            if (needs && labelEl) labelEl.textContent = t(s.ident_label || 'id');
            if (needs && hintEl && s.ident_hint) hintEl.textContent = t(s.ident_hint);
        }

        async function openRoleSet(n) {
            const row = terminalRow(n);
            if (!row) return;
            await roleSpecs();
            document.getElementById('roleset-title').textContent =
                '🎛 ' + t('Role') + ' — MT5-' + n;
            const sel = document.getElementById('roleset-role');
            fillRoleSelect(sel, row.role);
            document.getElementById('roleset-ident').value = row.slave_id || '';
            document.getElementById('form-terminal-roleset').dataset.n = n;
            sel.onchange = function () { refreshRolePlan(n); };
            document.getElementById('roleset-ident').oninput = function () {
                document.getElementById('roleset-confirm').checked = false;
            };
            openModal('dlg-terminal-roleset');
            refreshRolePlan(n);
        }

        /* THE PLAN IS THE SERVER'S, not re-derived here. "Make MT5-2 a slave"
           is three file changes on a live trading box, and a second copy of
           that reasoning in the browser would be free to disagree with the
           one that actually runs. */
        async function refreshRolePlan(n) {
            const role = document.getElementById('roleset-role').value;
            const ident = document.getElementById('roleset-ident').value.trim();
            syncRoleFields(role,
                document.getElementById('roleset-ident-label'),
                document.getElementById('roleset-ident-row'),
                document.getElementById('roleset-ident-hint'),
                document.getElementById('roleset-note'));

            const plan = await post('/control/terminals/' + n + '/role',
                                    { role: role, ident: ident, preview: true });
            const list = document.getElementById('roleset-plan');
            const warn = document.getElementById('roleset-warning');
            const crow = document.getElementById('roleset-confirm-row');
            const go = document.getElementById('roleset-go');
            const latent = document.getElementById('roleset-latent');
            if (!plan || !plan.ok) {
                list.innerHTML = '';
                warn.textContent = (plan && (plan.error || plan.blocked)) || '';
                crow.style.display = 'none';
                go.disabled = true;
                latent.textContent = '';
                return;
            }
            list.innerHTML = (plan.steps || []).map(function (s) {
                return '<li>' + escapeHtml(s) + '</li>';
            }).join('');
            warn.textContent = plan.warning ? '⚠ ' + plan.warning : '';
            crow.style.display = plan.warning ? '' : 'none';
            document.getElementById('dlg-terminal-roleset')
                .classList.toggle('danger', !!plan.warning);
            if (!plan.warning) document.getElementById('roleset-confirm').checked = false;
            go.disabled = plan.from === plan.to && !plan.needs_ident;
            latent.textContent = plan.running
                ? t('This terminal is RUNNING and keeps the role it booted with until it is restarted.')
                : '';
        }

        async function terminalKeySync(n) {
            await postTerminalKey(n, { sync: true },
                'Master key copied from the server to MT5-' + n + '.');
        }

        function openTerminalKeyForm(n) {
            const t = terminalRow(n);
            if (!t) return;
            document.getElementById('terminal-key-title').textContent =
                '🔑 Master key for MT5-' + n;
            /* Never prefilled. Nothing reads the stored key back, and a
               dot-filled box would imply something could. */
            document.getElementById('terminal-key-input').value = '';
            document.getElementById('terminal-key-latent').textContent =
                t.state === 'running'
                    ? 'This terminal is RUNNING. The EA reads its inputs when '
                      + 'it attaches, so this applies at the next restart and '
                      + 'not now.'
                    : '';
            document.getElementById('form-terminal-key').dataset.n = n;
            openModal('dlg-terminal-key');
        }

        async function postTerminalKey(n, body, okMsg) {
            const result = await post('/control/terminals/' + n + '/key', body);
            if (!result) return;
            if (!result.ok) {
                toast(result.error || 'Could not write the key', 'warn');
                return;
            }
            toast(okMsg, 'good');
            /* WRITE AND RESTART ARE SEPARATE ON PURPOSE. The EA only re-reads
               its preset when it attaches, but restarting the master drops
               the signal feed for every slave behind it, so the operator
               chooses the moment. */
            if (result.note) toast(result.note, 'warn');
            refreshTerminals(true);
        }

        function openTerminalMenu(button) {
            const n = button.dataset.term;
            const t = terminalRow(n);
            if (!t) return;
            const items = [];
            items.push({ group: 'What it is' });
            items.push({ label: 'Role',
                         note: t.role + ' — '
                             + (ROLE_NOTE[t.role] || 'cannot tell from the files'),
                         act: null });
            items.push({ label: 'Configure…',
                         note: t.login
                             ? t.login + (t.has_password ? '' : ' · no password')
                             : 'no login yet',
                         act: function () { openTerminalForm(n); } });

            /* THE MASTER KEY LIVES IN THE PRESET, NOT THE EA'S INPUT BOX.
               MT5 rebuilds an expert's inputs from its .set every time it
               attaches, so a key typed into the running EA is gone on the
               next restart. Only a master terminal has one at all. */
            if (t.role === 'master') {
                items.push({ group: 'Master key' });
                items.push({
                    label: t.key_in_sync === false
                        ? '⚠ Stale — does not match the server'
                        : (t.key_in_sync === true ? '✓ Matches the server'
                                                  : 'Cannot compare'),
                    note: t.key_in_sync === false
                        ? 'every post from this terminal is being refused'
                        : (t.key_in_sync === true
                            ? 'in ' + (t.params || 'the preset')
                            : 'the server has no TRADESYNC_MASTER_KEY set'),
                    act: null });
                items.push({ label: 'Sync from the server',
                             note: 'copies the key across — nothing to type',
                             act: function () { terminalKeySync(n); } });
                items.push({ label: 'Set it by hand…',
                             note: 'only for a key the server does not have',
                             act: function () { openTerminalKeyForm(n); } });
            }
            items.push({ group: 'What it runs' });
            items.push({ label: 'Change its role…',
                         note: (ROLE_NOTE[t.role] ? t.role : 'not set')
                             + ' → slave / master / hedge',
                         act: function () { openRoleSet(n); } });
            if (t.state === 'running') {
                items.push({ label: 'Stop it and park it',
                             note: 'parking survives a reboot',
                             act: function () { terminalStop(n, false); } });
                items.push({ label: 'Restart it',
                             note: 'applies a changed startup.ini',
                             act: function () { terminalRestart(n); } });
            } else {
                items.push({ label: 'Start it',
                             note: t.state === 'parked' ? 'also unparks it' : '',
                             act: function () { terminalStart(n); } });
            }
            if (!t.is_master) {
                items.push({ group: 'Ending it' });
                items.push({ label: 'Delete this terminal…', danger: true,
                             note: 'the directory, not the account',
                             act: function () { terminalDelete(n); } });
            }
            showRowMenu(button, 'MT5-' + n, items);
        }

        document.addEventListener('ui:floater', function (event) {
            if (event.detail.source !== 'rowmenu') {
                document.querySelectorAll('.row-menu').forEach(function (m) { m.remove(); });
            }
        });

        /* Fixed to <body>, because the table lives in an overflow-x container
           and an absolutely positioned child of a scroll box is clipped by it. */
        function showRowMenu(button, title, items) {
            closeOtherFloaters('rowmenu');
            document.querySelectorAll('.row-menu').forEach(function (m) { m.remove(); });
            const menu = document.createElement('div');
            menu.className = 'row-menu';
            const head = document.createElement('div');
            head.className = 'row-menu-head';
            head.textContent = title;
            menu.appendChild(head);
            items.forEach(function (item) {
                if (item.group) {
                    const g = document.createElement('div');
                    g.className = 'row-menu-group';
                    g.textContent = item.group;
                    menu.appendChild(g);
                    return;
                }
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'row-menu-item' + (item.danger ? ' danger' : '');
                const label = document.createElement('span');
                label.textContent = item.label;
                b.appendChild(label);
                if (item.note) {
                    const note = document.createElement('span');
                    note.className = 'row-menu-note';
                    note.textContent = item.note;
                    b.appendChild(note);
                }
                b.addEventListener('click', function () { menu.remove(); item.act(); });
                menu.appendChild(b);
            });
            document.body.appendChild(menu);
            const box = button.getBoundingClientRect();
            const h = menu.offsetHeight;
            /* Flip above when there is no room below. What falls off the
               bottom is the END of the list, which is the destructive group. */
            let top = box.bottom + 4;
            if (top + h > window.innerHeight - 8) top = Math.max(8, box.top - h - 4);
            menu.style.top = top + 'px';
            menu.style.left = Math.max(8, Math.min(
                box.right - menu.offsetWidth,
                window.innerWidth - menu.offsetWidth - 8)) + 'px';
            const close = function (event) {
                if (menu.contains(event.target)) return;
                menu.remove();
                document.removeEventListener('mousedown', close);
            };
            setTimeout(function () {
                document.addEventListener('mousedown', close);
                /* On CAPTURE: the table scrolls in its own box and that does
                   not bubble. Feature-test closest, because a page scroll
                   targets the document, which has none. */
                document.addEventListener('scroll', function (event) {
                    if (event.target && event.target.closest
                        && event.target.closest('.row-menu')) return;
                    if (document.body.contains(menu)) menu.remove();
                }, true);
            }, 0);
        }

        async function terminalStart(n) {
            const result = await post('/control/terminals/' + n + '/start', {});
            if (!result) return;
            if (result.warning) toast(result.warning, 'warn');
            toast('MT5-' + n + ' starting', 'good');
            setTimeout(function () { refreshTerminals(true); }, 1500);
        }

        async function terminalStop(n, force) {
            const result = await post('/control/terminals/' + n + '/stop',
                                      { force: !!force }, { quiet: true });
            if (result && result.needs_force) {
                /* A refusal the operator can ANSWER, so it asks rather than
                   toasting -- the split the duplicate-transfer guard already
                   makes. Stopping a terminal whose account holds a position
                   leaves those positions with nothing managing them. */
                if (await yes(result.error + '\n\nStop it anyway?')) {
                    return terminalStop(n, true);
                }
                return;
            }
            if (!result || result.ok === false) {
                toast((result && result.error) || 'could not stop it', 'bad');
                return;
            }
            toast('MT5-' + n + ' stopped and parked', 'good');
            setTimeout(function () { refreshTerminals(true); }, 1500);
        }

        async function terminalRestart(n) {
            await terminalStop(n, false);
            await refreshTerminals(true);
            const t = terminalRow(n);
            if (t && t.state === 'running') return;   /* the stop was refused */
            await terminalStart(n);
        }

        function openTerminalForm(n) {
            const t = terminalRow(n);
            if (!t) return;
            document.getElementById('terminal-title').textContent =
                'Configure MT5-' + n;
            document.getElementById('terminal-login').value = t.login || '';
            document.getElementById('terminal-server').value = t.server || '';
            /* There is no Expert box any more: the role decides the expert,
               the preset and which identity key goes in it, because those
               three have to agree and typing them separately is how they
               stop agreeing. The select is seeded below. */
            document.getElementById('terminal-slave').value = t.slave_id || '';
            document.getElementById('terminal-symbol').value = t.symbol || 'XAUUSD';
            document.getElementById('terminal-period').value = t.period || 'H1';
            /* Always blank on open, never prefilled -- nothing reads the
               stored password back, and a dot-filled box would imply that
               something could. The hint carries what blank MEANS, which is
               the part that matters: leaving it alone is the common case. */
            document.getElementById('terminal-pass').value = '';
            document.getElementById('terminal-pass-hint').textContent =
                t.has_password
                    ? 'A password is stored. Leave this blank to keep it.'
                    : 'No password is stored yet, so this terminal cannot log '
                      + 'itself in. It goes into a root-owned 0600 file on the box.';
            document.getElementById('terminal-latent').textContent =
                t.state === 'running'
                    ? 'This terminal is RUNNING. A terminal keeps the '
                      + 'configuration it booted with, so what you write here '
                      + 'applies at the next restart and not now.'
                    : '';
            /* Seeded from what the terminal IS, so opening Configure and
               pressing save cannot silently change its role. The identity
               field follows the role, because a hedge terminal has no node
               id and a box asking for one implies it does. */
            roleSpecs().then(function () {
                const sel = document.getElementById('terminal-role');
                fillRoleSelect(sel, t.role);
                const sync = function () {
                    syncRoleFields(sel.value,
                        document.getElementById('terminal-ident-label'),
                        document.getElementById('terminal-ident-row'),
                        document.getElementById('terminal-ident-hint'),
                        document.getElementById('terminal-role-hint'));
                };
                sel.onchange = sync;
                sync();
            });
            document.getElementById('form-terminal').dataset.n = n;
            openModal('dlg-terminal');
        }

        async function terminalDelete(n) {
            const typed = await askOne('Delete MT5-' + n + '?\n\nThis removes the '
                + 'DIRECTORY, not the evaluation -- the account, its trades, '
                + 'its seat history and its fee live in the database and are '
                + 'untouched.\n\nType ' + n + ' to confirm:');
            if (typed === null) return;
            const result = await post('/control/terminals/' + n + '/delete',
                                      { confirm: typed });
            if (!result) return;
            toast('MT5-' + n + ' deleted', 'good');
            refreshTerminals(true);
        }

        function wireTerminals() {
            const nu = document.getElementById('term-new');
            if (nu) nu.addEventListener('click', function () {
                const nums = (termState ? termState.terminals : [])
                    .map(function (t) { return parseInt(t.n, 10); })
                    .filter(function (x) { return !isNaN(x); });
                document.getElementById('terminal-new-n').value =
                    String(nums.length ? Math.max.apply(null, nums) + 1 : 1);
                document.getElementById('terminal-new-src').value = '1';
                const s = termState;
                document.getElementById('terminal-new-note').textContent = s
                    ? 'It is created PARKED, with no login and no SLAVE_ID. '
                      + s.running + ' of ' + s.budget + ' terminals are running now.'
                    : '';
                roleSpecs().then(function () {
                    const sel = document.getElementById('terminal-new-role');
                    fillRoleSelect(sel, 'slave');
                    const hint = document.getElementById('terminal-new-role-hint');
                    const sync = function () {
                        const spec = roleSpec(sel.value);
                        hint.textContent = spec ? t(spec.note) : '';
                    };
                    sel.onchange = sync;
                    sync();
                });
                openModal('dlg-terminal-new');
            });

            const form = document.getElementById('form-terminal');
            if (form) form.addEventListener('submit', async function (event) {
                event.preventDefault();
                const n = form.dataset.n;
                const data = Object.fromEntries(new FormData(form).entries());
                /* Lifted out of the body and sent as its own request, so the
                   password is never part of the payload that gets audited.
                   Cleared from the DOM before either goes out. */
                const password = data.password || '';
                delete data.password;
                document.getElementById('terminal-pass').value = '';

                const result = await post('/control/terminals/' + n + '/configure', data);
                if (!result) return;
                if (password) {
                    const stored = await post(
                        '/control/terminals/' + n + '/password', { password: password });
                    if (stored) toast('MT5-' + n + ' password stored', 'good');
                }
                closeModal('dlg-terminal');
                toast('MT5-' + n + ' configured', 'good');
                if (result.note) toast(result.note, 'warn');
                refreshTerminals(true);
            });

            const roleForm = document.getElementById('form-terminal-roleset');
            if (roleForm) roleForm.addEventListener('submit', async function (event) {
                event.preventDefault();
                const n = roleForm.dataset.n;
                const role = document.getElementById('roleset-role').value;
                const ident = document.getElementById('roleset-ident').value.trim();
                const confirmed = document.getElementById('roleset-confirm').checked;
                const result = await post('/control/terminals/' + n + '/role',
                    { role: role, ident: ident, confirm: confirmed });
                if (!result) return;
                if (!result.ok) {
                    /* A refusal waiting only on the checkbox is not a failure:
                       re-draw the plan so the warning and the box are there. */
                    if (result.needs_confirm) {
                        toast(t('Tick the box to confirm this change'), 'warn');
                        refreshRolePlan(n);
                        return;
                    }
                    toast(result.error || t('Could not change the role'), 'warn');
                    return;
                }
                closeModal('dlg-terminal-roleset');
                toast('MT5-' + n + ' → ' + role, 'good');
                if (result.note) toast(result.note, 'warn');
                refreshTerminals(true);
            });

            const keyForm = document.getElementById('form-terminal-key');
            if (keyForm) keyForm.addEventListener('submit', async function (event) {
                event.preventDefault();
                const n = keyForm.dataset.n;
                const box = document.getElementById('terminal-key-input');
                const key = box.value || '';
                box.value = '';                       // out of the DOM first
                if (!key) { toast('Nothing typed, nothing changed', 'warn'); return; }
                closeModal('dlg-terminal-key');
                await postTerminalKey(n, { key: key },
                    'MT5-' + n + ' master key written');
            });

            const made = document.getElementById('form-terminal-new');
            if (made) made.addEventListener('submit', async function (event) {
                event.preventDefault();
                const data = Object.fromEntries(new FormData(made).entries());
                const result = await post('/control/terminals', data);
                if (!result) return;
                closeModal('dlg-terminal-new');
                toast('MT5-' + data.n + ' created, parked', 'good');
                refreshTerminals(true);
            });
        }

        function toast(message, kind) {
            // Short, fixed phrases, so the dictionary reaches them directly
            // rather than through the walker -- a toast is gone before the
            // next poll would have caught it.
            if (typeof t === 'function') message = t(message);
            const el = document.createElement('div');
            el.className = 'toast ' + (kind || '');
            el.textContent = message;
            document.body.appendChild(el);
            setTimeout(() => el.remove(), 6000);
        }

        /* ---- THE EMERGENCY STOP ---------------------------------------------
           NO BACKTICKS IN THE COMMENTS BELOW. Some of these sit inside template
           literals, where a backtick ends the string and empties the whole page
           -- the defect 'checks/controlcheck.py' runs node --check for.

           **A halt stops the fleet TAKING trades. It never closes one.** That is
           the same line the news guard draws, and this repository has shipped
           the wrong side of it twice, so it is worth being explicit about here
           too: pressing this does not flatten anything. What it does is stop the
           router deciding, and take back every instruction that has not reached
           the market yet -- an entry in flight is still an entry.

           The state rides '/dashboard/data', the poll the page already makes
           every two seconds, for the same reason the news badge does: this
           control is on every tab, and it cannot be gated behind '/live/version'
           -- those counters move on signals, executions, closes and alerts, and
           a halt is none of them. Cached against them the switch would keep
           reading STOP for as long as nothing traded, which is exactly the
           state a halted fleet is in. */

        let haltState = { halted: false };
        let haltBusy = false;

        function renderKillSwitch(risk) {
            const button = document.getElementById('kill-switch');
            const band = document.getElementById('halt-band');
            const halted = !!(risk && risk.is_halted);
            haltState = { halted, reason: risk && risk.halt_reason,
                          at: risk && risk.halted_at, by: risk && risk.halted_by };

            document.body.classList.toggle('fleet-halted', halted);
            button.classList.toggle('stopped', halted);
            /* **THE STOP IS IN A MENU AND ITS RESULT MUST NOT BE.** Two taps
               to reach the switch is the trade that was asked for; two taps to
               find out the fleet is stopped is not a trade, it is a page that
               looks like it is trading. The button that opens the menu goes
               red and says so, and the band across the page is unchanged. */
            const profile = document.getElementById('profile-btn');
            if (profile) profile.classList.toggle('halted', halted);
            document.getElementById('kill-switch-text').textContent =
                halted ? 'STOPPED' : 'STOP';

            if (!halted) {
                button.title = 'EMERGENCY STOP — the fleet copies nothing more.\n'
                    + 'One click, no confirmation. It never closes an open position:\n'
                    + 'the master can still modify and close what is already running.';
                return;
            }
            // WHO and WHEN, not just THAT. On a fleet more than one person can
            // reach, "why is nothing trading" is answered by a name and a time.
            const who = haltState.by || 'someone';
            const when = fmtWhen(haltState.at);
            button.title = 'The fleet is STOPPED. Click to let it trade again.\n'
                + 'Stopped by ' + who + (when ? ' at ' + when : '')
                + (haltState.reason ? '\nReason: ' + haltState.reason : '');
            band.innerHTML =
                '<span>⏻ FLEET STOPPED — nothing is being copied.</span>'
                + '<span class="why">by ' + escapeHtml(who)
                + (when ? ' · ' + escapeHtml(when) : '')
                + (haltState.reason ? ' · ' + escapeHtml(haltState.reason) : '')
                + '</span>'
                + '<span class="why">A halt is an entry gate — any position already'
                + ' open is still in the market and still closes with the master.</span>';
        }

        /* ================= THE PROFILE MENU =============================
           A plain `hidden` toggle on an element that is already in the header,
           not a body-level panel built in JS. The fleet table's `⋯` needs that
           machinery because it lives inside a horizontal scroll box that would
           clip it; the header clips nothing and never scrolls, so an absolutely
           positioned child of it is the whole job. What it does share with the
           other menu is the three ways out -- a click elsewhere, Escape, and
           picking something -- because a menu that stays open after you have
           used it is one you then have to dismiss.

           **PICKING SOMETHING CLOSES IT, EXCEPT THE STOP.** Theme and language
           are done the moment you press them. The stop is not: resuming opens a
           confirmation dialog, and tearing the menu down from under a dialog
           that is being opened is how a modal ends up with nothing behind it.
           `renderKillSwitch` has already repainted the button by then. */
/* **ONE FLOATING LAYER AT A TIME, AND NOT ONE OF THEM MAY RELY ON A
   `document` CLICK ALONE.** Every popover on this page dismisses itself
   with its own `document.addEventListener('click', ...)`, and they do not
   know about each other -- so the first one to call `stopPropagation()`
   silently disables the dismissal of all the rest.

   That is exactly what happened: `profile-btn` stops propagation to keep
   its own menu open, so the gate card never heard the click that should
   have shut it, stayed open, and -- sitting at z-index 2147483000 to
   escape the glass panels' stacking contexts -- painted straight over the
   menu on a phone. It read as a z-index fault and no z-index could have
   fixed it: the card was supposed to be gone, not behind.

   So a layer ANNOUNCES that it is opening and the others stand down. No
   registry to keep in step, and a new popover joins by listening. */
function closeOtherFloaters(source) {
    document.dispatchEvent(new CustomEvent('ui:floater', { detail: { source } }));
}

        const profileBtn = document.getElementById('profile-btn');
        const profileMenu = document.getElementById('profile-menu');

        /* **PORTALLED TO `<body>`, BECAUSE NO z-index COULD EVER HAVE FIXED
           THIS.** The menu was `position:absolute` inside `header`, and the
           header is `position:fixed; z-index:50` -- a stacking context. A
           z-index set inside one cannot climb out of it, so the menu's 120
           only ordered it against its siblings and the whole header painted
           at 50. Anything at the root above 50 covered it, and the gate card
           is a body child at 2147483000. On a phone the header drops to
           `z-index:auto`, which puts the menu below ordinary page content
           too. It was raised to 120 once already and of course nothing
           changed.
           `.row-menu` and `.gate-card` both learned this and both portal to
           the body. This is the third time, so it is the pattern now. */
        function placeProfileMenu() {
            if (profileMenu.hidden) return;
            const r = profileBtn.getBoundingClientRect();
            const rtl = document.documentElement.dir === 'rtl';
            profileMenu.style.visibility = 'hidden';
            const w = profileMenu.offsetWidth, h = profileMenu.offsetHeight;
            // Aligned to the button's inline-end, then clamped to the
            // viewport -- on a phone the button sits mid-row and a 264px
            // panel hanging off it would run past the screen edge.
            let left = rtl ? r.left : r.right - w;
            left = Math.max(8, Math.min(left, window.innerWidth - w - 8));
            let top = r.bottom + 8;
            if (top + h > window.innerHeight - 8) {
                top = Math.max(8, Math.min(r.top - h - 8,
                                           window.innerHeight - h - 8));
            }
            profileMenu.style.left = Math.round(left) + 'px';
            profileMenu.style.top = Math.round(top) + 'px';
            profileMenu.style.visibility = '';
        }

        function setProfileMenu(open) {
            if (open && profileMenu.parentElement !== document.body) {
                document.body.appendChild(profileMenu);
            }
            profileMenu.hidden = !open;
            profileBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
            profileBtn.classList.toggle('open', open);
            if (open) placeProfileMenu();
        }

        profileBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            const opening = profileMenu.hidden;
            if (opening) closeOtherFloaters('profile');
            setProfileMenu(opening);
        });
        // It is anchored to a button that moves, so it is re-placed rather
        // than left floating beside where the button used to be.
        window.addEventListener('resize', placeProfileMenu);
        window.addEventListener('scroll', placeProfileMenu, true);
        document.addEventListener('ui:floater', (event) => {
            if (event.detail.source !== 'profile') setProfileMenu(false);
        });
        profileMenu.addEventListener('click', (event) => {
            // The stop keeps the menu open: see above.
            if (event.target.closest('#kill-switch')) return;
            if (event.target.closest('button')) setProfileMenu(false);
        });
        document.addEventListener('click', (event) => {
            if (profileMenu.hidden) return;
            // `.profile-wrap` no longer contains the menu -- it is a body
            // child now -- so without the second test every click INSIDE
            // the menu would close it.
            if (!event.target.closest('.profile-wrap')
                && !profileMenu.contains(event.target)) setProfileMenu(false);
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && !profileMenu.hidden) {
                setProfileMenu(false);
                profileBtn.focus();
            }
        });
        // The host, once. It is how you tell two tabs apart when the operator
        // id is unset, which is the ordinary single-fleet state. Guarded
        // because the render harness has no location to read, and a line
        // reading "undefined" is exactly what `checks/pagerender.js` refuses.
        document.getElementById('pm-host').textContent =
            (typeof location !== 'undefined' && location.host) || '';

        function toggleHalt() {
            if (haltBusy) return;
            if (haltState.halted) {
                document.getElementById('resume-sub').textContent =
                    'Stopped by ' + (haltState.by || 'someone')
                    + (fmtWhen(haltState.at) ? ' at ' + fmtWhen(haltState.at) : '')
                    + (haltState.reason ? ' — ' + haltState.reason : '');
                openModal('dlg-resume');
                return;
            }
            stopFleet();
        }

        async function stopFleet() {
            const button = document.getElementById('kill-switch');
            haltBusy = true;
            button.disabled = true;
            // The reason is fixed rather than prompted for. A prompt in front of
            // an emergency stop is a box you are typing into while the thing you
            // are stopping carries on; 'fleetctl.py halt --reason' is there for
            // when you want to say more, and the audit log has the who and when
            // either way.
            const result = await post('/control/halt',
                                      { on: true, reason: 'stopped from the dashboard' });
            button.disabled = false;
            haltBusy = false;
            if (!result) return;
            renderKillSwitch({ is_halted: result.halted, halt_reason: result.reason,
                               halted_at: result.at, halted_by: result.by });
            showHaltReport(result);
            invalidate();
        }

        async function resumeFleet() {
            closeModal('dlg-resume');
            haltBusy = true;
            const result = await post('/control/halt', { on: false });
            haltBusy = false;
            if (!result) return;
            renderKillSwitch({ is_halted: false });
            toast('the fleet is copying again — it resumes on the master\'s next signal',
                  'good');
            invalidate();
        }

        /* The report, AFTER the stop has landed. Two lists, and the second one
           is the one that is easy not to think of: a halt leaves open positions
           open, and "the system is halted" must never be read as "I am flat". */
        function showHaltReport(result) {
            const pulled = result.withdrawn || [];
            const open = result.stay_open || [];
            const who = (row) => escapeHtml(row.label || ('account ' + row.account_id));
            let html = '';

            html += '<div class="halt-group"><h4>Stopped in flight — '
                 + pulled.length + '</h4>';
            html += pulled.length
                ? '<ul>' + pulled.map(w =>
                      '<li>' + escapeHtml(w.symbol) + ' #' + w.master_ticket
                    + ' — ' + who(w) + ' on ' + escapeHtml(w.node_id)
                    + '<span class="hint">' + (w.delivered
                          ? 'the terminal had it; its unfilled order is pulled'
                          : 'never collected — this one becomes no trade at all')
                    + '</span></li>').join('') + '</ul>'
                : '<p class="hint">Nothing was in flight. No instruction had been'
                  + ' issued that had not already reached the market.</p>';
            html += '</div>';

            html += '<div class="halt-group kept"><h4>Still in the market — '
                 + open.length + '</h4>';
            html += open.length
                ? '<ul>' + open.map(p =>
                      '<li>' + escapeHtml(p.symbol) + ' #' + p.master_ticket
                    + ' — ' + who(p) + ' · ' + p.volume + ' lots · floating '
                    + (p.last_profit >= 0 ? '+' : '') + Number(p.last_profit).toFixed(2)
                    + '<span class="hint">a halt does not close anything — the'
                    + ' master\'s own close, its stop-loss changes and a stop-out'
                    + ' all still reach this terminal</span></li>').join('') + '</ul>'
                : '<p class="hint">The fleet is flat. Nothing is open.</p>';
            html += '</div>';

            document.getElementById('halt-report').innerHTML = html;
            openModal('dlg-halt-report');
        }

        /* ---- modals -------------------------------------------------------
           `showModal` is what makes the page behind inert and gives ESC and the
           backdrop for free. The only rule the rest of the file has to keep is
           `isOpen`: a poller must never redraw the inside of an open dialog,
           because a 4s tick that rewrites a <select> or a table of inputs is a
           tick that throws away what the operator was in the middle of typing. */
        const dlg = (id) => document.getElementById(id);
        const isOpen = (id) => dlg(id).open;

        function openModal(id) {
            const el = dlg(id);
            if (!el.open) el.showModal();
        }
        function closeModal(id) {
            const el = dlg(id);
            if (el.open) el.close();
        }

        /* ASK, PROPERLY. `ask(title, fields, ok)` resolves to an object of the
           answers, or to null if it was dismissed -- the same shape `prompt`
           gave, with the typing `prompt` could not.

           A field is {name, label, type, options, value, hint, required}.
           `type` is 'select' (options: [[value, label], ...]), 'number', or
           anything an <input type> understands. A number comes back as a
           Number and is rejected before it is returned if it is not finite,
           which is the specific hole that let a payout be posted as `null`. */
        let askResolve = null;

        /* A blank line between paragraphs in a `confirmDialog` body,
           which renders with white-space:pre-wrap. Named rather than
           written inline: an escape sequence in a long concatenation is
           one editing accident away from a real newline inside a string
           literal, which ends the whole page script. */
        const PARA = '\n\n';

        /* A yes/no on the dialog `ask` already owns, so ESC, the cross and
           Cancel all answer the waiting caller through the one path that
           already exists. `ask` renders inputs; this renders a sentence.
           Resolves truthy on OK and null on every dismissal. */
        function confirmDialog(title, message, okLabel) {
            document.getElementById('ask-title').textContent = title;
            document.getElementById('ask-ok').textContent = okLabel || 'Yes';
            document.getElementById('ask-body').innerHTML =
                '<p class="hint" style="white-space:pre-wrap">'
                + escapeHtml(String(message)) + '</p>';
            if (lang === 'ar') translateTree(dlg('dlg-ask'));
            openModal('dlg-ask');
            return new Promise(resolve => { askResolve = resolve; });
        }

        /* The browser's own confirm() and prompt() freeze the page, look like
           somebody else's, and cannot be translated. Same words, this page's
           dialog: the first paragraph is the title, the rest is the body. */
        function splitMessage(message) {
            const parts = String(message).split('\n\n');
            const head = parts.length > 1 && parts[0].length <= 90
                ? parts.shift() : 'Are you sure?';
            return [head, parts.join('\n\n')];
        }

        async function yes(message) {
            const [head, body] = splitMessage(message);
            return (await confirmDialog(head, body, 'Yes')) !== null;
        }

        async function askOne(message, value) {
            const [head, body] = splitMessage(message);
            const got = await ask(head, [{ name: 'answer', label: 'Your answer',
                value: value || '', hint: escapeHtml(body) }], 'OK');
            return got === null ? null : got.answer;
        }

        function ask(title, fields, okLabel) {
            document.getElementById('ask-title').textContent = title;
            document.getElementById('ask-ok').textContent = okLabel || 'OK';
            document.getElementById('ask-body').innerHTML = fields.map(f => {
                const id = 'ask-f-' + f.name;
                const hint = f.hint ? `<span class="hint">${f.hint}</span>` : '';
                const need = f.required ? ' required' : '';
                if (f.type === 'select') {
                    return `<label>${escapeHtml(f.label)}${hint}
                        <select name="${f.name}" id="${id}"${need}>${
                            (f.options || []).map(([v, t]) =>
                                `<option value="${escapeHtml(String(v))}"${
                                    String(v) === String(f.value ?? '') ? ' selected' : ''
                                }>${escapeHtml(String(t))}</option>`).join('')
                        }</select></label>`;
                }
                const step = f.type === 'number' ? ' step="any"' : '';
                return `<label>${escapeHtml(f.label)}${hint}
                    <input type="${f.type || 'text'}" name="${f.name}" id="${id}"
                           value="${escapeHtml(String(f.value ?? ''))}"
                           ${f.placeholder ? `placeholder="${escapeHtml(f.placeholder)}"` : ''}
                           ${step}${need}></label>`;
            }).join('');

            // Built on demand, so the poll's walk would not reach it in time.
            if (lang === 'ar') translateTree(dlg('dlg-ask'));
            openModal('dlg-ask');
            const first = document.querySelector('#ask-body input, #ask-body select');
            if (first && first.focus) first.focus();
            return new Promise(resolve => { askResolve = resolve; });
        }

        document.getElementById('form-ask').addEventListener('submit', (event) => {
            event.preventDefault();
            const out = {};
            let bad = null;
            document.querySelectorAll('#ask-body input, #ask-body select').forEach(el => {
                if (el.type === 'number') {
                    // Blank is "not given", which some callers allow; a
                    // non-number is a mistake and must not travel as `null`.
                    if (String(el.value).trim() === '') { out[el.name] = null; return; }
                    const n = Number(el.value);
                    if (!Number.isFinite(n)) bad = bad || el.name;
                    out[el.name] = n;
                } else {
                    out[el.name] = String(el.value).trim();
                }
            });
            if (bad) { toast(`"${bad}" is not a number`, 'bad'); return; }
            closeModal('dlg-ask');
            const done = askResolve; askResolve = null;
            if (done) done(out);
        });

        // Dismissed by ESC, the ✕ or Cancel -- all three end here, so the
        // waiting caller is answered once and in one place.
        dlg('dlg-ask').addEventListener('close', () => {
            // `close` arrives a moment later: a second question asked straight
            // after the first is already open, and this is not its answer.
            if (dlg('dlg-ask').open) return;
            const done = askResolve; askResolve = null;
            if (done) done(null);
        });
        document.addEventListener('click', (event) => {
            const button = event.target.closest('[data-close]');
            if (button) closeModal(button.closest('dialog').id);
        });

        /* Symbols, labels and node ids are typed by an operator or sent up by an
           EA, so they are not the page's own text. `/admin/db` was deleted from
           `api.py` for interpolating exactly these straight into HTML -- a broker
           or symbol string was enough for stored XSS -- and building markup from
           them here is the same act. */
        /* The glyph shows the destination, not the state: in dark you are
           offered a sun, in light a moon. Same reading as the language button
           printing العربية while you are in English. */
        function paintThemeButton() {
            const dark = document.documentElement.dataset.theme !== 'light';
            const el = document.getElementById('theme-glyph');
            if (el) el.textContent = dark ? '☀' : '☾';
            const btn = document.getElementById('theme-switch');
            if (btn) btn.title = dark ? 'Switch to the light theme'
                                      : 'Switch to the dark theme';
        }

        function toggleTheme() {
            const next = document.documentElement.dataset.theme === 'light'
                ? 'dark' : 'light';
            document.documentElement.dataset.theme = next;
            try { localStorage.setItem('tradesync-theme', next); } catch (e) {}
            paintThemeButton();
            /* Nothing is forced to redraw. Vega bakes its colours in at
               render time, so the charts keep the old theme until their next
               render -- which is the 4-second poll, the same one that draws
               every number beside them. Calling a redraw by hand here would be
               a second path to the same place, and the one that gets forgotten
               when a chart is added. */
        }

        const escapeHtml = (v) => String(v === null || v === undefined ? '' : v)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

        /* THE TOOLTIP FOR EVERY VEGA CHART ON THIS PAGE.
           vega-tooltip appends its element to <body>, and the hedge curve
           lives inside a modal <dialog>. A modal renders in the TOP LAYER,
           which sits above every stacking context in the document -- so the
           tooltip came out behind the backdrop: greyed, outside the dialog,
           nowhere near the point under the cursor, and no z-index could have
           lifted it. It has to be a CHILD of the dialog, so that is what
           this does: the element is parented to the nearest <dialog>
           ancestor of the chart, or to <body> when there is not one.

           It is also clamped to the viewport on both axes, so a point near
           the right-hand edge flips the box to the left of the cursor
           instead of pushing it off the screen.

           `vegaEmbed` takes a function here in place of its options object.
           Everything in `value` has already been formatted by the spec, and
           it is escaped on the way in regardless -- a symbol or a note from
           a broker is not trusted markup. */
        function chartTooltip(hostSelector) {
            return function (handler, event, item, value) {
                const host = document.querySelector(hostSelector);
                if (!host) return;
                const parent = host.closest('dialog') || document.body;
                let el = parent.querySelector(':scope > .vg-tip');
                if (!el) {
                    el = document.createElement('div');
                    el.className = 'vg-tip';
                    parent.appendChild(el);
                }
                if (value === null || value === undefined || value === '') {
                    el.style.display = 'none';
                    return;
                }
                el.innerHTML = (value && typeof value === 'object')
                    ? '<table>' + Object.keys(value).map(k =>
                          '<tr><td class="tip-k">' + escapeHtml(k)
                          + '</td><td class="tip-v">'
                          + (value[k] === null || value[k] === undefined
                              ? '—' : escapeHtml(value[k]))
                          + '</td></tr>').join('') + '</table>'
                    : '<span class="tip-v">' + escapeHtml(value) + '</span>';
                el.style.display = 'block';
                // Measured AFTER it is filled and shown, because the flip
                // needs the real width of this tooltip, not the last one's.
                const box = el.getBoundingClientRect();
                const pad = 10, gap = 14;
                let x = event.clientX + gap, y = event.clientY + gap;
                if (x + box.width + pad > window.innerWidth) {
                    x = event.clientX - box.width - gap;
                }
                if (y + box.height + pad > window.innerHeight) {
                    y = event.clientY - box.height - gap;
                }
                el.style.left = Math.max(pad, x) + 'px';
                el.style.top = Math.max(pad, y) + 'px';
            };
        }

        const money = (v, digits = 0) => v === null || v === undefined
            ? '<span class="unset">—</span>'
            : (v < 0 ? '-' : '') + '$' + Math.abs(v).toLocaleString(undefined,
                  { minimumFractionDigits: digits, maximumFractionDigits: digits });
        const signed = (v) => v === null || v === undefined
            ? '<span class="unset">—</span>'
            : (v >= 0 ? '+' : '') + v.toLocaleString(undefined, { maximumFractionDigits: 0 });

        // ONE name for a seat, everywhere on this page and on the calendar.
        // `seat_index` is 0-based in the database because it indexes an array of
        // seats; that is an implementation detail and is never shown. It leaked
        // into the fleet table, two toasts and the trade log, so the same seat
        // read as `S1` on the calendar and `eval1 · 0` three inches below it.
        const seatName = (index) => index === null || index === undefined
            ? '<span class="unset">—</span>' : `S${Number(index) + 1}`;

        /* ================= BILINGUAL =================================
           English is the SOURCE, and an English string is its own key. That
           one decision is what makes a partial dictionary safe: anything not
           translated yet renders in English instead of as a missing-key
           placeholder, so this can be filled in a panel at a time without the
           page ever showing `factory.tab.now` to anybody.

           Translation happens by walking the DOM after each render rather
           than by tagging several hundred elements with `data-i18n`. The
           renderers rebuild their panels from template literals on a 4-second
           poll, so an attribute-based scheme would need every one of them
           edited and re-edited; a walk needs none, and re-runs for free.

           WHAT IT WILL NOT TOUCH, and these are the guards that keep an
           account named "Fleet" from being translated into a tab name:

             * only exact, whole-string matches against the dictionary;
             * never inside <td> (data), <script>, <style>, <input>;
             * never a node holding a digit, because every figure on this page
               is data and none of it is a phrase.

           The scope of this pass is the INTERFACE -- navigation, headings,
           column headers, buttons, statuses, form labels, toasts. The long
           explanatory prose in `.hint` blocks is deliberately still English:
           it is the part that carries the reasoning, and a machine-quality
           Arabic rendering of "the number this whole architecture exists to
           hold down" would be worse than the English. Adding them later is
           adding dictionary entries and nothing else. */
        /* **THE DICTIONARY IS A FILE, NOT A LITERAL IN HERE.** It was 300
           entries inline in an 8,200-line script, which made the one job a
           translator can do -- add words -- require editing the program. It
           is `web/i18n/ar.json` now: one file, sorted, diffable, and the
           thing `ops/i18n_scan.py` writes the misses back into.

           THE OBJECT IS NEVER REPLACED, only filled. `checks/pagerender.js`
           captures `AR` by reference out of the eval, and so does every
           closure in here; assigning a new object would leave all of them
           holding the empty one.

           A FAILED LOAD IS NOT A BROKEN PAGE. Missing entries already render
           in English by design -- that is what English-as-the-key buys -- so
           the worst case of the file not arriving is the state the page was
           in before any of this existed. It says so in the console and
           carries on. */
        const AR = {};
        let dictLoaded = false;

        async function loadDictionary() {
            if (dictLoaded || lang !== "ar") return;
            try {
                const res = await fetch("/i18n/" + lang + ".json");
                if (!res || !res.ok) throw new Error("HTTP " + (res && res.status));
                Object.assign(AR, await res.json());
                dictLoaded = true;
                // The page has already drawn itself in English by now, and
                // every panel redraws on its own poll -- but the chrome does
                // not, so the shell is walked again the moment the words
                // arrive instead of a second or two later.
                translateTree(document.body);
            } catch (error) {
                console.warn("[i18n] /i18n/" + lang + ".json did not load:", error);
            }
        }

        const LANGS = { en: { dir: "ltr", label: "العربية" },
                        ar: { dir: "rtl", label: "English" } };
        /* **A WAY BACK THAT DOES NOT GO THROUGH THE UI.** The language
           switch now lives in the profile menu, and when that menu rendered
           off the left edge in Arabic the one control that could undo it was
           inside the thing that was broken -- a trap with no exit on a phone,
           where clearing site data is several screens deep. `?lang=en` is the
           escape hatch: it wins over the stored choice and is then stored, so
           one URL gets you out whatever the page is doing. Cheap, and this is
           exactly the failure it is for. */
        const langParam = new URLSearchParams(location.search).get("lang");
        if (langParam === "en" || langParam === "ar") {
            try { localStorage.setItem("tradesync_lang", langParam); } catch (e) {}
        }
        let lang = (langParam === "en" || langParam === "ar") ? langParam
                 : (localStorage.getItem("tradesync_lang") === "ar" ? "ar" : "en");

        /** One phrase, in the active language. Falls through to English. */
        function t(s) {
            if (lang !== "ar") return s;
            const key = String(s == null ? "" : s).trim();
            return AR[key] || s;
        }

        const NO_TRANSLATE = new Set(["SCRIPT", "STYLE", "TEXTAREA", "INPUT",
                                      "CODE", "TD", "PRE"]);

        /* Walk and replace. Whole-string matches only, never inside a data
           cell, and never a node carrying a digit -- every figure on this page
           is data, and none of it is a phrase. */
        function translateTree(root) {
            if (lang !== "ar" || !root) return;
            const walker = document.createTreeWalker(
                root, NodeFilter.SHOW_TEXT, {
                    acceptNode(node) {
                        const owner = node.parentElement;
                        if (!owner || NO_TRANSLATE.has(owner.tagName))
                            return NodeFilter.FILTER_REJECT;
                        if (owner.closest("td, script, style"))
                            return NodeFilter.FILTER_REJECT;
                        const text = node.nodeValue.trim();
                        if (!text || /\d/.test(text))
                            return NodeFilter.FILTER_REJECT;
                        return AR[text] ? NodeFilter.FILTER_ACCEPT
                                        : NodeFilter.FILTER_REJECT;
                    },
                });
            const hits = [];
            while (walker.nextNode()) hits.push(walker.currentNode);
            for (const node of hits) {
                node.nodeValue = node.nodeValue.replace(
                    node.nodeValue.trim(), AR[node.nodeValue.trim()]);
            }
            // Placeholders and the option text of a <select> are not text
            // nodes the walker can reach.
            root.querySelectorAll("[placeholder]").forEach(el => {
                const v = AR[String(el.placeholder).trim()];
                if (v) el.placeholder = v;
            });
            root.querySelectorAll("option").forEach(el => {
                const v = AR[String(el.textContent).trim()];
                if (v) el.textContent = v;
            });
            // A COLLAPSED SIDEBAR IS NOTHING BUT TOOLTIPS. The rail hides every
            // label and leaves the icon, so `title` is the only word a reader
            // gets -- and an attribute is not a text node, so the walk above
            // could never reach it. An exact dictionary hit is required, as in
            // the placeholder pass, so a title carrying live figures is left be.
            root.querySelectorAll("[title]").forEach(el => {
                const v = AR[String(el.title).trim()];
                if (v) el.title = v;
            });
            // `aria-label` is the whole label for anything that renders as a
            // glyph -- the burger, the theme switch, the next-step badge --
            // so in Arabic a screen reader was reading the page in English.
            root.querySelectorAll("[aria-label]").forEach(el => {
                const v = AR[String(el.getAttribute("aria-label")).trim()];
                if (v) el.setAttribute("aria-label", v);
            });
        }

        function applyLang() {
            const meta = LANGS[lang];
            document.documentElement.lang = lang;
            document.documentElement.dir = meta.dir;
            const button = document.getElementById("lang-switch");
            if (button) button.textContent = meta.label;
            translateTree(document.body);
        }

        document.getElementById("theme-switch").addEventListener("click", toggleTheme);
        paintThemeButton();

        document.getElementById("lang-switch").addEventListener("click", () => {
            // A RELOAD, DELIBERATELY. Translation is one-way -- the English
            // source has been replaced in the DOM -- so going back to English
            // means rebuilding the page rather than untranslating it, and
            // every panel is rebuilt from its payload within one poll anyway.
            lang = lang === "ar" ? "en" : "ar";
            localStorage.setItem("tradesync_lang", lang);
            location.reload();
        });

        // ---- tabs ---------------------------------------------------------
        /* THREE TAB NAMES RETIRED INTO ONE, and a browser remembers the one
           it was last on. Without this map, anybody whose last tab was Safety,
           News or Channel comes back to a page with every panel hidden and no
           way to tell why -- the same failure the factory's sub-tab fallback
           was written for, one level up. The sub is set too, so they land on
           the page they actually left. */
        const RETIRED_TABS = { safety: 'alerts', news: 'news', channel: 'channel' };
        let activeTab = localStorage.getItem('tradesync_tab') || 'fleet';
        if (RETIRED_TABS[activeTab]) {
            localStorage.setItem('tradesync_sub_guardrails', RETIRED_TABS[activeTab]);
            activeTab = 'guardrails';
        }

        function showTab(name) {
            if (RETIRED_TABS[name]) {
                localStorage.setItem('tradesync_sub_guardrails', RETIRED_TABS[name]);
                name = 'guardrails';
            }
            activeTab = name;
            localStorage.setItem('tradesync_tab', name);
            document.querySelectorAll('.tab').forEach(b =>
                b.classList.toggle('active', b.dataset.tab === name));
            document.querySelectorAll('.tab-panel').forEach(p =>
                p.classList.toggle('active', p.id === 'panel-' + name));
            if (name === 'guardrails') showGuardSub(guardSub);
            if (name === 'firmlab') labOpen();
            /* The rail's nested list follows the ACTIVE tab, and the tab can
               change without the rail being touched -- restored from
               localStorage on load, or switched by code. */
            if (typeof syncRailSubs === 'function') syncRailSubs();
            refreshFleet(true);
        }
        /* **ONE SOURCE OF TRUTH FOR WHICH SUB-TAB IS OPEN**, and it is the
           real button in the panel. The rail shows a mirror of it: a click
           forwards to the real button, and the active class is read back from
           it rather than set here, so the two cannot disagree however the
           sub-tab was changed -- by the rail, by code, or by a badge.

           A MutationObserver rather than a hook in `showFactorySub`: the
           sub-tab is switched from several places and a mirror that is only
           refreshed from one of them is a mirror that goes stale. */
        /* **A SUB-TAB STRIP THAT IS NOT IN HERE IS INVISIBLE IN RAIL MODE,
           AND THAT IS NOT OBVIOUS.** `.sidenav-on .subtabbar:not(:has(
           .subtab-brand)) { display:none }` hides the strip itself, because
           the rail is supposed to be showing a mirror of it -- so adding a
           `subtabbar` to a panel and stopping there gives sub-tabs that
           appear in the wide layout and vanish entirely in the rail, which
           is how `terminals-subtabs` shipped. Registering it is the whole
           fix; everything below builds itself from the real buttons. */
        const SUB_OF = {
            guardrails: 'guardrails-subtabs',
            factory: 'factory-subtabs',
            terminals: 'terminals-subtabs',
        };

        function syncRailSubs() {
            const active = document.querySelector('.tabbar .tab.active');
            const open = active && active.dataset.tab;
            Object.keys(SUB_OF).forEach(tab => {
                const strip = document.getElementById(SUB_OF[tab]);
                const host = document.querySelector(`.tabbar .tab[data-tab="${tab}"]`);
                if (!strip || !host) return;
                let rail = document.getElementById('side-sub-' + tab);
                if (!rail) {
                    rail = document.createElement('div');
                    rail.className = 'side-sub';
                    rail.id = 'side-sub-' + tab;
                    host.after(rail);
                }
                const real = Array.from(strip.querySelectorAll('.subtab'));
                if (rail.children.length !== real.length) {
                    rail.innerHTML = '';
                    real.forEach((btn, i) => {
                        const b = document.createElement('button');
                        b.dataset.i = String(i);
                        b.addEventListener('click', () => {
                            /* **THE TAB HAS TO COME WITH IT.** Clicking the
                               real sub-button switches the sub-panel INSIDE a
                               panel that is not on screen, so picking
                               Guardrails > News from the Factory did nothing
                               visible. Open the owning tab first -- by
                               clicking its button, so the tab bar's own
                               handler runs and the factory still gets its
                               render -- and then pick the sub-view. */
                            const owner = document.querySelector(
                                `.tabbar .tab[data-tab="${tab}"]`);
                            if (owner && !owner.classList.contains('active')) owner.click();
                            const target = document.getElementById(SUB_OF[tab])
                                .querySelectorAll('.subtab')[i];
                            if (target) target.click();
                        });
                        rail.appendChild(b);
                    });
                }
                /* **AN ABSOLUTELY-POSITIONED CHILD OF A FLEX CONTAINER DOES
                   NOT KEEP ITS PLACE IN THE FLOW.** Its static position is the
                   container's content-box corner, so `left:100%` with no `top`
                   opened every flyout at the TOP of the rail rather than
                   beside the icon it belongs to. The offset has to be stated,
                   and it is read from the button itself so it stays right when
                   the rail collapses and the rows change height. */
                rail.classList.toggle('is-open-tab', tab === open);
                host.dataset.hasSub = '1';
                if (!host.hasAttribute('aria-expanded')) {
                    host.setAttribute('aria-expanded',
                        rail.classList.contains('is-expanded') ? 'true' : 'false');
                }
                rail.style.top = host.offsetTop + 'px';
                real.forEach((btn, i) => {
                    const b = rail.children[i];
                    if (!b) return;
                    /* **`textContent` IGNORES CSS.** The real button carries a
                       count badge that is `display:none` until there is
                       something to count, and reading the whole button's text
                       pulled that hidden "0" into the label -- hence "Hedge 0"
                       and "Log 0". The label is the TEXT NODES only, and the
                       count is mirrored as its own badge that is shown when
                       the real one is shown and never when it reads zero. */
                    const label = Array.from(btn.childNodes)
                        .filter(n => n.nodeType === 3)
                        .map(n => n.textContent).join(' ')
                        .replace(/\s+/g, ' ').trim();
                    const src = btn.querySelector('.badge');
                    const shown = src && src.style.display !== 'none';
                    const count = shown ? (src.textContent || '').trim() : '';
                    let ls = b.querySelector('.sl');
                    if (!ls) {
                        b.textContent = '';
                        ls = document.createElement('span');
                        ls.className = 'sl';
                        const sb = document.createElement('span');
                        sb.className = 'sb';
                        b.append(ls, sb);
                    }
                    const sb = b.querySelector('.sb');
                    if (ls.textContent !== label) ls.textContent = label;
                    if (sb.textContent !== count) sb.textContent = count;
                    sb.hidden = !count || count === '0';
                    const why = (src && src.title) || '';
                    if (sb.title !== why) sb.title = why;
                    sb.classList.toggle('warn', !!(src && src.classList.contains('warn')));
                    b.classList.toggle('active', btn.classList.contains('active'));
                });
            });
        }

        /* Collapsed state is a preference, so it outlives the tab: the one
           thing more annoying than a rail that will not collapse is one that
           forgets you collapsed it on every poll-driven redraw. */
        const RAIL_KEY = 'tradesync.rail.collapsed';
        function setRail(collapsed) {
            document.documentElement.classList.toggle('rail-collapsed', collapsed);
            const b = document.getElementById('rail-toggle');
            if (b) {
                b.title = collapsed ? 'Expand the menu' : 'Collapse the menu';
                b.setAttribute('aria-label', b.title);
            }
            try { localStorage.setItem(RAIL_KEY, collapsed ? '1' : '0'); } catch (e) {}
            // Collapsing changes every row's height, so every offset moves.
            if (typeof syncRailSubs === 'function') syncRailSubs();
        }
        try { setRail(localStorage.getItem(RAIL_KEY) === '1'); } catch (e) {}
        document.getElementById('rail-toggle').addEventListener('click', () =>
            setRail(!document.documentElement.classList.contains('rail-collapsed')));

        /* The drawer is a separate state from the desktop collapse: one is a
           preference that persists, the other is "it is open right now" and
           must not. */
        function setDrawer(open) {
            document.documentElement.classList.toggle('rail-open', open);
            // Opening the menu where you already are: its list is already out.
            if (open) {
                const cur = document.querySelector('.tabbar .tab.active');
                if (cur) expandInDrawer(cur.dataset.tab);
            }
            const b = document.getElementById('rail-open-btn');
            if (b) b.setAttribute('aria-expanded', open ? 'true' : 'false');
            const scrim = document.getElementById('rail-scrim');
            if (scrim) scrim.hidden = !open;
        }
        document.getElementById('rail-open-btn').addEventListener('click', () =>
            setDrawer(!document.documentElement.classList.contains('rail-open')));
        document.getElementById('rail-scrim').addEventListener('click', () => setDrawer(false));
        window.addEventListener('resize', () => {
            if (window.innerWidth > 720) setDrawer(false);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') setDrawer(false);
        });
        // Picking something is the end of using the menu.
        document.getElementById('sidenav').addEventListener('click', (e) => {
            if (e.target.closest('.tab') || e.target.closest('.side-sub button')) {
                setDrawer(false);
            }
        });

        document.documentElement.classList.add('sidenav-on');
        document.body.classList.add('sidenav-on');
        Object.values(SUB_OF).forEach(id => {
            const strip = document.getElementById(id);
            if (strip) new MutationObserver(syncRailSubs).observe(strip,
                { attributes:true, childList:true, subtree:true });
        });
        // The page opens on a tab; its children have to be under it already.
        syncRailSubs();
        const drawerMode = () => window.matchMedia('(max-width:720px)').matches;

        function expandInDrawer(name) {
            document.querySelectorAll('.side-sub').forEach(el =>
                el.classList.toggle('is-expanded', el.id === 'side-sub-' + name));
            document.querySelectorAll('.tabbar .tab[data-has-sub]').forEach(b =>
                b.setAttribute('aria-expanded',
                    b.dataset.tab === name ? 'true' : 'false'));
        }

        /* **CAPTURE, NOT BUBBLE.** The navigation handler is bound to this
           same element, so stopping the event from a listener on an ANCESTOR
           would be too late -- it has already run. Taken in the capture phase
           the event never reaches it, and the first tap does nothing but open
           the list. */
        document.getElementById('tabbar').addEventListener('click', (event) => {
            if (!drawerMode()) return;
            const btn = event.target.closest('.tab');
            if (!btn) return;
            const list = document.getElementById('side-sub-' + btn.dataset.tab);
            if (!list || list.classList.contains('is-expanded')) return;
            event.preventDefault();
            event.stopPropagation();
            expandInDrawer(btn.dataset.tab);
        }, true);

        document.getElementById('tabbar').addEventListener('click', (event) => {
            setTimeout(syncRailSubs, 0);
            /* **THE BUTTON HAS CHILDREN NOW.** A rail item is an icon span
               and a label span, so a click lands on one of THOSE and
               `event.target.dataset.tab` is empty -- which would have made
               every tab on the page dead except on its few pixels of padding.
               Resolve to the button the click is inside. */
            const hit = event.target.closest('.tab');
            if (!hit || !hit.dataset.tab) return;
            showTab(hit.dataset.tab);
            // Draw it NOW rather than waiting up to 4s for the next poll. The
            // factory panel is built entirely from one fetch, so an unrendered
            // tab is an empty screen rather than a stale one.
            if (hit.dataset.tab === 'factory') {
                showFactorySub(factorySub);
                renderFactory().catch(e => console.error('factory render failed:', e));
            }
        });

        // ---- fleet --------------------------------------------------------
        let accountsCache = [];

        async function renderFleet() {
            // THE 2-SECOND POLL REBUILDS THIS TABLE, and rebuilding it while a
            // menu is open destroys the button that menu is anchored to: it
            // would float beside a row that no longer exists, still carrying
            // the id it was built with. Same rule the open dialogs and the
            // selects already follow -- do not redraw what someone is using.
            if (actionMenuFor) return;
            const view = await getJSON('/control/accounts');
            accountsCache = view.accounts || [];
            const tbody = document.getElementById('fleet-tbody');
            document.getElementById('fleet-empty').style.display =
                accountsCache.length ? 'none' : 'block';

            tbody.innerHTML = accountsCache.map(a => {
                const room = a.headroom || {};
                // ONE seat, ONE name. The calendar has always drawn `S1`…`S5`
                // (`viz/calendar.py` labels `seat + 1`); this table printed the raw
                // 0-based index next to the phase, so the same seat was `S1` on one
                // page and `eval1 · 0` on another, and the fleet appeared to be
                // numbered from zero. The index in the database stays 0-based --
                // it indexes an array -- and is never shown.
                // A FACTORY LINEAGE IS NOT UNSEATED, IT IS UNSEATABLE, and
                // "unseated" invites the fix that is refused. The server owns
                // the distinction -- `fleet.fleet_view` sets `factory` off the
                // hedge ledger -- and this only draws it.
                const seat = a.factory
                    ? '<span class="pill running" title="A Funding Factory lineage: it runs on its own, hedged, and the ladder begins only after it graduates. The copier never routes to it.">FACTORY</span>'
                    : (a.seat === null || a.seat === undefined
                        ? '<span class="unset">unseated</span>' : seatName(a.seat));
                const days = a.min_trading_days
                    ? ` <span class="hint">days ${a.trading_days}/${a.min_trading_days}</span>` : '';
                // TWO LOCKS THAT MEAN OPPOSITE THINGS, and one red "LOCKED"
                // was drawing both. A fail-line breach is a corpse; a target
                // lock is a WIN being protected -- routing stopped so the pass
                // cannot be traded away. Rendering them alike is how you learn
                // to ignore the badge that matters. `awaiting_pass` is derived
                // server-side off `safety.TARGET_LOCK_REASON`, so the browser
                // never matches on prose.
                // A TERMINAL READING "online" BESIDE AN ACCOUNT NOTHING IS SENT
                // TO is the same defect this block already fixed for locks. An
                // unseated account fails `evaluate`'s "not seated" gate, so no
                // signal reaches it -- and with only the seat cell saying so,
                // three columns to the left, the row read perfectly healthy.
                // The lock wins the badge when an account is both, because it
                // says something unseating does not: WHY. Unseated is a
                // decision the operator remembers making; a fail-line breach is
                // not.
                // SEATED IS NOT THE SAME AS TRADING. An account whose ladder rung
                // has not come up is bound, online and showing a seat, and copies
                // nothing -- which reads as a broken copier rather than as the
                // ladder working. It is the third way a healthy-looking row can
                // be silent, after unseated and locked, and the only one that
                // fixes itself.
                // A HELD FACTORY ACCOUNT READ "RUN BY THE FACTORY" LIKE EVERY
                // OTHER, so nothing on this table said three of five were not
                // trading. The hold wins the badge, with its reason, exactly as
                // a lock does on a copier row.
                const heldWhy = a.routing_lock_reason || 'routing stopped';
                const refused = /hedge refused/i.test(heldWhy);
                const state = a.factory && a.routing_locked
                    ? `<span class="state ${refused ? 'warn' : 'stop'}" title="${escapeHtml(heldWhy)}. Nothing new is routed to it. Fix the cause, then ⋯ → Resume copying.">⏸ HELD · ${refused ? 'hedge refused' : 'locked'}</span>`
                    : a.factory
                    ? `<span class="state idle" title="Driven by the prop agent and mirrored by the hedge agent. Its pass, its settlement and its hedge are all on the Factory tab.">🏭 RUN BY THE FACTORY</span>`
                    : !a.routing_locked
                    ? ((a.seat === null || a.seat === undefined)
                        ? `<span class="state idle" title="It holds no seat, so no signal is routed to it. Give it one with the 🪑 button — its trades, its fee and its history are all still here.">⏸ UNSEATED · not trading</span>`
                        : a.awaiting_rung
                        ? `<span class="state idle" title="Seated, but its ladder rung has not come up. Accounts do not all start on the same trade — that is the whole point of the ladder — so this one sits out until signal ${a.start_seq}. Nothing is wrong and nothing needs pressing.">⏳ WAITING FOR SIGNAL ${a.start_seq}</span>`
                        : '')
                    : a.awaiting_pass
                        ? `<span class="state pass" title="Target met. Not trading — ask the firm for the pass, then record it with the ⬆ button and the new login it issues.">✔ TARGET MET · not trading</span>`
                        : `<span class="state stop" title="${a.routing_lock_reason || 'routing stopped'}">🔒 LOCKED</span>`;
                // The login is the account. A pass issues a NEW one and only our
                // `account_id` survives it, so this is the number that says which
                // set of broker books row 1 is currently describing -- and the
                // number you type into the terminal that trades it. It was
                // captured on the add form, corrected by the `login` button, and
                // then shown nowhere.
                const login = a.broker_login
                    ? `${a.broker_login}${a.broker_server
                          ? `<div class="hint">${a.broker_server}</div>` : ''}`
                    : '<span class="unset">not recorded</span>';
                return `<tr>
                    <td>${a.account_id}</td>
                    <td>${a.label || a.broker_login}</td>
                    <!-- The firm decides this account's target, its fail line,
                         its daily limit and its list fee, so filing one under
                         the wrong firm measures it against rules it is not held
                         to. That is invisible without this column, and it is
                         also what makes the row order legible: the table sorts
                         by firm first. -->
                    <td class="firm-col">${a.firm_label || a.firm_id}${
                        a.firm_label && a.firm_label !== a.firm_id
                            ? `<div class="hint">${a.firm_id}</div>` : ''}</td>
                    <td>${login}</td>
                    <td>${a.phase}</td>
                    <td>${seat}</td>
                    <td class="num" title="What one trade here may lose. The slave sizes from it.">${
                        a.risk_pct === null || a.risk_pct === undefined
                            ? '<span class="unset">—</span>'
                            : fRisk(a.risk_pct)}</td>
                    <!-- Where the account IS, against the base it started this
                         phase on. Not a distance to a line, which is why it is
                         the only share here that carries a sign. -->
                    <td class="num ${room.balance_pct === null || room.balance_pct === undefined
                            ? '' : (room.balance_pct >= 0 ? 'good' : 'bad')}"
                        title="Balance now, against the ${plainMoney(a.starting_balance)} this phase started on.">${
                        withShare(money(a.balance), room.balance_pct, 2, true)}</td>
                    <td class="num good"
                        title="Profit still needed to pass this phase${room.target_rule_pct
                            ? ` — the firm asks for ${room.target_rule_pct}% of the starting balance`
                            : ''}."
                        >${withShare(money(room.target), room.target_pct)}</td>
                    <!-- The share is measured from the PEAK on a trailing firm
                         and from the starting balance on a static one, which is
                         why fleet.headroom computes it and this cell only draws
                         it. Dividing by the starting balance here would
                         overstate a winning account's room by exactly the
                         profit it has made. -->
                    <td class="num bad"
                        title="How far the balance can fall before this account is dead${room.fail_rule_pct
                            ? ` — the firm's limit is ${room.fail_rule_pct}%`
                            : ''}."
                        >${withShare(money(room.fail), room.fail_pct)}</td>
                    <!-- Measured on the WORSE of balance and equity, because an
                         open position 3% down has already spent 3% of the day
                         whatever the balance still reads. The daily_basis field
                         says when the day rolls, which is the firm's hour and
                         not necessarily midnight UTC.

                         NO BACKTICKS IN HERE. This comment is inside a JS
                         template literal, so a backtick in the prose CLOSES the
                         string -- which is exactly what happened: quoting the
                         field name the way every other comment in this file
                         does emptied every table on the page with
                         "Uncaught SyntaxError: Unexpected identifier". -->
                    <td class="num daily-col ${room.daily !== null && room.daily !== undefined
                            && room.daily <= 0 ? 'bad' : ''}"
                        title="${room.daily === null || room.daily === undefined
                            ? 'This firm has no daily loss limit on file — the guard is not running for this account.'
                            : `How much more today can lose before the daily limit breaches, on the worse of balance and equity — measured down to the floor, which sits ${room.daily_rule_pct || '?'}% below where the day opened and does not move afterwards. The share is against today's opening balance${
                              room.daily_pct !== null && room.daily_pct !== undefined
                              && room.daily_rule_pct
                              && room.daily_pct > room.daily_rule_pct + 0.005
                              ? `, and it reads ABOVE the firm's ${room.daily_rule_pct}% because ${fNum(room.daily_pct - room.daily_rule_pct, 2)}% was banked today — a closed gain has to be lost before the line is reached`
                              : `, so it compares directly to the firm's ${room.daily_rule_pct || '?'}% rule`}. Rolls at ${room.daily_basis}.`}"
                        >${withShare(money(room.daily), room.daily_pct)}</td>
                    <td>${a.factory
                        ? `<span class="unset" title="The factory's prop terminal reports as role 'prop' and is read-only by design. Binding a slave terminal here is refused: the copier must never send this account an order.">— prop agent</span>`
                        : a.node
                        ? `<button class="linkbtn" data-act="bind" data-id="${a.account_id}"
                                   title="Traded by ${a.node} — click to bind a different terminal"
                                   >🔗 ${a.node}</button>`
                        : `<button class="linkbtn unbound" data-act="bind" data-id="${a.account_id}"
                                   title="No terminal trades this account — click to bind one"
                                   >🔗 bind</button>`}</td>
                    <!-- The ACCOUNT's state first, the terminal's under it. A
                         terminal reading online while the account it trades is
                         locked was the most misleading cell on this page. -->
                    <td>${state}${state ? '<div class="hint">' : ''}${a.node_status}${days}${state ? '</div>' : ''}</td>
                    <!-- ONE BUTTON, AND THE ACTIONS GET THEIR NAMES BACK.
                         This was seven unlabelled 30px glyphs; five rows of it
                         was thirty-five, and the only way to tell any of them
                         apart was to hover and wait for a tooltip. None of these
                         actions is frequent enough to be worth a permanent
                         square -- this is a panel touched a few times a week --
                         and every one of them reads better with a label than
                         with an icon. buildActionMenu builds the list; the
                         menu itself lives on the document body, because this
                         cell sits inside a horizontal scroll container that
                         would clip anything positioned within it.
                         NO BACKTICKS IN HERE: this comment is inside a JS
                         template literal, so quoting an identifier the way the
                         rest of the file does closes the string and empties
                         every table on the page. -->
                    <td class="row-actions">
                        <button class="act act-menu-btn" data-act="menu"
                                data-id="${a.account_id}" aria-haspopup="menu"
                                aria-expanded="false"
                                title="Actions for ${a.label || ('account ' + a.account_id)}"
                                >⋯</button>
                    </td></tr>`;
            }).join('');

            // A COLUMN THAT CANNOT VARY CARRIES NO INFORMATION. With one firm on
            // file every cell reads the same word, so the firm column hides
            // itself; it appears the moment a second firm does, which is also
            // the moment `to target` and `to fail` start meaning different
            // things row to row.
            const manyFirms = new Set(accountsCache.map(a => a.firm_id)).size > 1;
            tbody.closest('table').querySelectorAll('.firm-col').forEach(cell => {
                cell.style.display = manyFirms ? '' : 'none';
            });

            // `to daily` on the same rule, with ANY as the test rather than
            // ALL. A firm with no `daily_loss_pct` on file leaves an em-dash,
            // and an em-dash next to a real distance is the useful reading:
            // that account's daily guard is not running. Hiding the column
            // whenever one firm is missing the number would hide exactly the
            // fleet you most need to look at.
            const anyDaily = accountsCache.some(a =>
                (a.headroom || {}).daily !== null && (a.headroom || {}).daily !== undefined);
            tbody.closest('table').querySelectorAll('.daily-col').forEach(cell => {
                cell.style.display = anyDaily ? '' : 'none';
            });

            // Fill the selects that reference accounts, so a form cannot name
            // an account that does not exist.
            // Same rule as `renderPickers`: rebuilding a <select> throws away the
            // option under the cursor, so neither is touched while the dialog
            // holding it is open. Both of these now live in dialogs that a poll
            // tick could otherwise redraw mid-choice.
            const options = accountsCache.map(a =>
                `<option value="${a.account_id}">${a.account_id} — ${a.label || a.broker_login}</option>`).join('');
            if (!isOpen('dlg-payout')) {
                const el = document.getElementById('payout-account');
                if (el && el.innerHTML !== options) el.innerHTML = options;
            }
            // The cash form is the one place an account is OPTIONAL: a deposit
            // of your own capital belongs to no evaluation, and forcing it onto
            // one would make the per-account fee figures lie.
            if (!isOpen('dlg-cash')) {
                const cash = document.getElementById('cash-account');
                const cashOptions =
                    '<option value="">— none, this is not about one account —</option>' + options;
                if (cash && cash.innerHTML !== cashOptions) cash.innerHTML = cashOptions;
            }
        }

        /* ---- the row action menu -------------------------------------------

           The actions each carry the VALUE they would change -- the risk
           percent beside "Risk per trade", the seat beside "Unseat it" -- so
           half the time the menu answers the question that made you open it and
           you close it again without pressing anything. Three groups, and the
           grouping says something true: what you TYPED (reversible, no effect
           on trading), what it TRADES (in force on the next signal), and the
           two that END it. Order runs least to most consequential, which is
           what the old strip's hairline separator was reaching for. */
        let actionMenuFor = null;          // the account id whose menu is open

        function actionMenuEl() {
            let el = document.getElementById('act-menu');
            if (!el) {
                el = document.createElement('div');
                el.id = 'act-menu';
                el.className = 'act-menu';
                el.setAttribute('role', 'menu');
                document.body.appendChild(el);
                el.addEventListener('click', (event) => {
                    const item = event.target.closest('button[data-act]');
                    if (!item) return;
                    // Close FIRST. Several of these open a dialog, and a menu
                    // still sitting over it is both ugly and clickable.
                    closeActionMenu();
                    handleFleetAction(item);
                });
            }
            return el;
        }

        function actionMenuItems(a) {
            /* A FACTORY LINEAGE GETS A DIFFERENT MENU, because five of the
               eight verbs below are refused on it by the server, and a menu of
               things that do not work is worse than a short menu. What stays is
               what genuinely belongs to this page -- correcting what was typed
               -- plus the one item that answers "then where?".

               The server refuses all five whatever this builds: `control.seat`,
               `fleet.bind_node`, `control.promote`, `control.account_close` and
               `control.account_delete` each check `fleet.is_factory_account`
               themselves. This menu is for clarity, never for safety -- a page
               is not a permission system. */
            if (a.factory) {
                /* **RISK IS NOT ONE OF THE REFUSED VERBS, and it was dropped
                   with them anyway.** The five above each check
                   `fleet.is_factory_account` and say no; `control.account_risk`
                   does not, and on 11 Nov 2026 the reason it matters arrived:
                   a slave node was bound to the factory's own account, which is
                   how copying is switched on. `prop_account.risk_pct` is what
                   the SLAVE EA sizes a copied trade to, so for a factory
                   account the copier feeds, this is the one number that turns
                   the master's trade into money at stake -- and it was
                   reachable only from a terminal. `factory.open_lineage` said
                   so in its own comment: "`fleetctl account risk` sets it if
                   this account is ever put on the copier." */
                return [
                    { group: 'What you typed' },
                    { act: 'edit', icon: '✎', label: 'Edit details',
                      value: a.firm_label || a.firm_id },
                    { act: 'risk', icon: '◎', label: 'Risk per trade',
                      value: (a.risk_pct === null || a.risk_pct === undefined)
                          ? 'not set' : fRisk(a.risk_pct) },
                    { act: 'login', icon: '🔑', label: 'Broker credentials',
                      value: a.broker_login || 'none on file' },
                    // A held factory account must be releasable from the row
                    // that says it is held. The factory branch had no trading
                    // group at all, so the badge pointed at a button that was
                    // not there.
                    ...(a.routing_locked ? [
                        { rule: true },
                        { group: 'What it trades' },
                        { act: 'unlock', icon: '▶', label: 'Resume copying',
                          value: /hedge refused/i.test(a.routing_lock_reason || '')
                              ? 'held after a refused hedge' : 'lock resolved elsewhere' },
                    ] : []),
                    { rule: true },
                    { group: 'Where it is run from' },
                    { act: 'open-factory', icon: '🏭',
                      label: 'Open in the Factory',
                      value: 'pass, settle, hedge' },
                ];
            }
            const seated = a.seat !== null && a.seat !== undefined;
            const items = [
                { group: 'What you typed' },
                { act: 'edit', icon: '\u270e', label: 'Edit details',
                  value: a.firm_label || a.firm_id },
                { act: 'risk', icon: '\u25ce', label: 'Risk per trade',
                  value: (a.risk_pct === null || a.risk_pct === undefined)
                      ? 'not set' : fRisk(a.risk_pct) },
                { act: 'login', icon: '\ud83d\udd11', label: 'Broker credentials',
                  value: a.broker_login || 'none on file' },
                { rule: true },
                { group: 'What it trades' },
                seated
                    ? { act: 'unseat', icon: '\u23cf', label: 'Unseat it',
                        value: 'frees ' + seatName(a.seat) }
                    : { act: 'seat', icon: '\ud83e\ude91', label: 'Seat it',
                        value: 'nothing routes to it' },
                { act: 'promote', icon: '\u2b06', label: 'Record a pass',
                  value: 'from ' + (a.phase || '?') },
            ];
            /* **PAUSE AND RESUME ARE ONE PAIR, AND ONLY HALF OF IT WAS HERE.**
               The menu could resume routing and could not stop it: pausing an
               account meant `fleetctl lock` in a terminal, which is not a
               thing an operator should have to reach for to stop a live
               account taking the next trade.

               PAUSE, NOT UNSEAT. They look alike on the row and are not the
               same act -- `unseat` frees the seat for something else, which is
               what you want when swapping an account out for good; a pause
               keeps the seat, the history and the phase, and is undone with
               one click. `control.unseat`'s own docstring draws the line.
               Both are in the menu; the values say which is which. */
            if (a.routing_locked) {
                // The two locks are not the same thing -- a target lock is a
                // WIN being protected, so resuming it risks a pass already
                // earned. The menu says which one it is.
                items.push({ act: 'unlock', icon: '\u25b6', label: 'Resume copying',
                    value: a.awaiting_pass ? 'risks the pass'
                        : /hedge refused/i.test(a.routing_lock_reason || '')
                        ? 'held after a refused hedge' : 'lock resolved elsewhere',
                    tone: a.awaiting_pass ? 'warn' : '' });
            } else {
                items.push({ act: 'pause', icon: '\u23f8', label: 'Pause copying',
                    value: 'keeps ' + (seated ? seatName(a.seat) : 'its place') });
            }
            items.push({ rule: true }, { group: 'Ending it' },
                { act: 'close', icon: '\ud83d\udeab', label: 'Close the evaluation',
                  value: 'keeps its trades', tone: 'warn' },
                { act: 'delete', icon: '\ud83d\uddd1', label: 'Delete permanently',
                  value: 'not undoable', tone: 'danger' });
            return items;
        }

        function buildActionMenu(a) {
            const where = (a.seat === null || a.seat === undefined)
                ? 'no seat' : `${a.phase} \u00b7 ${seatName(a.seat)}`;
            const head = `<div class="act-menu-head">
                    <div class="who">${escapeHtml(a.label || ('account ' + a.account_id))}</div>
                    <div class="where">#${a.account_id} \u00b7 ${escapeHtml(where)}${
                        a.broker_login ? ' \u00b7 ' + escapeHtml(a.broker_login) : ''}</div>
                  </div>`;
            return head + actionMenuItems(a).map(item => {
                if (item.rule) return '<div class="act-menu-rule"></div>';
                if (item.group) return `<div class="act-menu-group">${escapeHtml(item.group)}</div>`;
                return `<button class="act-menu-item ${item.tone || ''}" role="menuitem"
                                data-act="${item.act}" data-id="${a.account_id}">
                            <span class="ico">${item.icon}</span>
                            <span class="lbl">${escapeHtml(item.label)}</span>
                            <span class="val">${escapeHtml(item.value || '')}</span>
                        </button>`;
            }).join('');
        }

        function placeActionMenu(menu, anchor) {
            const rect = anchor.getBoundingClientRect();
            const gap = 6, edge = 8;
            const width = menu.offsetWidth, height = menu.offsetHeight;
            // FLIP ABOVE when there is no room below. The last row of the fleet
            // is the one nearest the bottom of the window and therefore exactly
            // where a menu that only ever drops downwards gets cut off.
            let top = rect.bottom + gap;
            if (top + height > window.innerHeight - edge) {
                top = Math.max(edge, rect.top - height - gap);
            }
            let left = rect.right - width;        // right edges line up
            left = Math.max(edge, Math.min(left, window.innerWidth - width - edge));
            menu.style.top = `${Math.round(top)}px`;
            menu.style.left = `${Math.round(left)}px`;
        }

        function closeActionMenu() {
            const menu = document.getElementById('act-menu');
            if (menu) menu.classList.remove('open');
            document.querySelectorAll('.act-menu-btn[aria-expanded="true"]')
                    .forEach(button => button.setAttribute('aria-expanded', 'false'));
            actionMenuFor = null;
        }

        document.addEventListener('ui:floater', (event) => {
            if (event.detail.source !== 'actmenu') closeActionMenu();
        });

        function toggleActionMenu(button) {
            const id = button.dataset.id;
            if (actionMenuFor === id) { closeActionMenu(); button.focus(); return; }
            const account = accountsCache.find(a => String(a.account_id) === String(id));
            if (!account) return;
            closeOtherFloaters('actmenu');
            closeActionMenu();
            const menu = actionMenuEl();
            menu.innerHTML = buildActionMenu(account);
            menu.classList.add('open');
            placeActionMenu(menu, button);
            button.setAttribute('aria-expanded', 'true');
            actionMenuFor = id;
            const first = menu.querySelector('.act-menu-item');
            if (first) first.focus();
        }

        document.addEventListener('keydown', (event) => {
            if (!actionMenuFor) return;
            const items = [...document.querySelectorAll('#act-menu .act-menu-item')];
            if (event.key === 'Escape') {
                const opener = document.querySelector(
                    `.act-menu-btn[data-id="${actionMenuFor}"]`);
                closeActionMenu();
                if (opener) opener.focus();
                event.preventDefault();
            } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                const at = items.indexOf(document.activeElement);
                const next = event.key === 'ArrowDown'
                    ? (at + 1) % items.length
                    : (at <= 0 ? items.length - 1 : at - 1);
                if (items[next]) items[next].focus();
                event.preventDefault();
            }
        });

        document.addEventListener('mousedown', (event) => {
            if (!actionMenuFor) return;
            if (event.target.closest('#act-menu')) return;
            if (event.target.closest('.act-menu-btn')) return;   // the toggle handles itself
            closeActionMenu();
        });

        // A FIXED-POSITION MENU DOES NOT TRAVEL WITH ITS ROW, so any scroll or
        // resize orphans it. Close rather than re-anchor: re-anchoring a menu
        // whose row has scrolled out of view leaves it pointing at nothing while
        // still carrying that row's account id. Capture phase, because the
        // table scrolls inside its own box and that scroll does not bubble.
        window.addEventListener('scroll', (event) => {
            if (!actionMenuFor) return;
            // SCROLLING INSIDE THE MENU IS NOT THE PAGE MOVING UNDER IT. The
            // menu caps its own height and scrolls internally on a short
            // window, and without this guard the first wheel tick over a
            // scrollable menu closes it. `event.target` is the document for a
            // page scroll and has no closest(), hence the feature test.
            const inside = event.target && event.target.closest
                && event.target.closest('#act-menu');
            if (!inside) closeActionMenu();
        }, true);
        window.addEventListener('resize', () => { if (actionMenuFor) closeActionMenu(); });

        // ONE IMPLEMENTATION, TWO CALLERS. The row's actions now live in a
        // menu on <body> rather than in the cell, so the delegated listener on
        // the tbody can no longer see them -- and a second copy of this ladder
        // is exactly the "one job, two places" split the rest of this file
        // spends its comments undoing. The menu dispatches the same
        // `data-act`/`data-id` pair the buttons always carried.
        async function handleFleetAction(button) {
            const id = button.dataset.id;
            // The only item on a factory row's menu that is not an edit: it
            // answers the question the other five used to answer wrongly.
            if (button.dataset.act === 'open-factory') {
                closeActionMenu();
                showTab('factory');
                showFactorySub('now');
                renderFactory().catch(e => console.error('factory render failed:', e));
                return;
            }
            if (button.dataset.act === 'bind') {
                // The account is decided by the row that was clicked, so the
                // dialog asks the one question left: which terminal. The picker
                // that used to sit under the table had to ask both, and could
                // therefore be answered with a pair nobody meant.
                openBind(id);
                return;
            }
            if (button.dataset.act === 'edit') {
                await openAccount(id);
                return;
            }
            if (button.dataset.act === 'seat') {
                const acc = accountsCache.find(a => String(a.account_id) === String(id));
                const got = await ask('🪑 Seat this account', [
                    { name: 'phase', label: 'At which level', type: 'select',
                      value: (acc && acc.phase) || 'eval1',
                      hint: 'the ladder band it joins — which seat, and which '
                            + 'trade it starts on, are the router’s to decide',
                      options: [['eval1', 'eval1'], ['eval2', 'eval2'],
                                ['funded', 'funded']] },
                ], 'Seat it');
                if (!got) return;
                const phase = got.phase;
                const result = await post(`/control/accounts/${id}/seat`, { phase });
                if (result) toast(`account ${id} → ${phase} seat ${seatName(result.seat_index)}, `
                                  + `first trade at seq ${result.start_seq}`, 'good');
            } else if (button.dataset.act === 'unseat') {
                // One dialog, not two: the explanation rides on the prompt that
                // collects the reason, the way `close` does. The reason is not
                // decoration — it becomes the tenancy's exit on the calendar,
                // which is the only place that bar ever says why it stopped.
                const account = accountsCache.find(a => String(a.account_id) === String(id));
                const where = account && account.seat != null
                    ? seatName(account.seat) : 'its seat';
                const reason = await askOne(
                    `Unseat account ${id} — free ${where} and stop routing to it.\n\n`
                    + 'The next signal will not reach its terminal, and the seat is\n'
                    + 'immediately available to another account. Nothing is destroyed:\n'
                    + 'the account, its trades, its fee and its seat history all stay,\n'
                    + 'and any position it already has open still takes the master’s\n'
                    + 'modifications and still closes with it.\n\n'
                    + 'Why? It goes in the audit log and ends this tenancy on the calendar.',
                    'stood down');
                if (!reason) return;
                const result = await post(`/control/accounts/${id}/unseat`, { reason });
                if (result) toast(`account ${id} unseated — ${where} is free, and nothing `
                                  + 'is routed there until you seat something in it', 'good');
            } else if (button.dataset.act === 'promote') {
                // THREE PROMPTS IN A ROW BECAME ONE FORM. They are one
                // decision -- the firm says you passed -- and asking for them
                // one modal at a time meant cancelling the third left the
                // first two answered and nothing recorded.
                const got = await ask('⬆ Record a pass', [
                    { name: 'to_phase', label: 'Promote to', type: 'select',
                      value: 'eval2',
                      options: [['eval2', 'eval2'], ['funded', 'funded']] },
                    { name: 'login', label: 'The NEW broker login the firm issued',
                      hint: 'a pass does not hand back the same account — the firm '
                            + 'issues a new one. Blank if the email has not arrived.' },
                    { name: 'evidence', label: 'Evidence',
                      hint: 'the firm’s email id, a statement — optional' },
                ], 'Record it');
                if (!got) return;
                const to = got.to_phase;
                const evidence = got.evidence || null;
                // A pass does not hand back the same account at a higher level:
                // the firm issues a NEW one. Ours keeps its id — that is what
                // carries the seat, the tenancy history and the balance curve —
                // so only the broker login moves, and it has to be recorded or
                // the terminal on that seat reports books we no longer trade.
                const login = got.login || null;
                const result = await post(`/control/accounts/${id}/promote`,
                                          { to_phase: to, evidence, login });
                if (result) toast(`account ${id}: ${result.from_phase} → ${to}, `
                                  + `seat ${seatName(result.seat_index)}`
                                  + (result.unlocked ? ', trading resumed' : '')
                                  + (login ? `, login ${login}`
                                           : ' — set its new login with the “login” button'),
                                  'good');
            } else if (button.dataset.act === 'pause') {
                /* The reason is REQUIRED and pre-filled rather than optional.
                   It is written to `routing_lock_reason`, which the Fleet row
                   then shows -- and a paused account with no reason on it is
                   the one that stays paused for a week because nobody
                   remembers why. The default says the only thing always true
                   about it: who did it and when. */
                const today = new Date().toISOString().slice(0, 10);
                const got = await ask('\u23f8 Pause copying', [
                    { name: 'reason', label: 'Why', type: 'text',
                      value: 'paused by hand ' + today, required: true,
                      hint: 'shown on the row until it is resumed' },
                ], 'Pause it');
                if (!got || !got.reason) return;
                const result = await post(`/control/accounts/${id}/lock`,
                                          { reason: got.reason });
                if (result) toast(`account ${id} paused — it takes no new `
                                  + `signals. Its seat and open trades are `
                                  + `untouched.`, 'good');
            } else if (button.dataset.act === 'unlock') {
                const account = accountsCache.find(a => String(a.account_id) === String(id));
                // Spelling out what the lock was FOR, because the two reasons
                // want opposite answers: a target lock is normally lifted by
                // recording the pass, not by resuming trading on books you are
                // about to stop using.
                const why = account && account.awaiting_pass
                    ? 'This account is holding a PASS it already earned. Resuming '
                      + 'trading risks it. If the firm has confirmed the pass, use '
                      + '⬆ instead — that unlocks by itself.\n\nResume anyway?'
                    : `Resume copying to account ${id}?\n\n`
                      + (account && account.routing_lock_reason
                         ? `It was paused: ${account.routing_lock_reason}` : '');
                if (!await yes(why)) return;
                const result = await post(`/control/accounts/${id}/unlock`, {});
                if (result) toast(`account ${id} resumed — it takes the next signal`, 'good');
            } else if (button.dataset.act === 'risk') {
                const account = accountsCache.find(a => String(a.account_id) === String(id));
                const current = account && account.risk_pct != null ? account.risk_pct : 1;
                /* **THE POLICY CLIPS THIS AND SAID NOTHING.** `risk_pct_for`
                   is `min(account.risk_pct, policy.max_risk_pct)`, so typing 5
                   against a ceiling of 4.5 stores 5, routes 4.5, and the row
                   goes on reading 5.00% for ever. The ceiling is read here so
                   the dialog can say so BEFORE the number is typed, and the
                   toast can say so again if it still happens. */
                let cap = null;
                try {
                    const pol = await getJSON('/control/policy');
                    // `policy_show` nests it: { risk: { cap, eval1, ... } }.
                    if (pol && pol.risk && pol.risk.cap != null) cap = Number(pol.risk.cap);
                } catch (e) { /* the edit does not depend on knowing */ }
                const got = await ask('◎ Risk per trade', [
                    { name: 'risk_pct', label: 'Percent of balance ONE trade may lose',
                      type: 'number', value: current, required: true,
                      hint: 'applies to the next signal — open positions keep the '
                            + 'size they opened at.'
                            + (cap === null ? ''
                               : ' The fleet policy caps routing at '
                                 + fNum(cap, 2) + '%, so anything above that is '
                                 + 'stored but sent at the cap — raise the cap on '
                                 + 'the policy form if you mean it.') },
                ], 'Set it');
                if (!got || got.risk_pct === null) return;
                const result = await post(`/control/accounts/${id}/risk`,
                                          { risk_pct: got.risk_pct });
                if (result) {
                    const clipped = cap !== null && result.risk_pct > cap;
                    toast(`account ${id}: risk ${result.previous.toFixed(2)}% → `
                          + `${result.risk_pct.toFixed(2)}% per trade`
                          + (clipped ? ` — but the policy caps routing at `
                                       + `${fNum(cap, 2)}%, so it will send `
                                       + `${fNum(cap, 2)}%` : ''),
                          clipped ? 'warn' : 'good');
                    // The Factory card shows this same risk.
                    renderFactory().catch(() => {});
                }
            } else if (button.dataset.act === 'login') {
                const account = accountsCache.find(a => String(a.account_id) === String(id));
                const got = await ask('Broker login', [
                    { name: 'login', label: 'Broker login', required: true,
                      value: account ? account.broker_login : '',
                      hint: 'the MT5 account number the firm issued' },
                    { name: 'server', label: 'Broker server',
                      value: account ? account.broker_server : '',
                      hint: 'exactly as the terminal spells it' },
                ], 'Save');
                if (!got) return;
                const login = got.login, server = got.server || null;
                const result = await post(`/control/accounts/${id}/credentials`,
                                          { login, server });
                if (result) toast(`account ${id} now trades login ${result.login} `
                                  + `on ${result.server}`, 'good');
            } else if (button.dataset.act === 'close') {
                const got = await ask('🚫 Close this evaluation', [
                    { name: 'reason', label: 'Why it ended', type: 'select',
                      value: 'blown',
                      hint: 'it keeps its trades, its fee and its history — only '
                            + 'the seat is freed. This is not Delete.',
                      options: [['blown', 'blown — it hit the fail line'],
                                ['passed', 'passed — cleared this stage'],
                                ['paid_out', 'paid_out — a payout cleared'],
                                ['retired', 'retired — stood down by choice']] },
                ], 'Close it');
                if (!got) return;
                const reason = got.reason;
                const result = await post(`/control/accounts/${id}/close`, { reason });
                if (result) toast(`account ${id} closed (${reason}); its seat is free`, 'good');
            } else if (button.dataset.act === 'delete') {
                // The one action on this page that destroys a record, so it is
                // the one that does NOT run off a prompt(): the dialog shows the
                // row counts first and will not enable its button until the
                // account id has been typed back.
                await openDelete(id);
                return;
            }
            invalidate();
            refreshFleet(true);
        }

        document.getElementById('fleet-tbody').addEventListener('click', (event) => {
            const button = event.target.closest('button[data-act]');
            if (!button) return;
            if (button.dataset.act === 'menu') { toggleActionMenu(button); return; }
            handleFleetAction(button);
        });

        // ---- deleting an account ------------------------------------------
        let deleteAccountId = null;

        async function openDelete(id) {
            deleteAccountId = id;
            const view = await getJSON(`/control/accounts/${id}/delete`);
            const body = document.getElementById('delete-body');
            if (!view || view.ok === false) {
                body.innerHTML = `<p class="hint">${(view && view.error) || 'could not read that account'}</p>`;
                openModal('dlg-delete');
                return;
            }
            const rows = (view.destroys || []).map(d =>
                `<tr><td>${d.table}</td><td class="num">${d.rows.toLocaleString()}</td>
                     <td class="hint">${d.why}</td></tr>`).join('');
            body.innerHTML = `
                <p class="del-subject">
                    <strong>${view.label}</strong>
                    <span class="hint">account ${view.account_id} · ${view.phase}
                        · balance ${money(view.balance)}</span>
                </p>
                ${rows ? `<div class="table-scroll"><table class="data-table del-table">
                    <thead><tr><th>table</th><th class="num">rows</th><th>what goes</th></tr></thead>
                    <tbody>${rows}</tbody></table></div>
                    <p class="del-total">${view.rows_affected.toLocaleString()} row(s) destroyed.
                       This cannot be undone.</p>`
                  : `<p class="hint">Nothing else references it — this account has no
                        trades, no seat history and no fee recorded against it.</p>`}
                ${view.node ? `<p class="hint">🔗 <strong>${view.node}</strong> is bound to it
                    and will be released. The terminal itself is untouched.</p>` : ''}
                <p class="del-alt">Wanted to retire it, not erase it?
                   <strong>🚫 Close</strong> keeps every row above.</p>`;
            document.getElementById('delete-confirm').value = '';
            document.getElementById('delete-echo').textContent = view.confirm_with;
            document.getElementById('btn-delete-go').disabled = true;
            openModal('dlg-delete');
        }

        document.getElementById('delete-confirm').addEventListener('input', (event) => {
            document.getElementById('btn-delete-go').disabled =
                event.target.value.trim() !== String(deleteAccountId);
        });

        document.getElementById('form-delete').addEventListener('submit', async (event) => {
            event.preventDefault();
            const confirm = document.getElementById('delete-confirm').value.trim();
            const result = await post(`/control/accounts/${deleteAccountId}/delete`, { confirm });
            if (result) {
                toast(`account ${result.account_id} (${result.label}) deleted`
                      + `, ${result.rows_deleted} row(s) gone`
                      + (result.node_unbound ? `; ${result.node_unbound} released` : ''), 'good');
                closeModal('dlg-delete');
                invalidate();
                refreshFleet(true);
            }
        });

        // ADD AND EDIT ARE ONE DIALOG, for the same reason the firm's are: they
        // ask for the identical details, and two dialogs would be two chances
        // for one of them to fall behind the other. Everything typed at purchase
        // can be typed wrong at purchase, and until the edit existed the only
        // remedy for the wrong firm was to delete the account and add it again
        // — throwing away its seat, its fee and its history to fix a spelling.
        async function openAccount(accountId) {
            const editing = accountId
                ? accountsCache.find(a => String(a.account_id) === String(accountId))
                : null;
            const form = document.getElementById('form-account');
            form.reset();
            // Pickers first: the firm <select> has to hold the account's own firm
            // as an option before we can select it.
            await renderPickers();
            if (editing) {
                const fields = {firm_id: editing.firm_id, label: editing.label,
                                login: editing.broker_login, server: editing.broker_server,
                                phase: editing.phase,
                                starting_balance: editing.starting_balance};
                for (const [name, value] of Object.entries(fields)) {
                    const field = form.elements[name];
                    if (field && value !== null && value !== undefined) field.value = value;
                }
            }
            // The firm row hides itself when there is only one firm to pick, so
            // an edit that needs to CHANGE the firm must force it back.
            const firmField = document.getElementById('firm-field');
            if (firmField && editing) firmField.style.display = '';
            for (const id of ['account-fee-field', 'account-risk-field', 'account-cost-section']) {
                const el = document.getElementById(id);
                if (el) el.style.display = editing ? 'none' : '';
            }
            document.getElementById('account-title').textContent = editing
                ? `✎ ${editing.label || editing.broker_login}`
                : '➕ Add an account you bought';
            document.getElementById('account-submit').textContent =
                editing ? 'Save changes' : 'Add account';
            document.getElementById('account-foot-hint').textContent = editing
                ? 'The account id never changes — it is what carries its seat, its '
                  + 'history and its balance curve. Risk is the ◎ button.'
                : 'Bind it to a terminal afterwards with the 🔗 in its row.';
            form.dataset.editing = editing ? editing.account_id : '';
            describeFirmRules();
            openModal('dlg-account');
        }

        // The ＋ on the table, and the one in the empty-state line under it.
        document.getElementById('btn-add-account').onclick = () => openAccount(null);

        document.getElementById('btn-renumber-accounts').onclick = async () => {
            if (!await yes('Renumber the accounts 1…N, in the order this table shows them?\n\n'
                         + 'The account id is what carries a seat, a tenancy history '
                         + 'and a balance curve across every set of broker books, so '
                         + 'this is refused once the fleet has traded. Everything '
                         + 'pointing at an account moves with it, including the audit log. '
                         + 'The next account you add continues the run.'))
                return;
            const result = await post('/control/accounts/renumber', {});
            if (result) {
                toast((result.unchanged ? 'already 1…N in order'
                       : `${result.renumbered} account(s) renumbered`)
                      + ` — next id ${result.next_id}`, 'good');
                invalidate();
                refreshFleet(true);
            }
        };

        document.getElementById('form-account').addEventListener('submit', async (event) => {
            event.preventDefault();          // ...which also holds the dialog open
            const form = new FormData(event.target);
            const body = Object.fromEntries(form.entries());
            body.starting_balance = body.starting_balance ? Number(body.starting_balance) : null;
            const editing = event.target.dataset.editing;

            if (editing) {
                // `account_set` names its columns, so the form's `login`/`server`
                // are spelled as the database spells them.
                const result = await post(`/control/accounts/${editing}`, {
                    firm_id: body.firm_id, label: body.label,
                    broker_login: body.login, broker_server: body.server,
                    phase: body.phase, starting_balance: body.starting_balance});
                if (result) {
                    const changed = Object.keys(result.changed || {});
                    toast(changed.length
                          ? `account ${editing}: ${changed.join(', ')} updated`
                          : `account ${editing}: nothing changed`, 'good');
                    closeModal('dlg-account');
                    invalidate();
                    refreshFleet(true);
                }
                return;
            }

            body.risk_pct = body.risk_pct ? Number(body.risk_pct) : null;
            body.fee = body.fee ? Number(body.fee) : 0;
            const result = await post('/control/accounts', body);
            if (result) {
                toast(`account ${result.account_id} added`
                      + `, risk ${result.risk_pct.toFixed(2)}% per trade`
                      + (result.fee_booked ? `, fee ${money(result.fee_booked, 2)} booked` : ''), 'good');
                event.target.reset();
                closeModal('dlg-account');
                refreshFleet(true);
            }
            // On a refusal the dialog stays open with what was typed still in it.
        });

        // ---- binding a terminal -------------------------------------------
        // The account comes from the row, not from a second select.
        let bindAccountId = null;

        async function openBind(accountId) {
            bindAccountId = accountId;
            const account = accountsCache.find(a => String(a.account_id) === String(accountId));
            document.getElementById('bind-subject').textContent = account
                ? `account ${account.account_id} — ${account.label || account.broker_login}`
                + (account.node ? ` · currently ${account.node}` : ' · no terminal yet')
                : `account ${accountId}`;
            await renderPickers();
            openModal('dlg-bind');
        }

        /* Delegated: the buttons are rebuilt by `renderPickers` on every open,
           so a listener bound to them would be lost on the next render. */
        document.addEventListener('click', async (event) => {
            const btn = event.target.closest('[data-forget]');
            if (!btn) return;
            const node = btn.dataset.forget;
            const plan = await getJSON(
                `/control/nodes/${encodeURIComponent(node)}/forget`);
            if (!plan || plan.ok === false) {
                toast((plan && plan.error) || 'could not read the plan', 'warn');
                return;
            }
            const kept = (plan.keeps || [])
                .map(k => `${k.rows} ${k.table}`).join(', ');
            const ok = await confirmDialog(`Forget ${node}?`,
                `Removes ${plan.rows_removed} row(s) of registration.
`
                + `KEPT: ${kept || 'nothing'}.

`
                + `It comes back by itself if that EA ever syncs again.`,
                'Forget it');
            if (!ok) return;
            const done = await post(
                `/control/nodes/${encodeURIComponent(node)}/forget`, {});
            if (done && done.ok !== false) {
                toast(`${node} forgotten`, 'good');
                renderPickers(); refreshFleet(true);
            } else if (done) {
                toast(done.error || 'refused', 'warn');
            }
        });

        document.getElementById('form-bind').addEventListener('submit', async (event) => {
            event.preventDefault();
            const node = new FormData(event.target).get('node_id');
            let result = await post(`/control/nodes/${node}/bind`,
                                    { account_id: Number(bindAccountId) });
            /* **A PASS LEAVES THE OLD TERMINAL HOLDING THE ACCOUNT**, so the
               ordinary case for this dialog is MOVING a binding, and the
               dialog had no way to do it: bind refused because the account
               was taken, and forget refused because the node was bound.
               A dead end with the fleet pointing at a terminal that is not
               running. `force` moves it -- and `fleet.bind_node` now clears
               the previous holder, so forcing can no longer leave two
               terminals on one account. */
            if (result && result.ok === false && result.needs_force) {
                const move = await confirmDialog(
                    `Account ${bindAccountId} is on ${result.bound_to}`,
                    `Move it to ${node}? ${result.bound_to} keeps its trades `
                    + `and telemetry, and stops being this account's terminal.`,
                    'Move it');
                if (!move) return;
                result = await post(`/control/nodes/${node}/bind`,
                                    { account_id: Number(bindAccountId), force: true });
            }
            if (result && result.ok !== false) {
                toast(`${node} → account ${result.account_id}: backfilled `
                      + `${result.executions_backfilled} execution(s)`, 'good');
                closeModal('dlg-bind');
                refreshFleet(true);
                renderPickers();
            }
        });

        // The firm rows, kept so the add-account modal can say what this account
        // will be held to. They change about once a year; re-fetching them to
        // redraw a caption would be a round trip per keystroke.
        let firmsCache = [];

        // WHERE IS THE TARGET FIELD? There isn't one, and this is the answer.
        // A profit target is the FIRM's rule -- `firm.eval_p1_target_pct` and
        // its two siblings -- so every account bought from one firm shares it,
        // and typing it per account would be three chances to disagree with the
        // rules the fleet table's "to target" column is computed from. A firm
        // whose challenge has different numbers is a different firm row.
        function describeFirmRules() {
            const box = document.getElementById('account-rules');
            if (!box) return;
            const chosen = document.getElementById('firm-select').value;
            const firm = firmsCache.find(f => f.firm_id === chosen) || firmsCache[0];
            if (!firm) { box.innerHTML = '<span class="rule-note">No firm on file yet.</span>'; return; }

            const phase = document.getElementById('account-phase').value;
            const typed = Number(document.getElementById('account-start').value);
            const base = typed > 0 ? typed
                : (phase === 'funded' ? firm.funded_start_balance : firm.eval_start_balance);
            // Funded accounts do not have a target -- they have a LOCK level,
            // which is where profit is taken rather than where the level is
            // cleared. Calling both "target" is how a payout starts reading as
            // a promotion.
            const gainPct = phase === 'eval1' ? firm.eval_p1_target_pct
                : phase === 'eval2' ? firm.eval_p2_target_pct : firm.funded_lock_pct;
            // THE PHASE'S OWN LINE. `fleet.fail_pct` is the server's one
            // definition and this is the same rule: phase 2 falls back to the
            // phase 1 column when it has none of its own.
            const failPct = phase === 'funded' ? firm.funded_fail_pct
                : (phase === 'eval2' && firm.eval2_fail_pct != null)
                    ? firm.eval2_fail_pct : firm.eval_fail_pct;
            const gainWord = phase === 'funded' ? 'Locks profit at' : 'Target';

            const parts = [
                `${gainWord} <b>+${gainPct}%</b> → <b>${money(base * (1 + gainPct / 100))}</b>`,
                `Fails at <b>-${failPct}%</b> → <b>${money(base * (1 - failPct / 100))}</b>`,
            ];
            if (firm.daily_loss_pct !== null && firm.daily_loss_pct !== undefined)
                parts.push(`Daily loss limit <b>-${firm.daily_loss_pct}%</b>`);
            if (firm.min_trading_days)
                parts.push(`Needs <b>${firm.min_trading_days}</b> trading days`);
            parts.push(`List price <b>${money(firm.eval_fee)}</b>`);
            parts.push('<span class="rule-note">These are ' +
                `<b>${firm.label || firm.firm_id}</b>'s rules, not this form's — every account ` +
                'you buy there shares them, and the fleet table\'s <b>to target</b> and ' +
                '<b>to fail</b> are computed from them. A challenge with different numbers ' +
                'is a different firm. Nothing here promotes the account: when the firm ' +
                'emails you the pass, record it with <b>⬆</b> in its row.</span>');
            box.innerHTML = parts.join('<span style="opacity:.35">·</span> ');
        }

        for (const id of ['firm-select', 'account-phase', 'account-start']) {
            const el = document.getElementById(id);
            if (el) el.addEventListener('input', describeFirmRules);
        }

        // ---- firms: the rules, and the only place a target exists ----------
        const pct = (v) => v === null || v === undefined
            ? '<span class="unset">—</span>' : `${Number(v)}%`;

        /* ONE PHASE, BOTH ITS LINES. What you have to make and what ends it,
           in the one cell, so the three phases can be compared down the
           column instead of across the table. */
        const phaseCell = (gain, fail, note) => '<td class="num">'
            + (gain == null ? '<span class="unset">—</span>'
                            : `<span class="good">+${Number(gain)}%</span>`)
            + (fail == null ? ''
               : `<div class="hint${note ? ' warn' : ''}"`
                 + (note ? ` title="${escapeHtml(note)}"` : '')
                 + `><span class="bad">-${Number(fail)}%</span>`
                 + (note ? ' ↳' : '') + '</div>')
            + '</td>';

        function renderFirms() {
            const body = document.getElementById('firm-tbody');
            const empty = document.getElementById('firm-empty');
            if (!body) return;
            empty.style.display = firmsCache.length ? 'none' : '';
            body.innerHTML = firmsCache.map(f => `<tr>
                <td><code>${f.firm_id}</code></td>
                <td>${f.label || ''}</td>
                <td class="num">${money(f.eval_start_balance)}</td>
                ${phaseCell(f.eval_p1_target_pct, f.eval_fail_pct)}
                ${phaseCell(f.eval_p2_target_pct,
                            f.eval2_fail_pct == null ? f.eval_fail_pct
                                                     : f.eval2_fail_pct,
                            f.eval2_fail_pct == null
                                ? 'no phase 2 line of its own — this firm '
                                  + 'holds phase 2 to the phase 1 line' : '')}
                <td class="num">${money(f.funded_start_balance)}</td>
                ${phaseCell(f.funded_lock_pct, f.funded_fail_pct)}
                <td class="num">${pct(f.funded_profit_split_pct)}</td>
                <td class="num" title="${f.daily_loss_pct == null
                        ? 'No daily loss limit on file — the routing guard cannot run for accounts under this firm.'
                        : 'The day rolls at ' + (f.daily_reset_hour_utc
                            ? String(f.daily_reset_hour_utc).padStart(2, '0') + ':00 UTC'
                            : 'midnight UTC') + '.'}">${f.daily_loss_pct == null
                    ? '<span class="unset">—</span>'
                    : `-${f.daily_loss_pct}%<div class="hint">@ ${f.daily_reset_hour_utc
                          ? String(f.daily_reset_hour_utc).padStart(2, '0') + ':00Z' : '00:00Z'}</div>`}</td>
                <td class="num">${f.min_trading_days == null
                    ? '<span class="unset">—</span>' : f.min_trading_days}</td>
                <td class="num">${money(f.eval_fee)}</td>
                <td class="num">${f.accounts || 0}</td>
                <td class="row-actions">
                    <button class="act" data-firm-act="edit" data-id="${f.firm_id}"
                            title="Edit its rules — every account held to it recomputes against the new numbers">✎</button>
                    <span class="act-sep"></span>
                    <button class="act danger" data-firm-act="delete" data-id="${f.firm_id}"
                            title="Delete it — refused while any account or cash movement still reads its numbers">🗑</button>
                </td></tr>`).join('');
        }

        // Add and edit are one dialog because they ask for the identical
        // numbers. `firm_id` is the exception: it is what every account points
        // at, so on an edit it is shown and locked rather than offered.
        function openFirm(firmId) {
            const form = document.getElementById('form-firm');
            const existing = firmId ? firmsCache.find(f => f.firm_id === firmId) : null;
            form.reset();
            for (const [name, value] of Object.entries(existing || {})) {
                const field = form.elements[name];
                if (field && value !== null && value !== undefined) field.value = value;
            }
            const idField = document.getElementById('firm-id');
            idField.readOnly = !!existing;
            idField.style.opacity = existing ? '.6' : '';
            document.getElementById('firm-title').textContent =
                existing ? `🏛 ${existing.label || existing.firm_id}` : '🏛 Add a firm';
            document.getElementById('firm-submit').textContent =
                existing ? 'Save rules' : 'Add firm';
            document.getElementById('firm-foot-hint').textContent = existing
                ? `${existing.accounts || 0} account(s) are measured against this.`
                : 'You buy accounts against a firm — this is where its target lives.';
            form.dataset.editing = existing ? existing.firm_id : '';
            const ferr = document.getElementById('firm-error');
            ferr.hidden = true;
            ferr.textContent = '';
            /* **THE SHAPE COMES FROM THE ROW WHEN EDITING**, and 0 is how a
               one-step firm is stored -- an evaluation you can clear without
               making a dollar is not an evaluation. Same test the server
               makes, so the form and the ladder cannot disagree. */
            // No line type on file: show what `hedger.dd_kind` will read --
            // the old flag, where "trailing" with no kind means intraday.
            for (const k of ['eval1_dd_kind', 'eval2_dd_kind', 'funded_dd_kind']) {
                if (existing && !existing[k]) form.elements[k].value =
                    (k === 'eval2_dd_kind' && existing.eval1_dd_kind) ? existing.eval1_dd_kind
                    : Number(existing.drawdown_is_trailing) ? 'intraday' : 'static';
            }
            document.getElementById('firm-steps').value =
                (existing && !Number(existing.eval_p2_target_pct)) ? '1' : '2';
            applyFirmSteps();
            openModal('dlg-firm');
        }

        /* What the firm was being added FOR, when it was not for itself. */
        let afterFirm = null;
        dlg('dlg-firm').addEventListener('close', () => {
            // Cancelled: the errand is over. (A save clears it after this.)
            setTimeout(() => { afterFirm = null; }, 0);
        });
        document.getElementById('btn-add-firm').onclick = () => openFirm(null);

        document.getElementById('firm-tbody').addEventListener('click', async (event) => {
            const button = event.target.closest('button[data-firm-act]');
            if (!button) return;
            const id = button.dataset.id;
            if (button.dataset.firmAct === 'edit') { openFirm(id); return; }

            const firm = firmsCache.find(f => f.firm_id === id) || {};
            // The refusal that matters is the server's, not this one -- it counts
            // cash movements too. This only stops the obvious case reaching it.
            if (firm.accounts) {
                toast(`${id} still has ${firm.accounts} account(s) reading its target `
                      + 'and fail line. Close or delete them first.', 'bad');
                return;
            }
            if (!await yes(`Delete the firm "${id}"? Nothing has been bought against `
                         + 'it, so nothing loses its rules.')) return;
            const result = await post(`/control/firms/${id}/delete`, {});
            if (result) { toast(`firm ${id} deleted`, 'good'); refreshFleet(true); }
        });

        // The terminals panel's buttons and its three dialogs. Wired here,
        // beside the other forms, and at top level like them -- the script is
        // loaded at the end of the body, so the elements exist.
        wireTerminals();

        /* Show only the fields the chosen shape has. A 1-step firm has no
           phase 2, so its two boxes are not merely optional -- they are not
           part of that firm, and leaving them on screen invites a number
           that would turn the ladder back into two stages. */
        function applyFirmSteps() {
            const one = document.getElementById('firm-steps').value === '1';
            document.querySelectorAll('#form-firm .two-step-only')
                .forEach(el => { el.hidden = one; });
            const p2 = document.querySelector('#form-firm [name="eval_p2_target_pct"]');
            const p2f = document.querySelector('#form-firm [name="eval2_fail_pct"]');
            // A hidden input must not keep a value: the server reads a
            // non-zero phase-2 target as "there IS a second evaluation",
            // so a number typed before switching to 1-step would quietly
            // rebuild the stage the operator just removed.
            if (one) { if (p2) p2.value = ''; if (p2f) p2f.value = ''; }
        }
        document.getElementById('firm-steps')
            .addEventListener('change', applyFirmSteps);

        document.getElementById('form-firm').addEventListener('submit', async (event) => {
            event.preventDefault();
            const form = event.target;
            const body = {};
            for (const [name, value] of new FormData(form).entries()) {
                if (value === '') continue;          // "the firm has no such rule"
                body[name] = name === 'firm_id' || name === 'label'
                    || name.endsWith('_dd_kind') || name === 'consistency_basis'
                    ? value : Number(value);
            }
            const editing = form.dataset.editing;
            const result = editing
                ? await post(`/control/firms/${editing}`, body)
                : await post('/control/firms', body);
            const err = document.getElementById('firm-error');
            if (result) {
                err.hidden = true;
                err.textContent = '';
                toast(editing ? `${editing} updated` : `firm ${result.firm_id} added`, 'good');
                closeModal('dlg-firm');
                refreshFleet(true);
                const next = afterFirm;
                afterFirm = null;
                if (next && !editing) next();
                return;
            }
            /* **THE DIALOG STAYS OPEN ON FAILURE, AND NOW SAYS WHY.** It
               always stayed open -- the close is inside the success branch
               -- which is right: closing would throw away everything that
               was typed. What it did not do was explain itself, so a
               failed add looked like a form that had simply stopped
               working, and the toast carrying the reason was gone before
               anyone looked for it. */
            err.textContent = lastPostError || 'the firm was not saved';
            err.hidden = false;
        });

        async function renderPickers() {
            const [firms, nodes] = await Promise.all([
                getJSON('/control/firms'), getJSON('/control/nodes')]);

            // The cache is refreshed unconditionally -- the firms TABLE has no
            // cursor in it to lose, and the dialog above it works off this list.
            firmsCache = firms.firms || [];
            if (!isOpen('dlg-firm')) renderFirms();

            // Rebuilding a <select> throws away the option under the cursor, so
            // neither of these is touched while the dialog holding it is open.
            if (!isOpen('dlg-account')) {
                const firmSelect = document.getElementById('firm-select');
                const list = firmsCache;
                const firmOptions = list.map(f =>
                    `<option value="${f.firm_id}">${f.label || f.firm_id}</option>`).join('');
                if (firmSelect.innerHTML !== firmOptions) firmSelect.innerHTML = firmOptions;
                describeFirmRules();
            }

            // Slaves only. `fleet.bind_node` refuses a master — it is the signal
            // source and holds no seat — so listing one here offers a choice
            // whose only outcome is a refusal.
            if (!isOpen('dlg-bind')) {
                const nodeSelect = document.getElementById('node-select');
                const slaves = (nodes.nodes || []).filter(n => n.role === 'slave');
                const nodeOptions = slaves
                    .map(n => `<option value="${n.node_id}">${n.node_id} (${n.status})`
                              + `${n.account_id ? ' → account ' + n.account_id : ' — unbound'}</option>`).join('')
                    || '<option value="" disabled>no slave terminal has synced yet</option>';
                if (nodeSelect.innerHTML !== nodeOptions) nodeSelect.innerHTML = nodeOptions;

                /* **A TERMINAL THAT IS GONE HAS TO BE REMOVABLE FROM HERE.**
                   Every id an EA ever sent leaves a row, so a renamed
                   terminal or a replaced account leaves a dead slave behind
                   for ever -- and the ✕ existed only on the MASTER panel, so
                   the fleet's own list could not be tidied at all. Offered on
                   a node that is not online and holds no account: a live one
                   re-registers on its next sync, and a bound one is a
                   decision, not housekeeping. */
                const dead = slaves.filter(n => n.status !== 'online' && !n.account_id);
                const box = document.getElementById('bind-stale');
                if (box) box.innerHTML = dead.length
                    ? '<p class="hint">Terminals that have stopped reporting and '
                      + 'hold no account:</p>' + dead.map(n =>
                        `<button type="button" class="linkbtn" data-forget="${escapeHtml(n.node_id)}"
                                 title="Forget ${escapeHtml(n.node_id)} — its trades and telemetry stay"
                        >✕ ${escapeHtml(n.node_id)}</button>`).join(' ')
                    : '';
            }
        }

        // ---- rehearsal ----------------------------------------------------
        const rehearseOut = document.getElementById('rehearse-out');

        async function rehearse(body) {
            const form = new FormData(document.getElementById('form-rehearse'));
            rehearseOut.textContent = 'running…';
            const result = await post('/control/rehearse', {
                win_pct: Number(form.get('win_pct')),
                loss_pct: Number(form.get('loss_pct')),
                win_rate: Number(form.get('win_rate')),
                ...body,
            });
            if (!result) { rehearseOut.textContent = ''; return; }

            if (result.cleared) {
                const reset = result.cleared.reset;
                rehearseOut.textContent =
                    `cleared ${result.cleared.signals} signal(s), `
                    + `${result.cleared.executions} execution(s), `
                    + `${result.cleared.payouts} payout(s).`
                    + (reset ? `
reset ${reset.accounts} account(s) to eval1 and `
                               + `re-seated ${reset.reseated.length}.` : '')
                    + ' Real history untouched.';
            } else if (result.trades !== undefined) {
                const lines = result.events.map(e =>
                    `seq ${String(e.seq).padStart(4)}  account ${e.account_id}  `
                    + `${Math.round(e.before).toLocaleString()} → `
                    + `${Math.round(e.after).toLocaleString()}  ${e.event}`);
                rehearseOut.textContent =
                    `${result.trades} trade(s), ${result.taken} account-trade(s) taken\n`
                    + (lines.join('\n') || 'nothing passed or blew up — try more trades, '
                                         + 'or a bigger win %');
            } else {
                // A single trade: the interesting part is the VERDICT tally --
                // who was on duty, who was resting, who is still on the ladder.
                const tally = Object.entries(result.tally || {})
                    .map(([reason, n]) => `  ${reason.padEnd(24)}${n}`).join('\n');
                const moves = (result.outcomes || []).map(o =>
                    `  account ${o.account_id}  ${Math.round(o.before).toLocaleString()} → `
                    + `${Math.round(o.after).toLocaleString()}`
                    + (o.event ? `  ${o.event}` : '')).join('\n');
                rehearseOut.textContent =
                    `seq ${result.seq}: ${result.pct > 0 ? '+' : ''}${result.pct}% to `
                    + `${result.took.length} account(s)\n${tally}\n${moves}`;
            }
            invalidate();
            refreshFleet(true);
        }

        document.getElementById('btn-win').onclick = () => {
            const form = new FormData(document.getElementById('form-rehearse'));
            rehearse({ win_pct: Number(form.get('win_pct')), loss_pct: null });
        };
        document.getElementById('btn-loss').onclick = () => {
            const form = new FormData(document.getElementById('form-rehearse'));
            rehearse({ win_pct: null, loss_pct: Number(form.get('loss_pct')) });
        };
        document.getElementById('btn-run').onclick = () => {
            const form = new FormData(document.getElementById('form-rehearse'));
            rehearse({ run: Number(form.get('run')) });
        };
        document.getElementById('btn-clear').onclick = async () => {
            if (await yes('Delete every rehearsal trade AND reset every account back to '
                        + 'eval1 at its starting balance? Real history is untouched — '
                        + 'to empty the record itself, use ↺ on the calendar.')) {
                rehearse({ clear: true });
            }
        };

        // ---- pipeline -----------------------------------------------------
        let calendarVersion = null;

        async function renderPipeline(force) {
            const policy = await getJSON('/control/policy');
            const summary = document.getElementById('policy-summary');
            if (policy.ok === false) {
                summary.style.display = '';
                summary.innerHTML = `<p class="hint">No fleet policy yet. Import the
                    simulator's own defaults so the live fleet runs the seat counts,
                    ladder rungs and duty cycles the model was measured at:</p>
                    <button class="btn" id="btn-policy-import">Import tradesync/config/defaults.yaml</button>`;
                document.getElementById('btn-policy-import').onclick = async () => {
                    if (await post('/control/policy/import', {})) {
                        toast('policy imported', 'good'); renderPipeline(true);
                    }
                };
                document.getElementById('policy-chips').innerHTML =
                    '<span class="chip">no fleet policy</span>';
            } else {
                // Nothing to say once a policy exists: the editable grid below
                // carries the same seats, rungs, duty cycle and offsets, and a
                // read-only copy of the numbers directly above the inputs that
                // set them is one of them going stale the moment you type.
                // The panel stays in the tree for the no-policy branch above,
                // which holds the only "import defaults" button there is.
                summary.style.display = 'none';
                summary.innerHTML = '';

                // What the chart in front of you was drawn under. Three levels
                // that agree collapse to one chip, because three identical rows
                // read as three different things.
                const levels = policy.levels || [];
                const shape = l => `<strong>${l.seats}</strong> seats · rung `
                    + `<strong>${l.stagger_trades}</strong> · `
                    + `<strong>${l.rotation_on_trades}</strong> on / `
                    + `<strong>${l.rotation_off_trades}</strong> off`;
                const uniform = levels.length > 1
                    && levels.every(l => shape(l) === shape(levels[0]));
                const deadInfo = policy.dead_seats || {};
                const dead = Number(deadInfo.count || 0);
                const deadTitle = dead
                    ? ['Held by an account that will not trade again:']
                        .concat((deadInfo.seats || []).map(d =>
                            `${d.seat} — ${d.label || ('account ' + d.account_id)}`
                            + ` (${d.reason})`))
                        .concat(['Close it to free the seat for the next graduate.'])
                        .join(String.fromCharCode(10))
                    : '';
                document.getElementById('policy-chips').innerHTML =
                    (uniform
                        ? `<span class="chip">every level · ${shape(levels[0])}</span>`
                        : levels.map(l => `<span class="chip">${l.phase} · ${shape(l)}</span>`).join(''))
                    + `<span class="chip"><strong>${policy.seated.length}</strong> seated</span>`
                    // **A HELD SEAT IS NOT THE SAME AS A USED SEAT.** The
                    // factory closes its own blown lineage and frees what it
                    // held; nothing does that on the ladder, so a funded seat
                    // can be occupied by an account the firm has already
                    // failed. "5 seated" then means four working accounts and
                    // a corpse, and the next graduate is refused a seat that
                    // is not really in use. Only shown when there is one.
                    + (dead > 0
                        ? `<span class="chip chip-bad" title="${escapeHtml(deadTitle)}"
                                 ><strong>${dead}</strong> dead-held</span>`
                        : '');

                // The editable grid. Rebuilt only when the shape changes, and
                // never while the dialog holding it is open, so typing into a
                // field is not wiped by the next 4s poll.
                const tbody = document.getElementById('policy-tbody');
                const stamp = JSON.stringify(policy.levels);
                if (!isOpen('dlg-policy') && (force || tbody.dataset.stamp !== stamp)) {
                    tbody.dataset.stamp = stamp;
                    // **ZERO SEATS IS A VALID ANSWER, AND IT MEANS SOMETHING.**
                    // The ladder is funded-only: the factory carries an account
                    // through eval1 and eval2 and hands it over at the first
                    // payout, so those bands are set to 0 rather than left
                    // standing empty. There is deliberately NO max -- 5 is the
                    // default, not a limit.
                    tbody.innerHTML = (policy.levels || []).map(l => `<tr${
                        Number(l.seats) > 0 ? '' : ' class="level-off"'}>
                        <td><strong>${l.phase}</strong>${Number(l.seats) > 0 ? ''
                            : ' <span class="off-tag">not on the ladder</span>'}</td>
                        <td><input class="pol" data-k="${l.phase}_seats" type="number"
                                   min="0" value="${l.seats}" style="width:5rem"></td>
                        <td><input class="pol" data-k="${l.phase}_stagger_trades" type="number"
                                   min="0" value="${l.stagger_trades}" style="width:5rem"></td>
                        <td><input class="pol" data-k="${l.phase}_rotation_on_trades" type="number"
                                   min="${Number(l.seats) > 0 ? 1 : 0}"
                                   value="${l.rotation_on_trades}" style="width:5rem"></td>
                        <td><input class="pol" data-k="${l.phase}_rotation_off_trades" type="number"
                                   min="0" value="${l.rotation_off_trades}" style="width:5rem"></td>
                        <td class="hint">[${l.offsets.join(', ')}]</td></tr>`).join('');
                }
                if (!isOpen('dlg-policy')) {
                    // Only while it is closed: re-seeding a field under the
                    // cursor throws away what is being typed into it.
                    const seed = (id, value) => {
                        const field = document.getElementById(id);
                        if (field) field.value = value;
                    };
                    seed('policy-buffer', policy.target_buffer_pct ?? 0.2);
                    seed('policy-daily-buffer', policy.daily_buffer_pct ?? 0.2);
                    seed('policy-fail-buffer', policy.fail_buffer_pct ?? 0.2);
                    seed('policy-daily-proximity', (policy.risk || {}).daily_proximity_pct ?? 20);
                }
                document.getElementById('policy-note').textContent =
                    `policy ${policy.policy_id} · from ${policy.imported_from || 'hand-set'}`;

                document.getElementById('policy-seated').textContent =
                    `${policy.seated.length} account(s) seated`
                    + (dead ? ` · ${dead} held by a finished account` : '');
            }

            // Ask for the width we actually have. 1100 was hard-coded, so a
            // phone got a 1100px chart inside a 360px screen: `readable_window`
            // chose a window for a canvas that was never going to be that wide.
            const calWidth = Math.max(360, Math.min(1100,
                (document.getElementById('calendar').clientWidth || 1100)));
            const chart = await getJSON('/live/calendar?width=' + Math.round(calWidth));
            const note = document.getElementById('calendar-note');
            if (chart.unavailable || !chart.spec) {
                document.getElementById('calendar').innerHTML = '';
                document.getElementById('ghost-key').hidden = true;
                note.textContent = 'Nothing to draw yet: ' + (chart.unavailable
                    || 'no accounts have been seated, so there are no seats to show.');
                return;
            }
            if (typeof vegaEmbed === 'undefined') {
                note.textContent = 'The chart library did not load — this page fetches Vega '
                    + 'from a CDN, so the browser needs outbound internet.';
                return;
            }
            await vegaEmbed('#calendar', chart.spec,
                            { actions: false, renderer: 'canvas',
                              tooltip: chartTooltip('#calendar') });
            const s = chart.summary || {};
            note.textContent = `${s.steps} signal(s) · ${s.cells} cell(s) · `
                + `showing trades ${s.window ? s.window[0] + '–' + s.window[1] : '—'}`
                // **A FUNNEL NEEDS SOMETHING TO FLOW BETWEEN.** With the
                // ladder funded-only there is one live band, so "the funnel
                // does not balance" compares a level's intake against levels
                // that no longer exist -- it was on screen permanently, which
                // is how a real warning gets ignored.
                + (s.conserved === false && liveBands(s) > 1
                    ? ' · ⚠ the funnel does not balance' : '');
            renderGhostKey(s.forecast);
        }

        const liveBands = (s) =>
            Object.values((s && s.seats) || {}).filter(n => Number(n) > 0).length;

        // The ghost column's caption. Two jobs: name the column (a grey box on
        // a calendar of green and red needs saying), and put the ONE number
        // worth reading next to it -- how many of the fleet the next signal
        // actually reaches.
        //
        // The amber path is the point of the whole feature. "3 of 5 will copy"
        // is healthy when one is resting and one has not reached its rung, and
        // an emergency when two terminals are dead; both read identically as a
        // count. `summary.forecast.faults` is the server's split of those two,
        // already worded -- this only decides where to put it.
        function renderGhostKey(f) {
            const key = document.getElementById('ghost-key');
            const out = document.getElementById('ghost-key-note');
            if (!f) { key.hidden = true; return; }
            key.hidden = false;

            const faults = f.faults || [];
            const words = faults.map(x => `${x.count}× ${x.label}`);
            out.className = 'ghost-key-note' + (faults.length || f.halted ? ' warn' : '');
            out.textContent = `signal ${f.seq}: ${f.copy} of ${f.seated} will copy`
                + (f.halted ? ' · ⚠ the fleet is HALTED'
                            : (words.length ? ' · ⚠ ' + words.join(', ') : ''));
        }

        document.getElementById('form-policy').addEventListener('submit', async (event) => {
            event.preventDefault();
            const settings = {};
            document.querySelectorAll('#policy-tbody input.pol').forEach(input => {
                settings[input.dataset.k] = Number(input.value);
            });
            // Not in the grid: it is one number for the whole fleet, not one
            // per level. Sent only when it has a value, so a blank field means
            // "leave it as it is" rather than "set it to zero" -- and zero is a
            // real setting here that turns the trim off.
            [['policy-buffer', 'target_buffer_pct'],
             ['policy-daily-buffer', 'daily_buffer_pct'],
             ['policy-fail-buffer', 'fail_buffer_pct'],
             ['policy-daily-proximity', 'daily_proximity_pct']].forEach(([id, key]) => {
                const value = document.getElementById(id).value;
                if (value !== '') settings[key] = Number(value);
            });
            const result = await post('/control/policy', {
                settings, reseat: document.getElementById('policy-reseat').checked });
            if (!result) return;
            const moved = (result.reseated || []).map(r =>
                `account ${r.account_id} → ${r.phase} seat ${seatName(r.seat)} at signal ${r.start_seq}`);
            toast(`policy ${result.policy_id} applied`
                  + (moved.length ? `; re-seated ${moved.length}` : ''), 'good');
            if (moved.length) console.log(moved.join('\n'));
            closeModal('dlg-policy');
            invalidate();
            renderPipeline(true);
        });

        // ---- the calendar's toolbar ---------------------------------------
        document.getElementById('btn-policy-open').onclick = () => {
            // Force a rebuild first: the grid is not redrawn while the dialog is
            // open, so it has to be current at the moment it opens.
            renderPipeline(true).catch(() => {}).then(() => openModal('dlg-policy'));
        };
        document.getElementById('btn-rehearse-open').onclick = () => {
            document.getElementById('rehearse-out').textContent = '';
            openModal('dlg-rehearse');
        };
        document.getElementById('btn-reset-open').onclick = () => {
            document.getElementById('reset-confirm').value = '';
            document.getElementById('reset-reseat').checked = false;
            renderResetPreview();
            openModal('dlg-reset');
        };

        // ---- the full reset -------------------------------------------------
        // Surfaced here because the calendar IS the ladder: this is the button
        // that empties every column on it.
        function resetOptions() {
            return {
                keep_cash: document.getElementById('reset-keep-cash').checked,
                wipe_accounts: document.getElementById('reset-wipe-accounts').checked,
                reseat: document.getElementById('reset-reseat').checked,
            };
        }

        async function renderResetPreview() {
            const options = resetOptions();
            const preview = document.getElementById('reset-preview');
            preview.innerHTML = '<span class="hint">reading the record…</span>';
            const plan = await getJSON(`/control/reset?keep_cash=${options.keep_cash}`
                                       + `&wipe_accounts=${options.wipe_accounts}`);
            const row = (entry) => `<tr><td>${entry.table}</td>
                <td class="num">${entry.rows.toLocaleString()}</td>
                <td>${entry.action}</td><td class="hint">${entry.why}</td></tr>`;
            const going = (plan.clears || []).filter(c => c.rows);
            // The money gets its own line, in dollars. It was only ever a row
            // count in a table called `cash_flow`, six rows down a list where
            // the line above it said 25,687 -- so the one entry that is real
            // money read as the smallest thing on screen, and went.
            const cash = plan.money || {};
            const spent = (cash.fees_paid || 0) + (cash.received || 0);
            const moneyLine = !spent ? '' : (cash.kept
                ? `<p class="hint keep" style="margin-bottom:.5rem;">The cash ledger is
                       <strong>kept</strong> — $${num(cash.fees_paid, 2)} of fees and
                       $${num(cash.received, 2)} received stay on the books.</p>`
                : `<p class="hint bad" style="margin-bottom:.5rem;">⚠ This also erases
                       <strong>$${num(cash.fees_paid, 2)}</strong> of fees paid and
                       <strong>$${num(cash.received, 2)}</strong> received. That money moved
                       in the real world and this button cannot move it back.</p>`);
            preview.innerHTML = `
                ${moneyLine}
                <p class="hint" style="margin-bottom:.5rem;">
                    <strong>${(plan.rows_affected || 0).toLocaleString()}</strong> row(s) go across
                    ${going.length} table(s); ${(plan.keeps || []).length} table(s) are untouched.
                </p>
                <div class="table-scroll"><table class="data-table">
                    <thead><tr><th>table</th><th class="num">rows</th><th>action</th><th>what it is</th></tr></thead>
                    <tbody>${going.map(row).join('')
                        || '<tr><td colspan="4" class="hint">nothing to clear — the record is already empty</td></tr>'}
                    </tbody></table></div>
                <p class="hint keep" style="margin-top:.5rem;">kept: ${
                    (plan.keeps || []).map(k => k.table).join(', ')}</p>`;
        }

        // The two options can contradict each other -- `cash_flow` and
        // `payout_request` both point at `prop_account`, so keeping the ledger
        // while deleting what it refers to is refused server-side. Say so here
        // rather than letting the submit come back with an error: keeping the
        // cash is now the default, so that refusal would otherwise be the first
        // thing anyone ticking "delete the accounts" sees.
        function syncResetOptions() {
            const wipe = document.getElementById('reset-wipe-accounts').checked;
            const cash = document.getElementById('reset-keep-cash');
            cash.disabled = wipe;
            // Nothing to seat once the accounts are gone. Disabled and cleared
            // rather than left ticked and silently ignored by the server.
            const seat = document.getElementById('reset-reseat');
            seat.disabled = wipe;
            if (wipe) seat.checked = false;
            document.getElementById('reset-reseat-why').textContent = wipe
                ? 'nothing to seat — the accounts themselves are being deleted'
                : 'in account order, so the ladder opens on the same staircase it did the '
                  + 'first time — leave this off to seat the fleet yourself from the fleet table';
            // Back to the safe default when the wipe is un-ticked, never left
            // silently cleared by an option that is no longer set.
            cash.checked = !wipe;
            document.getElementById('reset-keep-cash-why').textContent = wipe
                ? 'not available while the accounts are being deleted — their fees '
                  + 'and payouts point at rows that would no longer exist'
                : 'deposits and fees are money that moved in the real world — '
                  + 'a reset here cannot un-charge a card';
            renderResetPreview();
        }

        document.getElementById('reset-keep-cash').onchange = renderResetPreview;
        document.getElementById('reset-wipe-accounts').onchange = syncResetOptions;

        document.getElementById('form-reset').addEventListener('submit', async (event) => {
            event.preventDefault();
            const result = await post('/control/reset', {
                confirm: document.getElementById('reset-confirm').value,
                ...resetOptions(),
            });
            if (!result) return;          // the refusal is already on screen
            toast(`reset: ${result.rows_deleted.toLocaleString()} row(s) deleted, `
                  + (result.accounts_wiped
                      ? `${Object.keys(result.emptied).length} table(s) emptied, accounts deleted`
                      : `${result.accounts_reset} account(s) back at eval1, `
                        + (result.seated
                            ? `${result.reseated.length} re-seated`
                            : 'none seated — seat them from the fleet table'))
                  + (result.still_halted ? ' — the fleet is still halted' : ''), 'good');
            closeModal('dlg-reset');
            invalidate();
            refreshFleet(true);
        });

        /* THREE SCALARS DO NOT NEED THREE GLASS CARDS. They were a titled
           strip of full-height cards BELOW the chart -- 140px of page, for
           three numbers, under the only thing anybody opens this tab to see.
           They are chips in the chart's own panel head now, beside the
           settings the chart was drawn under, and the sentence each card
           carried is on the chip as a tooltip: worth keeping, on hover, once,
           rather than in 11px grey for ever. */
        const OVERLAP_WARN = 0.60, OVERLAP_BAD = 0.80;

        async function renderOverlap() {
            const stats = await getJSON('/control/overlap');
            const chip = (text, why, tone) =>
                `<span class="chip${tone ? ' ' + tone : ''}" title="${why}">${text}</span>`;
            const p = stats.avg_pairwise_overlap;
            const tone = (p === null || p === undefined) ? ''
                : (p >= OVERLAP_BAD ? 'bad' : (p >= OVERLAP_WARN ? 'warn' : ''));
            document.getElementById('overlap-chips').innerHTML =
                chip(`overlap <strong>${p === null || p === undefined ? '—' : p}</strong>`,
                     'The share of trades the average PAIR of accounts takes together — '
                     + 'the number this whole architecture exists to hold down. '
                     + `Amber from ${OVERLAP_WARN}, red from ${OVERLAP_BAD}: at 0.80 on five `
                     + 'accounts you have 2.0 independent ones, so half the fleet is decoration.',
                     tone)
                + chip(`<strong>${stats.effective_accounts ?? '—'}</strong> effective`,
                       'How many independent accounts you really have, after the overlap: '
                       + 'n / (1 + (n-1) × overlap).')
                + chip(`<strong>${stats.signals ?? 0}</strong> signals`,
                       'Master trades the fleet has decided on. Each is routed per account — '
                       + 'copy-all would measure about 23% overlap on this shape.');
        }

        // ---- trades history -------------------------------------------------
        // The page's own state: which trade is open in the modal, and where in
        // the record we are. Kept outside the render so a 4s poll does not shut
        // a modal the operator opened -- the same rule the dialogs follow.
        let historyOpenId = null;
        let historyOffset = 0;
        const HISTORY_PAGE = 25;

        // The last rendered page, by signal id. The modal needs the whole trade
        // object and the click only carries an id; caching it here also means
        // the poll can refresh an OPEN modal from the same data that redraws the
        // table, so the two can never show different numbers for one trade.
        const historyById = new Map();

        // Local time — see DISPLAY_TZ. These used to slice the raw UTC string.
        const when = (ts) => fmtWhen(ts) || '<span class="unset">—</span>';
        // Just the time. Inside one trade every timestamp is the same day, and
        // the date is in the modal header, so repeating it 20 times buys
        // nothing and costs the width that the numbers beside it need.
        const clock = (ts) => fmtClock(ts) || '<span class="unset">—</span>';
        // A price with its trailing zeros gone. `4376.46000` is five decimals
        // of which two carry information; the rest are noise repeated in every
        // cell of every card, and they are what makes the grid look like a
        // wall. Two decimals minimum, more only where the instrument uses them.
        const px = (v) => {
            if (v === null || v === undefined) return '<span class="unset">—</span>';
            const s = Number(v).toFixed(5).replace(/0+$/, '');
            return s.split('.')[1].length < 2 ? Number(v).toFixed(2) : s;
        };
        const num = (v, digits = 2) => v === null || v === undefined
            ? '<span class="unset">—</span>' : Number(v).toFixed(digits);
        const pnl = (v) => v === null || v === undefined
            ? '<span class="unset">—</span>'
            : `<span class="${v >= 0 ? 'pos' : 'neg'}">${v >= 0 ? '+' : '-'}$`
              + `${Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2,
                                                          maximumFractionDigits: 2 })}</span>`;
        // The router's vocabulary is its own and grows without asking this page.
        // Opening the underscores out is a rendering, not a translation table
        // that has to be kept in step.
        const why = (reason) => String(reason || '').replace(/_/g, ' ');

        /* Rebuilding a <select> throws away what is selected in it, so the
           options are only written when the SET changed, and the selection is
           put back. This runs on every poll. */
        function fillFilter(id, options, keepValue) {
            const el = document.getElementById(id);
            const markup = options.join('');
            if (el.innerHTML !== markup) {
                const chosen = keepValue === undefined ? el.value : keepValue;
                el.innerHTML = markup;
                el.value = chosen;
                if (el.selectedIndex < 0) el.selectedIndex = 0;
            }
        }

        async function renderHistory() {
            const account = document.getElementById('history-account').value;
            const symbol = document.getElementById('history-symbol').value;
            const status = document.getElementById('history-status').value;
            const query = new URLSearchParams({ limit: HISTORY_PAGE, offset: historyOffset });
            if (account) query.set('account_id', account);
            if (symbol) query.set('symbol', symbol);
            if (status) query.set('status', status);

            const view = await getJSON('/control/trades?' + query.toString());
            const stats = view.stats || {};

            /* **FIVE CARDS FOR THREE QUESTIONS, AND THE FIFTH WRAPPED.**
               Master trades / Copied / Filled are one fact counted at three
               stages -- a funnel -- and giving each a card the size of the
               P&L said they were three findings of equal weight. Win rate and
               Average R are one question too: was the trading any good. At
               five, the grid wrapped the last one onto a row of its own, so
               AVERAGE R sat alone under four others looking like a conclusion.

               Four now, and each one is a question rather than a number: how
               much got through, what it made, how it traded, and whether the
               edge is real. The figures inside a card share its width through
               `statRow`, which shrinks them to fit instead of wrapping -- the
               comparison is the point, and a figure that wraps away from its
               neighbours stops being comparable with them. */
            const card = (title, body, hint) => `<div class="glass-panel metric-card">
                <div class="metric-title">${title}</div>
                ${body}
                <div class="hint">${hint || ''}</div></div>`;
            // The one-figure card keeps the big type it always had: Net P&L is
            // the headline and the only thing here that should read as one.
            const lead = (value) => `<div class="metric-value"
                style="font-size:2rem">${value}</div>`;
            const settled = (stats.winners || 0) + (stats.losers || 0);
            const n = (v) => (v || 0).toLocaleString();
            const dash = '<span class="unset">—</span>';

            /* **THE DAY-COUNTERS ARE IN EVERY FIGURE ABOVE AND BELONG TO NONE
               OF THEM.** A firm will not pass a phase until the account has
               traded on N distinct days, so an evaluation sitting on its
               target still has to put something in the market -- done by
               turning `prop_account.risk_pct` down to 0.001, which sizes to
               the broker's minimum lot and buys the day for the spread. The
               server flags them (`DAY_COUNT_RISK_PCT`); the point of saying so
               here is that they are counted as trades, counted as losses and
               averaged into R, so a win rate of 22% over nine fills reads very
               differently once three of them were never trying to win. */
            const dayNote = stats.day_count
                ? `· <span class="day-note" title="Minimum-lot orders placed `
                  + `to tick off the firm&#39;s minimum trading days, not to make `
                  + `money. They are routed at 0.001% risk, so they fill for the `
                  + `spread and land in the record as ordinary losses — which `
                  + `is what drags the win rate and the average R below what the `
                  + `real trades did. Marked on the rows they belong to.">`
                  + `📅 ${n(stats.day_count)} day-counter`
                  + `${stats.day_count === 1 ? '' : 's'}`
                  + `${stats.day_count_pnl
                        ? ' ' + String(money(stats.day_count_pnl, 2))
                                .replace(/<[^>]*>/g, '') : ''}</span>`
                : '';

            document.getElementById('history-stats').innerHTML =
                // 1. HOW MUCH GOT THROUGH. One trade, counted at the three
                //    stages it can be lost at: the master placed it, the
                //    router sent it, a terminal filled it.
                card('Flow',
                     statRow(stat(view.total.toLocaleString(), 'master'),
                             stat(n(stats.copied), 'copied'),
                             stat(n(stats.executed), 'filled')),
                     `${n(stats.skipped)} sat out — resting, laddered or refused`
                     + (stats.still_open
                         ? ` · ${n(stats.still_open)} still open` : ''))

                // 2. WHAT IT MADE.
                // The share is against the STARTING balances of the accounts
                // that actually put capital at risk under this filter, not the
                // fleet's -- with one account selected the card is answering a
                // question about that account, and dividing by five would make
                // a -4% evaluation read as -0.8%.
                // THE HEADLINE IS THE RECONCILED FIGURE, so this card and the
                // Fleet Balance above it describe one fleet and agree to the
                // cent. What separates them is money that left an account
                // without leaving a trade row -- already measured and accepted
                // into recon_baseline -- and it is NAMED in the line below
                // rather than folded in silently, because a reader who does the
                // obvious subtraction and lands on an unexplained number learns
                // to distrust both figures. Falls back to the record figure
                // when there is no gap, and when a symbol or status filter
                // makes a whole-account baseline inapplicable.
                + card('Net P&L',
                       lead(withShare(pnl(stats.net_reconciled ?? stats.net_pnl),
                                      stats.net_reconciled_pct ?? stats.net_pct,
                                      2, true)),
                       `gross ${money(stats.gross_pnl, 2)} · commission `
                       + `${money(stats.commission, 2)} · swap ${money(stats.swap, 2)}`
                       + (stats.unrecorded
                           ? ` · unrecorded ${money(stats.unrecorded, 2)}` : '')
                       + (stats.capital_base
                           ? ` · of ${money(stats.capital_base)} at risk` : ''))

                // 3. HOW IT TRADED. The rate and the average belong together:
                //    neither decides anything alone.
                + card('Trade stats',
                       statRow(stat(settled
                                      ? Math.round(100 * (stats.winners || 0)
                                                   / settled) + '%'
                                      : dash, 'win rate'),
                               stat(stats.avg_r === null || stats.avg_r === undefined
                                      ? dash : Number(stats.avg_r).toFixed(2),
                                    'avg R')),
                       `${stats.winners || 0}W / ${stats.losers || 0}L closed `
                       + dayNote)

                // 4. IS THE EDGE REAL. **A WIN RATE DECIDES NOTHING ON ITS
                //    OWN** -- 22% is a working system when the winners are
                //    four times the losers and a dead one when they are not,
                //    and the page carried no figure that could tell those
                //    apart. This is the card that was missing rather than a
                //    fifth one restated: profit factor with the two averages
                //    it is built from, so the ratio can be checked against its
                //    own parts instead of being taken on trust.
                + card('Edge',
                       statRow(stat(stats.profit_factor === null
                                      || stats.profit_factor === undefined
                                      ? dash : Number(stats.profit_factor).toFixed(2),
                                    'profit factor',
                                    stats.profit_factor == null ? ''
                                      : (stats.profit_factor >= 1 ? 'pos' : 'neg')),
                               stat(stats.avg_win == null
                                      ? dash : plainMoney(stats.avg_win, 0), 'avg win'),
                               stat(stats.avg_loss == null
                                      ? dash : plainMoney(stats.avg_loss, 0), 'avg loss')),
                       stats.profit_factor == null
                           ? 'what the winners are worth against what the losers '
                             + 'cost — nothing has lost yet'
                           : 'above 1.00 the record is in profit'
                             + (stats.inferred
                                 ? ` · ⚠ ${stats.inferred} close(s) inferred, `
                                   + 'so commission and swap are missing from them'
                                 : ''));

            // An execution matching no signal is the failure this view exists to
            // make visible: on the calendar that account draws a SKIP on a trade
            // it actually took.
            document.getElementById('history-orphans').innerHTML = (view.orphans || []).length
                ? `<div class="alert-row warn" style="margin-bottom:1.25rem; display:block">
                     <div><span class="alert-kind">${view.orphans.length} execution(s) match no
                       master trade</span> — the copier opened a position it cannot attribute,
                       so that account draws a skip on a trade it took.</div>
                     <div class="hint" style="margin-top:.4rem">${view.orphans.map(o =>
                        `exec ${o.execution_id} · ${o.slave_id} · master #${o.master_ticket}`
                        + ` · ${o.symbol} ${o.side} · ${when(o.opened_at)}`).join('<br>')}</div>
                   </div>`
                : '';

            fillFilter('history-account',
                ['<option value="">every account</option>'].concat((view.accounts || []).map(a =>
                    `<option value="${a.account_id}">a${a.account_id} — `
                    + `${a.label || a.broker_login}</option>`)));
            fillFilter('history-symbol',
                ['<option value="">every symbol</option>'].concat((view.symbols || []).map(s =>
                    `<option value="${s}">${s}</option>`)));

            historyById.clear();
            (view.trades || []).forEach(t => historyById.set(t.signal_id, t));

            document.getElementById('history-tbody').innerHTML = (view.trades || []).length
                ? view.trades.map(tradeRow).join('')
                : `<tr><td colspan="15" class="hint" style="padding:1.2rem">
                     Nothing matches. The record starts at the master's first
                     trade — fire one from 🎲 on the Pipeline tab to see the shape
                     of this page.</td></tr>`;

            // A modal left open across a poll gets the fresh trade. If the row
            // has fallen off this page -- a filter changed, or it aged past the
            // page boundary -- the modal keeps what it last had rather than
            // blanking: the operator is reading it, and it is still true.
            if (historyOpenId !== null && historyById.has(historyOpenId))
                fillTradeModal(historyById.get(historyOpenId));

            const from = view.total ? historyOffset + 1 : 0;
            const to = Math.min(historyOffset + view.limit, view.total);
            document.getElementById('history-pager').innerHTML =
                `<button class="btn small" data-page="-1"${historyOffset ? '' : ' disabled'}>‹ newer</button>
                 <button class="btn small" data-page="1"${to >= view.total ? ' disabled' : ''}>older ›</button>
                 <span>showing ${from}–${to} of ${view.total.toLocaleString()},
                   newest first</span>`;
        }

        /* One master trade, one row. The detail no longer lives under it -- it
           opens into #dlg-trade -- so this tbody can be rewritten by the poll
           without any thought for what is unfolded inside it. */
        function tradeRow(trade) {
            const totals = trade.totals;
            const isOpen = historyOpenId === trade.signal_id;
            const state = trade.status === 'open'
                ? '<span class="pill open">open</span>'
                : `<span class="pill">${trade.status}</span>`;
            // A cancelled pending order never became a step. Saying so here is
            // what stops it reading as a trade the fleet somehow all skipped.
            const seq = trade.seq === null || trade.seq === undefined
                ? '<span class="unset" title="never filled, so it took no step and drew no cell">—</span>'
                : trade.seq;
            return `<tr class="trade-row${isOpen ? ' open' : ''}" data-signal="${trade.signal_id}"
                        title="Open this trade">
                    <td><span class="caret">⤢</span></td>
                    <td class="num">${seq}</td>
                    <td>${trade.master_ticket || '<span class="unset">—</span>'}</td>
                    <td>${when(trade.received_at)}</td>
                    <td><span class="symbol-badge">${trade.symbol}</span></td>
                    <td class="${trade.order_type % 2 ? 'type-sell' : 'type-buy'}">${trade.side}</td>
                    <td class="num">${px(trade.price)}${trade.stoplimit
                        ? `<span class="hint" title="The limit this stop places once it is touched — and the price the position actually opens at">→ ${px(trade.stoplimit)}</span>`
                        : ''}</td>
                    <td class="num">${px(trade.sl)}</td>
                    <td class="num">${px(trade.tp)}</td>
                    <td class="num">${num(trade.master_volume, 2)}${
                        trade.totals.day_count && trade.totals.day_count === trade.totals.copied
                          ? ' <span class="leg-flag day" title="A DAY-COUNTER. Every '
                            + 'account that copied this was routed at a risk too small '
                            + 'to be a position, so the terminal filled the broker&#39;s '
                            + 'minimum lot. It is here to put the account in the market '
                            + 'on one more calendar day \u2014 the firm will not pass a '
                            + 'phase without a minimum number of them \u2014 and its '
                            + 'result is the spread. Not evidence about the strategy.'
                            + '">\ud83d\udcc5</span>'
                          : ''}</td>
                    <td>${state}</td>
                    <td class="num">${totals.copied}</td>
                    <td class="num">${totals.skipped}</td>
                    <td class="num">${totals.executed}${totals.open
                        ? ` <span class="hint">(${totals.open} open)</span>` : ''}</td>
                    <!-- A TRADE'S RESULT IN DOLLARS SAYS NOTHING ABOUT ITS
                         SIZE. -$3,776 is a rout on one evaluation and a scratch
                         across five, and this column could not tell them apart.
                         The share is against the capital of the accounts that
                         actually took THIS trade, so a signal three accounts
                         copied is measured against three. -->
                    <td class="num">${totals.closed
                        ? withShare(pnl(totals.net_pnl), totals.net_pct, 2, true)
                        : (totals.open
                            ? `${withShare(pnl(totals.floating), totals.floating_pct, 2, true)}`
                              + ` <span class="hint">float</span>`
                            : '<span class="unset">—</span>')}</td>
                </tr>`;
        }

        function tradeDetail(trade) {
            /* THE SIGNAL BLOCK IS ONE QUIET LINE, not an eight-cell grid of
               large type. Of the eight fields it used to carry, two were
               verbatim repeats of the modal header (received, master lots),
               three never vary on a single-master fleet (signal id, origin,
               placed by) and one is empty on every row shipped so far (risk on
               the signal). That left two that earn their place -- what kind of
               order it was, and when entry stops being allowed -- so the block
               is now those two and the rest is gone. The header above already
               says what this trade IS. */
            const meta = [
                trade.kind,
                trade.expires_at ? `entry TTL ${clock(trade.expires_at)}` : '',
                trade.master_node ? `via ${trade.master_node}` : '',
                trade.risk_pct === null || trade.risk_pct === undefined
                    ? '' : `signal risk ${num(trade.risk_pct, 2)}%`,
            ].filter(Boolean).join('<span class="sep">·</span>');

            /* THE TIMELINE SHOWS WHAT CHANGED, not the full state each time.
               Every row repeated price/SL/TP/lots whether or not they had
               moved, so `place` and `open` printed identical numbers and a
               `modify` that touched only the stop hid that fact among three
               unchanged values. Carrying the running state forward means a row
               shows a number only when it is news -- which is what makes the
               `modify` line legible at a glance. `by` is dropped unless it is
               not the master this signal came from: on a one-master fleet it
               was the same five words on every row. */
            const LBL = { price: 'price', sl: 'SL', tp: 'TP', volume: 'lots' };
            const seen = {};
            const evs = trade.events || [];
            // The digest has to earn the fold: collapsed, it still says when
            // the trade ran and whether the master moved anything after
            // placing it, which is the question the log is usually opened for.
            const mods = evs.filter(e => String(e.kind).startsWith('modify')).length;
            /* **HOW LONG IT RAN, ON THE LINE THAT IS ALWAYS VISIBLE.** The
               digest gave the two clock times and left the reader to subtract
               them -- and holding period is half of what a result means:
               -$2.56 over four minutes and -$2.56 over four days are not the
               same event. It goes on the SUMMARY rather than inside the fold
               because the fold is shut by default and this is the question
               the log is usually opened for. */
            const ran = evs.length
                ? held(evs[0].at_ts, evs[evs.length - 1].at_ts) : null;
            const digest = evs.length
                ? `${clock(evs[0].at_ts)} → ${clock(evs[evs.length - 1].at_ts)}`
                  + (ran ? `<span class="sep"> · </span><b>${ran}</b>` : '')
                  + `<span class="sep"> · </span>${evs.length} actions`
                  + (mods ? `<span class="sep"> · </span>${mods} modification`
                            + `${mods === 1 ? '' : 's'}` : '')
                : '';
            const events = evs.length
                ? `<details class="master-log">
                     <summary>what the master did
                       <span class="digest">${digest}</span></summary>
                   <ul class="master-tl">${evs.map(e => {
                        const moved = ['price', 'sl', 'tp', 'volume'].map(k => {
                            const v = e[k];
                            if (v === null || v === undefined || v === 0) return '';
                            if (seen[k] !== undefined && Math.abs(seen[k] - v) < 1e-9) return '';
                            seen[k] = v;
                            return `<span class="k">${LBL[k]}</span><span class="v">${
                                k === 'volume' ? num(v, 2) : px(v)}</span>`;
                        }).join('');
                        const by = e.issued_by && e.issued_by !== trade.master_node
                            ? `<span class="k">by</span>${e.issued_by}` : '';
                        return `<li><span class="t">${clock(e.at_ts)}</span>
                            <span class="tl-act">${why(e.kind)}</span>${moved}${by}</li>`;
                     }).join('')}</ul></details>`
                : '';

            const legs = trade.legs || [];

            // ONE ACCOUNT WITH TWO FILLS ON ONE SIGNAL IS A DUPLICATE ENTRY,
            // and it is worth shouting about: it means the account took the
            // trader's single trade twice, at two prices, which corrupts both
            // the position size and the R the account is measured on. It went
            // unnoticed once already because the only place it showed was the
            // `copied` count quietly exceeding the number of seated accounts.
            //
            // It then cried wolf, which is the worse failure of the two. A
            // pending order pulled before it filled shares the master ticket
            // with the entry that really happened, so the record carried two
            // executions for one entry and this banner called it a duplicate.
            // Cancelled executions no longer join as legs (schema V14), so the
            // count below is fills again — and the banner means what it says.
            const fills = {};
            legs.forEach(l => {
                if (l.execution_id) fills[l.account_id] = (fills[l.account_id] || 0) + 1;
            });
            const dupes = Object.keys(fills).filter(k => fills[k] > 1);
            const banner = dupes.length
                ? `<div class="dupe-banner"><strong>⚠ Duplicate entry</strong>
                     <span class="sep">·</span>${dupes.map(a => 'a' + a).join(', ')}
                     opened this signal twice, so the size and the R are not
                     comparable with any other trade.</div>`
                : '';

            // Count ACCOUNTS, not legs. A leg is a decision joined to a fill, so
            // a duplicate entry adds a leg without adding an account -- and
            // "7 seated" on a five-account fleet is exactly the kind of quietly
            // wrong number that let the duplicate go unnoticed in the first place.
            const seated = new Set(legs.map(l => l.account_id)).size;
            const copied = legs.filter(l => l.decision === 'copy').length;
            const sat = legs.length - copied;
            // An order placed for this signal and pulled before it ever filled.
            // It is NOT a leg — it never entered the market, and counting it as
            // one is what drew a duplicate entry out of the EA correctly
            // chasing a limit the market walked away from. Said out loud all
            // the same, because the alternative to a wrong number is not no
            // number.
            const pulled = (trade.totals && trade.totals.pulled) || 0;
            const note = legs.length
                ? `${seated} account${seated === 1 ? '' : 's'} seated · ${copied} copied`
                  + `${sat ? ` · ${sat} sat out` : ''}`
                  + `${pulled ? ` · ${pulled} order${pulled === 1 ? '' : 's'} pulled unfilled` : ''}`
                : '';

            /* **WHY THIS TRADE IS 0.01 LOTS AND LOST $2.56.** Every copy of
               this signal was routed at a risk too small to be a position --
               the account is ticking off the firm's minimum trading days, not
               trading. Without saying so the row reads as the strategy losing
               money, which is the one conclusion it cannot support: nothing
               here was trying to win. Said as a band rather than as a per-leg
               mark when it applies to the WHOLE trade, because then it is the
               headline and the result underneath it is a footnote. */
            const dayLegs = legs.filter(l => l.day_count).length;
            const dayBand = dayLegs && dayLegs === copied
                ? `<div class="day-banner"><strong>\ud83d\udcc5 A day-counter</strong>
                     <span class="sep">·</span>routed at
                     ${num(legs.find(l => l.day_count).computed_risk_pct, 3)}% risk, which
                     can only buy the broker's minimum lot. This trade exists to put
                     the account in the market on one more calendar day — the firm
                     will not pass a phase without them — so its result is the
                     spread, and it is not evidence about the strategy either way.</div>`
                : '';

            return `<div class="detail-wrap">
                <div class="trade-meta">${meta}</div>${events}
                <div class="detail-head">the fleet's answer
                    <span class="head-note">${note}</span></div>
                ${dayBand}${banner}
                ${legs.length
                    ? `<div class="table-scroll"><table class="data-table fleet-table">
                        <!-- **FOURTEEN COLUMNS READ AS ONE WALL**, which is
                             what made this table hard to scan however well
                             each cell was formatted: seat and fill and closed
                             are three different kinds of fact and nothing said
                             so. The group row names the four questions the
                             columns answer, so the eye lands in a region
                             before it lands on a cell -- the same device the
                             sub-table group row already used.
                             NOTE: no backticks in here. An HTML comment inside
                             a template literal is still inside the string, so
                             one would end it and blank the whole page. -->
                        <thead>
                        <tr class="group">
                          <th colspan="5">who, and what it was told</th>
                          <th colspan="4">the position</th>
                          <th colspan="3">the clock</th>
                          <th colspan="2">the outcome</th>
                        </tr>
                        <tr>
                          <th class="lead">account</th><th>terminal</th><th>seat</th>
                          <th>verdict</th><th>why</th>
                          <th class="num">lots</th><th class="num">fill</th>
                          <th class="num">SL</th><th class="num">TP</th>
                          <th>opened</th><th>closed</th><th>held</th>
                          <th class="num">result</th><th class="num">R</th>
                        </tr></thead>
                        <tbody>${legs.map(l =>
                          legRow(l, fills[l.account_id] > 1)).join('')}</tbody>
                       </table></div>`
                    : `<div class="leg-note">No account was seated when this signal
                         arrived, so the router had nobody to route it to.</div>`}
            </div>`;
        }

        // One leg, one row. Thirteen columns, and a leg that never opened
        // collapses to a single spanning cell rather than eight empty ones --
        // which is what made the old seventeen-column version unreadable.
        function legRow(leg, isDupe) {
            // A decision nobody collected did not happen, however confidently it
            // was recorded -- so `copy` says whether the terminal picked it up.
            // A fill proves collection on its own, which is why the warning is
            // only raised when there is no execution to prove it: otherwise
            // every leg of a rehearsal, which fabricates the fill directly,
            // wears a fault it does not have.
            const uncollected = !leg.delivered_at && !leg.execution_id;
            const verdict = leg.decision === 'copy'
                ? `<span class="pill copy" title="${leg.delivered_at
                      ? 'collected by the terminal at ' + when(leg.delivered_at)
                      : 'no terminal has collected this instruction'}"
                   >copy${uncollected ? ' ⚠' : ''}</span>`
                : '<span class="pill skip">skip</span>';

            // The ticket and what 1R was worth live in the title. They are
            // reference numbers you look up once, not values you scan a column
            // of, and two more columns is what turns a table into a wall.
            const ticket = leg.slave_ticket
                ? `slave ticket #${leg.slave_ticket}` : 'not opened';
            const worth = leg.risk_amount
                ? ` — 1R was ${String(money(leg.risk_amount, 0)).replace(/<[^>]*>/g, '')}` : '';

            // THIS account was sent a different take profit from the master's,
            // because it is close enough to its profit target that the rest of
            // the trade is worth nothing to it -- the balance resets when it
            // promotes, so every dollar past the line is deleted while the
            // trade can still turn and cost the pass. Worth one mark: it is the
            // one place the fleet deliberately stops copying the trader.
            const trim = leg.tp_override
                ? ` <span class="leg-flag" title="Take profit trimmed to ${
                      num(leg.tp_override, 5)} — this account is within reach of its `
                  + `profit target, and everything it wins past the line is erased when `
                  + `it promotes. The master's own TP still stands on every funded `
                  + `account.">TP✂</span>` : '';

            /* **NOT A FAULT, WHICH IS WHY IT IS NOT RED.** `.leg-flag` is the
               red chip that means something went wrong; a day-counter is the
               operator doing exactly what they meant to. It needs a mark all
               the same -- it is the whole explanation for a 0.01-lot position
               that lost the spread -- so it gets the same chip shape in a
               neutral colour, which is the house rule for "deliberate but
               worth knowing" (see the UNSEATED badge on the fleet table). */
            const dayFlag = leg.day_count
                ? ` <span class="leg-flag day" title="A DAY-COUNTER. Routed at ${
                      num(leg.computed_risk_pct, 3)}% risk — far too small to be a `
                  + `position, so the terminal fills the broker's minimum lot. The `
                  + `firm will not pass a phase until the account has traded on a `
                  + `minimum number of distinct days, and this is how one of those `
                  + `days is bought. Its result is the spread and it is not evidence `
                  + `about the strategy.">\ud83d\udcc5 day</span>` : '';

            const head = `<td class="lead" title="${ticket}${worth}">
                    <span class="acct">a${leg.account_id}</span>
                    <span class="sub">${leg.label || leg.broker_login || ''}</span>
                    ${isDupe ? ' <span class="leg-flag" title="this account opened the same '
                             + 'signal more than once">2×</span>' : ''}</td>
                <td class="sub">${leg.node_id || '<span class="unset">—</span>'}</td>
                <td class="sub">${leg.phase || '—'}·${
                    leg.seat_index === null ? '—' : seatName(leg.seat_index)}</td>
                <td>${verdict}</td>
                <td class="sub" title="${leg.reason}">${why(leg.reason)}${trim}${dayFlag}</td>`;

            if (!leg.execution_id) {
                // Copied but never opened is a FAULT -- a terminal that was down,
                // or an order the broker refused -- and it must not read like a
                // resting account.
                const fault = leg.decision === 'copy';
                return `<tr class="${fault ? 'is-fault' : 'is-skip'}">${head}
                    <td colspan="9" class="sub">${fault
                        ? '<span class="neg">Routed, but nothing opened</span> — the terminal '
                          + 'was down, or the broker refused the order.'
                        : 'Did not copy this trade.'}</td></tr>`;
            }

            const fees = (leg.commission || 0) + (leg.swap || 0);
            // R AND THE PERCENT ANSWER DIFFERENT QUESTIONS, which is why this
            // row now carries both. R is the result against what was RISKED --
            // the trade's own quality. The percent is against the account's
            // starting balance, which is the base the firm's target and fail
            // line are measured from, so it is the one that says how much of
            // this evaluation the trade just spent.
            const ofBase = (amount) => leg.starting_balance
                ? (amount || 0) / leg.starting_balance * 100 : null;
            let cls, closed, heldFor, result, rmul;
            if (leg.closed_at) {
                cls = (leg.net_pnl || 0) >= 0 ? 'is-win' : 'is-loss';
                // GROSS AND FEES GO IN THE TITLE, and only when there are fees.
                // With no commission and no swap gross IS net, so a column for
                // it would repeat the number beside it on every row of every
                // trade shipped so far.
                const detail = why(leg.close_reason)
                    + (fees ? ` — gross ${String(pnl(leg.gross_pnl)).replace(/<[^>]*>/g, '')}`
                              + `, fees ${String(pnl(fees)).replace(/<[^>]*>/g, '')}` : '')
                    + (leg.close_source === 'inferred'
                        ? ' — inferred from telemetry; commission and swap unknown' : '');
                closed = `<td class="sub" title="${detail}">${clock(leg.closed_at)}${
                    leg.close_source === 'inferred' ? ' <span class="neg">~</span>' : ''}</td>`;
                /* OPEN TO CLOSE, on this LEG. Not the master's run: the slave
                   enters when its own order fills, which on a limit is
                   routinely seconds either side of the master and on a chased
                   entry is a different trade entirely. The column that answers
                   "how long was this account in the market" has to be measured
                   on the account. */
                heldFor = `<td class="sub hold">${held(leg.opened_at, leg.closed_at)
                    || '<span class="unset">—</span>'}</td>`;
                result = `<td class="num amt" title="${leg.starting_balance
                    ? 'against a ' + plainMoney(leg.starting_balance) + ' starting balance'
                    : 'this account has no starting balance on file'}">${
                    withShare(pnl(leg.net_pnl), ofBase(leg.net_pnl), 2, true)}</td>`;
                rmul = `<td class="num">${leg.r_multiple === null
                    ? '<span class="unset">—</span>'
                    : `<span class="rmul">${num(leg.r_multiple, 2)}</span>`}</td>`;
            } else {
                cls = 'is-open';
                closed = `<td class="sub">${leg.missing_since
                    ? `<span class="neg" title="last seen ${when(leg.last_seen_at)}">missing</span>`
                    : `<span class="pill open">open</span>`}</td>`;
                /* **AN OPEN POSITION HAS NO HOLDING PERIOD YET**, so this is
                   how long it has been open SO FAR and says so. Measured to
                   the last telemetry rather than to `Date.now()`: the number
                   would otherwise climb on every four-second poll of a
                   terminal that has gone quiet, which is the one case where a
                   moving figure is actively misleading. */
                heldFor = `<td class="sub hold">${
                    held(leg.opened_at, leg.last_seen_at)
                        ? `${held(leg.opened_at, leg.last_seen_at)} <span class="hint">so far</span>`
                        : '<span class="unset">—</span>'}</td>`;
                result = `<td class="num amt" title="floating, last seen ${
                    when(leg.last_seen_at)}">${
                    withShare(pnl(leg.last_profit), ofBase(leg.last_profit), 2, true)}</td>`;
                rmul = '<td class="num"><span class="unset">—</span></td>';
            }

            return `<tr class="${cls}${isDupe ? ' is-dupe' : ''}">${head}
                <td class="num">${num(leg.exec_volume, 2)}</td>
                <td class="num">${px(leg.exec_price)}</td>
                <td class="num">${px(leg.exec_sl)}</td>
                <td class="num">${px(leg.exec_tp)}</td>
                <td class="sub">${clock(leg.opened_at)}</td>
                ${closed}${heldFor}${result}${rmul}</tr>`;
        }

        // Title and subtitle carry the identity of the trade, so the body below
        // is purely the fleet's answer to it and never has to repeat itself.
        function fillTradeModal(trade) {
            const side = `<span class="${trade.order_type % 2 ? 'type-sell' : 'type-buy'}"
                          >${trade.side}</span>`;
            const state = trade.status === 'open'
                ? '<span class="pill open">open</span>'
                : `<span class="pill">${trade.status}</span>`;
            // BOTH numbers, when there are both. The table's P&L column shows
            // realised the moment anything has closed, which is the right call
            // for one narrow cell but hides the larger fact here: this trade
            // read as -$111 realised while four positions floated +$2,280.
            const t = trade.totals || {};
            const result = [
                t.closed ? `${pnl(t.net_pnl)} <span class="hint">realised</span>` : '',
                t.open ? `${pnl(t.floating)} <span class="hint">floating</span>` : '',
            ].filter(Boolean).join('<span class="sep">·</span>');

            document.getElementById('trade-modal-title').innerHTML =
                `<span class="symbol-badge">${trade.symbol}</span> ${side}
                 <span style="color:var(--text-muted); font-weight:400">@</span>
                 ${px(trade.price)}${trade.stoplimit
                    ? ` <span style="color:var(--text-muted); font-weight:400">→ limit</span> ${px(trade.stoplimit)}`
                    : ''}`;
            // HOW LONG IT RAN, beside what it made. The two belong
            // together: a result with no duration cannot be compared with any
            // other result. Measured master-side, from the signal arriving to
            // its last recorded action, so it describes the TRADE rather than
            // any one account's copy of it -- the per-leg figure is the
            // `held` column in the table below.
            const evs = trade.events || [];
            const ran = evs.length ? held(trade.received_at,
                                          evs[evs.length - 1].at_ts) : null;
            const dayAll = (trade.totals || {}).day_count
                && (trade.totals || {}).day_count === (trade.totals || {}).copied;
            document.getElementById('trade-modal-sub').innerHTML =
                `${state}${dayAll
                    ? '<span class="pill day" title="Every copy of this signal was '
                      + 'routed at a risk too small to be a position: it is here to '
                      + "tick off one of the firm's minimum trading days.\">"
                      + '\ud83d\udcc5 day-counter</span>'
                    : ''}<span class="sep">·</span>trade <b>${trade.seq ?? '—'}</b>
                 <span class="sep">·</span>ticket <b>${trade.master_ticket || '—'}</b>
                 <span class="sep">·</span><b>${num(trade.master_volume, 2)}</b> master lots
                 <span class="sep">·</span>${when(trade.received_at)}
                 ${ran ? `<span class="sep">·</span>held <b>${ran}</b>` : ''}
                 ${result ? `<span class="sep">·</span>${result}` : ''}`;
            document.getElementById('trade-modal-body').innerHTML = tradeDetail(trade);
        }

        function openTradeModal(id) {
            const trade = historyById.get(id);
            if (!trade) return;
            historyOpenId = id;
            fillTradeModal(trade);
            openModal('dlg-trade');
            document.querySelectorAll('.trade-row').forEach(r =>
                r.classList.toggle('open', Number(r.dataset.signal) === id));
        }

        document.getElementById('history-tbody').addEventListener('click', (event) => {
            const row = event.target.closest('.trade-row');
            if (row) openTradeModal(Number(row.dataset.signal));
        });

        // Closing is the dialog's own business -- ESC, the ✕ and the backdrop
        // all end up here -- so the row highlight is cleared on `close` rather
        // than by each of the three paths separately.
        dlg('dlg-trade').addEventListener('close', () => {
            historyOpenId = null;
            document.querySelectorAll('.trade-row.open')
                    .forEach(r => r.classList.remove('open'));
        });

        // A native <dialog> does not close on a backdrop click, and the backdrop
        // is not an element to listen on. Clicks on the dialog itself that land
        // outside the card are the backdrop, so that is what is tested.
        dlg('dlg-trade').addEventListener('click', (event) => {
            if (event.target === event.currentTarget) closeModal('dlg-trade');
        });

        document.getElementById('history-pager').addEventListener('click', (event) => {
            const step = event.target.dataset?.page;
            if (!step) return;
            historyOffset = Math.max(0, historyOffset + Number(step) * HISTORY_PAGE);
            renderHistory();
        });

        ['history-account', 'history-symbol', 'history-status'].forEach(id => {
            document.getElementById(id).onchange = () => { historyOffset = 0; renderHistory(); };
        });

        // ---- safety -------------------------------------------------------
        // ---- factory ------------------------------------------------------
        /* One fetch: every panel on this tab reads the same snapshot, and
           `factory.state` computes node status SERVER-SIDE -- `fleet.node_status`
           is the one definition of "online" and re-implementing the threshold
           here is how this table and the fleet's would drift apart. */
        let factoryCache = null;

        // The house tile, identical to the one `renderOverlap` and the history
        // stats use. An earlier version invented `.stat` classes that this
        // stylesheet has never had, so every tile rendered unstyled.
        /* **THE EXPLANATION LIVES BEHIND A BADGE, NOT UNDER THE NUMBER.**
           Every card carried two or three lines of prose, which is how a row
           of four figures became a wall of text and why the figures stopped
           standing out. The sentences are still worth having -- they say what
           a number means and what to do about it -- so they move to a hover.

           */
        /* **A TOOLTIP BUILT OUT OF `attr(data-tip)` CANNOT BE FORMATTED.**
           It was one colour, one weight and one run of text, so a list of
           seven facts read as a paragraph however it was punctuated. A real
           child element can be a two-column grid: the label dim on the left,
           the figure bright on the right, which is the shape every other
           table on this page already uses.

           Takes `[label, value]` pairs; a bare string spans both columns as a
           note. Values are escaped -- they come from `fNum`, which is plain
           text, and nothing here should ever be trusted to carry markup. */
        const info = (rows) => {
            const list = (Array.isArray(rows) ? rows : [rows]).filter(Boolean);
            if (!list.length) return '';
            const cells = list.map(r => Array.isArray(r)
                ? `<span class="k">${escapeHtml(String(r[0]))}</span>`
                  + `<span class="v${r[2] ? ' ' + r[2] : ''}">${escapeHtml(String(r[1]))}</span>`
                : `<span class="note">${escapeHtml(String(r))}</span>`).join('');
            return `<span class="card-info" tabindex="0">i<span class="card-tip">${cells}</span></span>`;
        };

        /* **EXPLANATIONS LIVE BEHIND THE (i), EVERYWHERE, FROM ONE RULE.**
           A sentence about a field is read once; standing under every field
           it made a form of ten numbers a wall of prose. So a long hint is
           moved, with its markup, into the badge beside the thing it explains
           -- on the page as it loads and on whatever a renderer adds.

           Left where it is: anything with an id (a status some code writes),
           anything you can press, a figure in a table, an empty state, and
           the dialogs whose prose IS the question being answered. */
        const HINTS = '.hint, .section-note, .spec-n';
        const HINT_KEEP = 'td, th, .panel-foot, .toast, .card-tip, '
            + '.card-tip-host, #dlg-ask, #dlg-reset, #dlg-resume, #dlg-confirm, '
            + '#dlg-delete, .step, .factory-steps, .gate, .alert-row';

        let hintsReady = false;         // the page as it loaded is done
        function tidyHint(el) {
            if (el.id || el.closest(HINT_KEEP) || el.style.color
                || el.querySelector('[id], button, input, select, a')) return;
            const words = el.textContent.trim().replace(/\s+/g, ' ');
            const inForm = !!el.closest('label, .check-block, .chan-field');
            if (words.length <= (inForm ? 24 : 32)) return;
            const tip = document.createElement('span');
            tip.className = 'card-info hint-info';
            // A dialog focuses the first thing it can, and that must be a field.
            tip.tabIndex = el.closest('dialog') ? -1 : 0;
            tip.setAttribute('aria-label', words);
            tip.textContent = 'i';
            const body = document.createElement('span');
            body.className = 'card-tip';
            const note = document.createElement('span');
            note.className = 'note';
            note.append(...el.childNodes);
            note.querySelectorAll('details').forEach(d => { d.open = true; });
            body.append(note);
            tip.append(body);

            const label = el.closest('label');
            // A paragraph a renderer wrote is what it has to SAY; only the
            // page's own prose is an explanation.
            if (hintsReady && el.matches('p, div.hint') && !label
                && !el.closest('.panel-head, .modal-head, .section-title, .metric-card')) {
                el.append(...note.childNodes);
                return;
            }
            const head = el.closest('.panel-head, .modal-head, .section-title');
            const card = el.closest('.metric-card');
            // One badge per heading: a second paragraph joins the first.
            const join = (to) => {
                const had = to.querySelector(':scope > .hint-info > .card-tip');
                if (had) had.append(note); else to.append(tip);
            };
            const foot = el.closest('.modal-foot');
            if (foot) {
                join(foot.closest('.modal').querySelector('.modal-title'));
            } else if (label) {
                // Beside the label's own words, which are a bare text node.
                const text = [...label.childNodes].find(n => n.nodeType === 3
                    && n.nodeValue.trim());
                if (text) {
                    const line = document.createElement('span');
                    line.className = 'label-line';
                    text.replaceWith(line);
                    line.append(text, tip);
                } else {
                    const named = label.querySelector('span, strong, b');
                    if (named && named !== el) named.append(tip);
                    else label.prepend(tip);
                }
                el.remove();
            } else if (el.classList.contains('spec-n')) {
                el.parentElement.querySelector('.spec-k').append(tip);
                el.remove();
            } else if (head && head !== el) {
                const title = head.querySelector('.panel-title, .modal-title');
                join(title || head);
                el.remove();
            } else if (card) {
                const title = card.querySelector('.metric-title');
                if (!title) return;
                title.append(tip);
                el.remove();
            } else {
                // A paragraph: onto the heading above it, or its dialog's.
                let up = el.previousElementSibling;
                while (up && !up.matches('.form-section, .section-title, .panel-head')) {
                    up = up.previousElementSibling;
                }
                const modal = el.closest('.modal');
                const to = (up && (up.querySelector('.panel-title') || up))
                    || (modal && modal.querySelector('.modal-title'));
                if (to) { join(to); el.remove(); }
                else { el.append(note); return; }
            }
        }
        function tidyHints(root) {
            if (root.matches && root.matches(HINTS)) tidyHint(root);
            else if (root.querySelectorAll) root.querySelectorAll(HINTS).forEach(tidyHint);
        }
        if (typeof MutationObserver === 'function') {
            new MutationObserver(list => list.forEach(m => m.addedNodes.forEach(n => {
                if (n.nodeType === 1 && n.isConnected) tidyHints(n);
            }))).observe(document.body, { childList: true, subtree: true });
        }
        tidyHints(document.body);
        hintsReady = true;

        /* **A CAPTION BELONGS UNDER ITS OWN NUMBER.** The figures were one
           flex row and the captions another, so "EQUITY" and "SINCE THE
           START" sat wherever the two rows happened to line up -- which, with
           numbers of different widths, is nowhere. Each figure carries its own
           caption now, as a column, and the two can no longer drift apart. */
        const stat = (value, caption, cls) =>
            `<span class="stat"><span class="stat-v${cls ? ' ' + cls : ''}">${value}</span>`
            + `<span class="stat-k">${caption}</span></span>`;
        /* Three figures need less room each than two do. The row says how
           many it carries so the CSS can size them, rather than every card
           being sized for the worst case one of them. */
        const statRow = (...parts) => {
            const kept = parts.filter(Boolean);
            return `<div class="stat-row${kept.length >= 3 ? ' stat-row-tight' : ''}">${
                kept.join('<span class="stat-sep">|</span>')}</div>`;
        };

        const fCard = (title, value, note, tone) => `<div class="glass-panel metric-card${tone ? ' tone-' + tone : ''}">
            <div class="metric-title">${title}</div>
            <div class="metric-value">${value}</div>
            <div class="hint">${note || ''}</div></div>`;

        /* **A SPEC SHEET, NOT A CARD GRID.** `fCard` is the shape for a
           HEADLINE: 2.5rem of type, one figure, a line of prose. The
           Economics tab had twenty of them, so `Mandate v1` was drawn at the
           same weight as the bankroll and the page gave no clue which number
           it wanted you to read. Most of what is there is reference -- a
           setting you check weekly and a measurement you sanity-check against
           it -- and the shape for reference is a row: label, value, and the
           sentence saying what the value means.

           Four of these replace eighteen cards and take about a quarter of
           the height, and the comparison they exist for finally works: K and
           the friction allowance that sizes it are two lines apart instead of
           two cards apart in different strips.

           `cls` colours the VALUE only -- `good` / `bad` / `warn` -- because
           colouring the row would make a measurement look like an alert. */
        const spec = (label, value, note, cls) => `<div class="spec">
            <span class="spec-k">${label}</span>
            <span class="spec-v${cls ? ' ' + cls : ''}">${value}</span>
            ${note ? `<span class="spec-n">${note}</span>` : ''}</div>`;

        /* The shell the spec rows sit in. The title is a `.panel-head` so it
           matches every other titled panel on the page rather than inventing
           a fifth heading treatment, and `foot` is the one line a card is
           allowed to end on -- the verdict, or what is missing before the
           figures above mean anything. */
        const specCard = (title, hint, rows, foot) => `
            <div class="panel-head"><span class="panel-title">${title}</span>
              ${hint ? `<span class="hint">${hint}</span>` : ''}</div>
            <div class="spec-list">${rows.filter(Boolean).join('')}</div>
            ${foot ? `<div class="panel-foot">${foot}</div>` : ''}`;

        // `fNum` and `fSigned` live with the other shared formatters, above
        // every renderer -- see the note there.

        /* **WHICH LINEAGE THE PAGE IS LOOKING AT.** Null means "whatever
           the server calls active", which is what every render did before
           there could be more than one. It is deliberately NOT persisted:
           a stale id in localStorage would survive the lineage settling
           and point the page at something that no longer exists, and the
           server would quietly fall back -- leaving the switcher
           highlighting one row while the cards describe another. */
        let factoryFocus = null;

        /* **WHOSE ACCOUNT THE BUTTONS ARE.** Between a click on the switcher
           and its answer the cache still holds the account before it, so the
           buttons are off until the two agree. */
        const shownLineage = () => factoryCache && factoryCache.lineage
            && (!factoryFocus
                || Number(factoryCache.lineage.account_id) === factoryFocus)
            ? Number(factoryCache.lineage.account_id) : null;
        function lineageButtons() {
            const moving = !!factoryFocus && !shownLineage();
            ['edit', 'delete', 'passed', 'blown', 'graduate', 'wire'].forEach(x => {
                document.getElementById('btn-factory-' + x).disabled = moving;
            });
            glowNext();
        }
        function focusLineage(id) {
            factoryFocus = id;
            document.querySelectorAll('#factory-switch button').forEach(b =>
                b.setAttribute('aria-pressed', String(Number(b.dataset.focus) === id)));
            const pick = document.getElementById('fc-account');
            if ([...pick.options].some(o => Number(o.value) === id)
                && pick.value !== String(id)) {
                pick.value = String(id);
                fcSeed();
            }
            lineageButtons();
            renderFactory();
        }

        /* Green is trading-ready and red is anything else, with the reason on
           hover. One rule for the Agents table and the switcher, so the same
           account cannot be green in one and red in the other. */
        function connDot(n) {
            const why = !n ? 'no agent connected'
                : n.status !== 'online' ? 'agent ' + (n.status || 'offline')
                : !n.session_alive ? 'no MT5 connection'
                : n.role === 'prop' && n.link_problem ? n.link_problem
                : n.role === 'prop' && !n.claimed_by ? 'not linked to a challenge' : '';
            return `<i class="conn ${why ? 'off' : 'on'}" role="img" title="${
                escapeHtml(why || 'online')}" aria-label="${escapeHtml(why || 'online')}"></i>`;
        }

        /* **EVERY ACCOUNT CARRIES ITS NEXT TRADE** (v54). Under each account
           chip: the risk and RR the next trade is planned at, what that trade
           would ask of the float, and whether it is next -- for the copier,
           which routes by it, and for a trade placed by hand, which nothing
           refuses. The answer comes from `/factory/route`, the same code the
           router runs. */
        let routeCard = null, measuredLast = null;
        const routeRow = (id) => ((routeCard && routeCard.accounts) || [])
            .find(r => Number(r.account_id) === Number(id));
        const fixed = (v, d) => (v == null || !isFinite(v)) ? '' : Number(v).toFixed(d);

        /* One word for where an account stands, and its tone. */
        function routeState(r) {
            if (!r.live) return [r.ended === 'won' ? 'target reached'
                : r.ended === 'lost' ? 'past the line' : r.locked ? 'held'
                : 'not trading', 'mute'];
            if (r.busy) return ['in a trade', 'mute'];
            if (r.next) return ['next', 'good'];
            return r.fits ? ['fits', 'good'] : ['float short', 'bad'];
        }

        /* Under each account card: its next trade, typed here (Enter
           saves), and what that trade would ask of the float. */
        function planRow(id) {
            const r = routeRow(id);
            if (!r) return '';
            // The risk is the account's one risk (the copier's, the one Fleet
            // shows); only the R can still be the policy default.
            return `<div class="ls-plan" data-plan="${r.account_id}">
                <label class="ls-in" title="${escapeHtml(t('This account’s risk per trade. The copier sizes with it and Fleet shows the same value.'))}">
                    <input type="number" step="0.1" min="0" data-plan-risk
                        value="${fixed(r.risk_pct, r.risk_pct > 0 && r.risk_pct < 0.1 ? 3 : 2)}" aria-label="${escapeHtml(t('risk %'))}"><span>% ${t('risk')}</span></label>
                <label class="ls-in" title="${escapeHtml(t(r.typed ? 'typed for this account' : 'the default: type to set this account’s own'))}"><input type="number" step="0.1" min="0" data-plan-rr
                        value="${fixed(r.rr, 1)}"${r.typed ? '' : ' class="dflt"'} aria-label="R"><span>R</span></label>
                <span class="ls-need" title="${escapeHtml(
                    t('What the float must be able to lose on this trade: K x the reward, the cost on the stake, and the margin.'))}">${
                    t('needs')} <b>${r.need == null ? '—' : fNum(r.need)}</b></span>
            </div>`;
        }

        function renderLineageSwitch(d) {
            const host = document.getElementById('factory-switch');
            const all = (d && d.lineages) || [];
            // Typing a risk or R: the 2-second poll must not redraw it away.
            if (host.contains(document.activeElement)
                && document.activeElement.tagName === 'INPUT') return;
            // The one asked for has ended, so the card is describing another.
            if (factoryFocus && d.lineage
                && Number(d.lineage.account_id) !== factoryFocus) {
                factoryFocus = Number(d.lineage.account_id);
            }
            if (!all.length) {
                host.hidden = true;
                host.innerHTML = '';
                factoryFocus = null;
                return;
            }
            // One open lineage needs no switch, but still carries its plan.
            if (all.length < 2) factoryFocus = null;
            const shown = d.lineage ? Number(d.lineage.account_id) : null;
            host.hidden = false;
            const html = all.map(l => `<div class="ls-card${
                Number(l.account_id) === shown ? ' ls-on' : ''}${
                (routeRow(l.account_id) || {}).next ? ' ls-next' : ''}"><button type="button"
                data-focus="${l.account_id}"
                class="${l.ended === 'lost' ? 'ended' : l.ended === 'won' ? 'won'
                    : l.blocked ? 'blocked' : ''}"
                aria-pressed="${Number(l.account_id) === shown}"
                title="${escapeHtml(l.blocked_reason || l.locked || '')}">
                <span class="ls-head">${connDot((d.roles || []).find(r => r.role === 'prop'
                    && Number(r.claimed_by) === Number(l.account_id)
                    && r.status === 'online')
                    || (d.roles || []).find(r => r.role === 'prop'
                    && Number(r.claimed_by) === Number(l.account_id)))}<span>#${l.account_id} · ${
                    escapeHtml(l.label && l.label !== 'factory' ? l.label : l.login || '')}</span>
                    <span class="ls-stage">${escapeHtml(l.stage || '')}</span>${(() => {
                        const r = routeRow(l.account_id);
                        if (!r) return '';
                        const [w, tone] = routeState(r);
                        return `<span class="pill pill-${tone}">${escapeHtml(t(w))}</span>`;
                    })()}</span>
                <span class="ls-sub">${l.ended === 'lost'
                    ? 'past the max-loss line · press ▼ to settle'
                    : l.ended === 'won' ? 'target reached · press '
                        + (l.stage === 'funded' ? '💰' : '▲') + ' to book it'
                    : `${fNum(l.to_target_pct, 2)}% to target · ${
                        fNum(l.to_max_loss_pct, 2)}% to the line`}</span>
            </button>${planRow(l.account_id)}</div>`).join('');
            if (host.dataset.html !== html) {
                host.innerHTML = html;
                host.dataset.html = html;
                translateTree(host);
            }
        }

        document.getElementById('factory-switch')
            .addEventListener('click', (event) => {
                const b = event.target.closest('button[data-focus]');
                if (!b) return;
                focusLineage(Number(b.dataset.focus));
            });

        async function savePlan(row, field) {
            const risk = Number(row.querySelector('[data-plan-risk]').value);
            const rr = Number(row.querySelector('[data-plan-rr]').value);
            if (!(risk > 0) || !(rr > 0)) return;
            const out = await post('/factory/plan', {
                account_id: Number(row.dataset.plan), risk_pct: risk, rr });
            if (out && out.ok) {
                toast(t('Next trade saved'), 'good');
                if (field) field.blur();
                renderFactory();
                // The same risk shows in Fleet: redraw it now, not on the poll.
                refreshFleet(true);
            }
        }
        document.getElementById('factory-switch')
            .addEventListener('change', (event) => {
                const row = event.target.closest('[data-plan]');
                if (row) savePlan(row, event.target);
            });
        document.getElementById('factory-switch')
            .addEventListener('keydown', (event) => {
                if (event.key !== 'Enter') return;
                const row = event.target.closest('[data-plan]');
                if (row) { event.preventDefault(); savePlan(row, event.target); }
            });

        /* **FLOAT & ROUTING** (v54, v55). Who takes the next signal and why,
           every account's next trade against the free float, what each has
           drawn, the signals nobody could take, the re-strikes, and the four
           numbers measured live. The settings are in the ⚙ dialog. */
        const MISSED_WORDS = {
            float_short: 'the float could not carry it',
            all_busy: 'every account was in a trade',
            float_unknown: 'no fresh float reading',
            factory_symbol_cap: 'enough open on that symbol',
            factory_firm_opposite: 'opposite side open at the same firm',
        };
        const DD_WORDS = { static: 'static', eod: 'trails, end of day',
                           close: 'trails, each close', intraday: 'trails, intraday' };
        const MODE_WORDS = { on: 'one account per signal',
                             shadow: 'shadow: recorded, copied to all',
                             off: 'off: copied to all' };
        const RULE_SHORT = { turns: 'Turns', closest: 'Closest', capped: 'Capped',
                             spread: 'Spread', 'least-need': 'Least need',
                             'funded-first': 'Funded first', random: 'Random',
                             adaptive: 'Adaptive' };
        const rtWhen = s => escapeHtml(String(s || '').replace('T', ' ').slice(5, 16));

        /* **THE AGENTS TABLE SAYS WHO TAKES THE NEXT TRADE.** Which account
           is next, which is in a trade and which the float cannot carry lived
           in the Float & routing table, keyed by account; this table is keyed
           by machine, so "is prop4-pc2 the next one" meant reading both. Each
           prop row now carries its account's routing state and the row's tint
           says it at a glance: green = takes the next signal, faint green =
           would fit, red = the agent or the float is failing it, dimmed = not
           trading. Repainted when either payload arrives. */
        let agentsLast = null;
        function agentNext(n) {
            if (n.status !== 'online') return ['<span class="bad">offline</span>', 'ag-bad'];
            if (!n.session_alive) return ['<span class="bad">no MT5 link</span>', 'ag-bad'];
            const c = routeCard;
            if (n.role === 'hedge') {
                if (!c || !c.ok) return ['<span class="unset">—</span>', ''];
                return [`<span class="${!c.known ? 'bad' : c.tight ? 'warn' : 'good'}">${
                    !c.known ? t('no float reading') : `${t('free float')} ${fNum(c.free)}`}</span>`,
                    !c.known ? 'ag-bad' : c.tight ? 'ag-warn' : ''];
            }
            if (n.link_problem) return ['<span class="bad">not linked</span>', 'ag-bad'];
            const r = n.claimed_by && c && c.ok ? routeRow(n.claimed_by) : null;
            if (!r) return ['<span class="unset">—</span>', ''];
            const [word, tone] = routeState(r);
            const need = r.live && !r.busy && r.need != null
                ? ` <span class="hint">${t('needs')} ${fNum(r.need)}</span>` : '';
            return [`<span class="pill pill-${tone}">${escapeHtml(t(word))}</span>${need}`,
                    r.next ? 'ag-next' : tone === 'bad' ? 'ag-bad'
                    : r.busy ? 'ag-busy' : !r.live ? 'ag-mute' : 'ag-fits'];
        }
        function renderAgentRows() {
            if (!agentsLast) return;
            const roles = agentsLast.roles, d = { lineages: agentsLast.lineages };
            document.getElementById('factory-roles').innerHTML = roles.length
                ? roles.map(n => { const [nx, cls] = agentNext(n); return `<tr class="${cls}">
                    <td class="lead">${connDot(n)}${escapeHtml(n.node_id)}</td>
                    <td>${n.role}${n.role === 'prop' && n.claimed_by && !n.link_problem
                        ? ` <span class="share">#${n.claimed_by}</span>` : ''}${
                        n.link_problem && n.status === 'online'
                        ? ` <span class="bad" title="${escapeHtml(n.link_problem)}">not linked</span>` : ''}</td>
                    <td class="${n.status === 'online' ? 'good' : 'bad'}">${n.status}</td>
                    <td class="${n.session_alive ? 'good' : 'bad'}">${
                        n.session_alive ? 'linked' : 'NO MT5 LINK'}</td>
                    <td>${n.execute ? '<span class="bad">live</span>' : 'shadow'}</td>
                    <td class="num">${n.broker_login ?? '<span class="unset">—</span>'}</td>
                    <td class="num">${fNum(n.balance, 2)}</td>
                    <td class="num">${fNum(n.equity, 2)}</td>
                    <td class="num">${n.poll_interval_ms ?? '—'} ms</td>
                    <td class="num ${n.outbox_unsent ? 'bad' : ''}">${n.outbox_unsent ?? 0}</td>
                    <td class="ag-nx">${nx}</td>
                    <td class="hint">${fmtWhen(n.last_ping) || n.last_ping || '—'}</td>
                    <td>${n.status === 'online'
                        ? (n.role === 'prop' && n.broker_login && !n.claimed_by
                           && (d.lineages || []).length
                           ? `<button type="button" class="linkbtn" data-link-login="${escapeHtml(String(n.broker_login))}"
                                data-server="${escapeHtml(n.broker_server || '')}">🔗 link</button>` : '')
                        : `<button type="button" class="linkbtn" data-forget-role="${escapeHtml(n.node_id)}"
                                   title="Remove ${escapeHtml(n.node_id)} from this table"
                           >✕</button>`}</td>
                  </tr>`; }).join('')
                : '<tr><td colspan="13" class="hint">no agent has reported yet</td></tr>';
        }

        function renderRouting() {
            const c = routeCard;
            const sum = document.getElementById('route-summary');
            const badge = document.getElementById('badge-routing');
            if (!c || !c.ok) {
                sum.innerHTML = '';
                document.getElementById('route-rows').innerHTML =
                    `<tr><td colspan="10" class="hint">${t('no open challenges')}</td></tr>`;
                return;
            }
            const rows = c.accounts || [];
            const nxt = rows.find(r => r.next);
            const rule = (c.orders.find(o => o.value === c.routing) || {}).label || c.routing;
            const now = (c.orders.find(o => o.value === c.rule_now) || {}).label || c.rule_now;
            const used = c.usable > 0 ? Math.min(100, Math.max(0, (c.held + c.floor) / c.usable * 100)) : 0;
            sum.innerHTML = [
                // Who took the last signal and who takes the next, side by side.
                (() => {
                    const lr = c.last_routed;
                    const why = nxt ? '' : c.mode === 'off' ? t('routing is off')
                        : !c.known ? t('no fresh float reading') : t('no account can take the next one');
                    return `<div class="glass-panel metric-card${nxt ? '' : ' tone-bad'}">
                        <div class="metric-title">${t('Signals')}</div>
                        ${statRow(stat(lr ? '#' + lr.account_id : '—', 'took the last'),
                                  stat(nxt ? '#' + nxt.account_id : '—', 'takes the next', nxt ? 'good' : 'bad'))}
                        <div class="hint">${lr ? `${escapeHtml(lr.symbol || '')} · ${rtWhen(lr.decided_at)}` : t('no signal routed yet')}${
                            why ? ` · <span class="bad">${why}</span>` : ''}</div></div>`;
                })(),
                fCard(t('Free float'), fNum(c.free),
                      `${fNum(c.usable)} ${t('usable')} − ${fNum(c.held)} ${t('open')}${
                          c.floor ? ` − ${fNum(c.floor)} ${t('floor')}` : ''}
                       <div class="daily-bar ${c.tight ? 'bar-warn' : 'bar-good'}"><span style="width:${100 - used}%"></span></div>`,
                      c.known ? (c.tight ? 'warn' : '') : 'bad'),
                fCard(t('Routing'), escapeHtml(t(RULE_SHORT[c.routing] || c.routing)),
                      `${escapeHtml(t(MODE_WORDS[c.mode] || c.mode))}${c.routing === 'adaptive'
                          ? ` · ${t('now')}: ${escapeHtml(t(RULE_SHORT[c.rule_now] || c.rule_now))}${c.tight ? ', ' + t('float tight') : ''}` : ''}`,
                      c.mode === 'on' ? '' : 'warn'),
                fCard(t('Missed this week'), String(c.missed_week || 0),
                      t('signals no account could take'),
                      c.missed_week ? 'warn' : ''),
            ].join('');
            document.getElementById('route-alarm').innerHTML = c.deadlock_add != null
                ? `<div class="route-alarm bad"><b>${t('Float short: add')} ${fNum(c.deadlock_add)}</b> — ${
                    t('no account’s next trade fits and nothing open will bring money back. Nothing is traded unhedged to break it.')}</div>`
                : c.override ? `<div class="route-alarm"><span>${t('The next signal goes to')} <b>#${c.override}</b> ${
                    t('if it fits.')}</span> <button type="button" class="btn small" data-rp-override="">${t('Clear')}</button></div>` : '';
            document.getElementById('route-rows').innerHTML = rows.map(r => {
                const [word, tone] = routeState(r);
                return `<tr class="${r.next ? 'route-next' : ''}">
                    <td class="num">${r.rank || '—'}</td>
                    <td class="lead">#${r.account_id}<span class="hint"> ${escapeHtml(r.login || '')}</span></td>
                    <td>${escapeHtml(r.phase)}</td>
                    <td><span class="pill pill-${tone}">${escapeHtml(t(word))}</span></td>
                    <td class="num">${fixed(r.risk_pct, 2)}%</td>
                    <td class="num">${fixed(r.rr, 1)}</td>
                    <td class="num"><b>${r.need == null ? '—' : fNum(r.need)}</b></td>
                    <td class="num">${r.busy ? fNum(r.open_need) : '—'}</td>
                    <td class="num">${r.trades_left == null ? '—' : fixed(r.trades_left, 1)}</td>
                    <td><button type="button" class="btn small${c.override === r.account_id ? ' good' : ''}"
                        data-rp-override="${r.account_id}"${!r.live || r.busy ? ' disabled' : ''}
                        title="${escapeHtml(t('Send the next signal to this account, if it fits'))}">${
                        c.override === r.account_id ? t('next ✓') : t('send next')}</button></td></tr>`;
            }).join('') || `<tr><td colspan="10" class="hint">${t('no open challenges')}</td></tr>`;
            document.getElementById('route-foot').textContent = t(
                'Risk % and R are the account’s next trade, set on its card. Needs: what the float must be able to lose on that trade. Holding: what an open trade still holds. Trades left: how many such trades the free float carries.');
            document.getElementById('route-missed').innerHTML = (c.missed || []).length
                ? `<table class="data-table compact"><tbody>${c.missed.slice(0, 8).map(m => `<tr>
                    <td>${rtWhen(m.at_ts)}</td><td>${m.symbol ? `<b>${escapeHtml(m.symbol)}</b> · ` : ''}${escapeHtml(t(MISSED_WORDS[m.reason] || String(m.reason).replace(/_/g, ' ')))}</td>
                    <td class="num">${m.min_need != null ? `${t('needed')} ${fNum(m.min_need)}, ${t('float had')} ${fNum(m.free)}` : ''}</td></tr>`).join('')}</tbody></table>`
                : `<p class="hint">${t('none')}</p>`;
            document.getElementById('route-strikes').innerHTML = (c.restrikes || []).length
                ? `<table class="data-table compact"><tbody>${c.restrikes.slice(0, 8).map(x => `<tr>
                    <td>${rtWhen(x.at_ts)}</td><td><b>#${x.account_id}</b> ${escapeHtml(x.stage || '')} · ${escapeHtml(t(DD_WORDS[x.kind] || x.kind || ''))}</td>
                    <td class="num">K ${fNum(x.old_k, 2)} → ${fNum(x.new_k, 2)}${x.applied ? '' : ' (' + t('shadow') + ')'}</td></tr>`).join('')}</tbody></table>`
                : `<p class="hint">${c.trailing_accounts
                    ? t('no re-strikes yet')
                    : t('every account is on a static drawdown, so K never moves.')}</p>`;
            renderAgentRows();
            const alarms = (c.deadlock_add != null ? 1 : 0) + (c.mode !== 'on' ? 1 : 0);
            badge.style.display = alarms ? '' : 'none';
            badge.textContent = alarms ? String(alarms) : '';
            badge.title = [c.deadlock_add != null ? t('the float is short: no account can trade') : '',
                           c.mode !== 'on' ? t('routing is not on') : ''].filter(Boolean).join(' · ');
            translateTree(document.getElementById('fsub-routing'));
        }

        function renderMeasured(m) {
            const host = document.getElementById('route-measured');
            if (!m || m.days == null) { host.innerHTML = `<p class="hint">${t('not measured yet')}</p>`; return; }
            const row = (k, v, n, def, why) => `<div class="spec">
                <span class="spec-k">${t(k)}${why ? info(t(why)) : ''}<small class="spec-src">${
                    v == null ? t('default') + ' ' + def : n + ' ' + t('samples')}</small></span>
                <span class="spec-v${v == null ? ' dim' : ''}">${v == null ? '—' : v}</span></div>`;
            host.innerHTML = `<div class="spec-list">
                ${row('Cost per trade, % of stop', m.cost_pct == null ? null : fixed(m.cost_pct, 2) + '%', m.cost_n, '2.3%', 'Commission and swap per round turn, over what the hedge stood to lose at the stop.')}
                ${row('Hedges refused', m.refuse_pct == null ? null : fixed(m.refuse_pct, 1) + '%', m.refuse_n, '0%')}
                ${row('Stops that gapped', m.gap_chance_pct == null ? null : fixed(m.gap_chance_pct, 1) + '%', m.gap_n, '0%', 'Losing trades that closed more than 2% of a stop past it.')}
                ${row('Gap size, % of a stop', m.gap_size_pct == null ? null : fixed(m.gap_size_pct, 0) + '%', m.gap_n, '50%')}
                ${row('Payout lag, days', m.payout_lag_days == null ? null : fixed(m.payout_lag_days, 1), m.payout_n, '5')}
                ${row('Trades per day', m.trades_per_day == null ? null : fixed(m.trades_per_day, 1), m.trades_n, '2')}
                </div>
                <div class="panel-foot hint">${t('Last')} ${m.days} ${t('days. “Copy for the simulator” puts the measured ones into its “From the live box” box.')}</div>`;
            translateTree(host);
        }

        document.getElementById('btn-measured-copy').addEventListener('click', async () => {
            const m = measuredLast || await getJSON('/factory/measured').catch(() => null);
            if (!m) return;
            const text = JSON.stringify(m.simulator);
            try { await navigator.clipboard.writeText(text); toast(t('Copied for the simulator'), 'good'); }
            catch (e) { toast(text, 'info'); }
        });

        /* **CONSISTENCY, ON THE ATTEMPT ROW** (v55). The best day (or trade,
           as the firm counts it) as a share of this stage's profit, against
           the firm's limit, with each day as a bar: the best one solid and
           the limit a dashed line. The other firm rules ride in its ⓘ, and a
           broken one is written under the bars. */
        function consBars(c) {
            const pts = (c && c.series) || [];
            if (!pts.length) return `<p class="hint cons-empty">${t('no closed trades this stage')}</p>`;
            /* ONE DAY IS NOT A CHART. A single bar is always the tallest, so it
               drew as a lone full-height block -- red or green -- that read as
               a broken progress bar. The score beside the heading already says
               it; the bars appear once there are two days to compare. */
            if (pts.length < 2) return '';
            const max = Math.max(...pts.map(p => Math.abs(p.net)), 1);
            const pos = pts.some(p => p.net > 0), neg = pts.some(p => p.net < 0);
            const base = pos && neg ? 50 : neg ? 100 : 0;   // where zero sits
            const span = pos && neg ? 50 : 100;
            const limAt = c.limit_pct && c.total > 0 ? c.total * c.limit_pct / 100 : null;
            const bars = pts.map(p => {
                const h = (Math.abs(p.net) / max * span).toFixed(1);
                const best = p.net === c.best && p.net > 0;
                const at = p.net >= 0 ? `bottom:${base}%` : `top:${100 - base}%`;
                return `<span class="cc" title="${escapeHtml(p.at)} · ${p.net > 0 ? '+' : ''}${fNum(p.net)}"><span class="cb${
                    p.net < 0 ? ' neg' : ''}${best ? ' best' : ''}" style="height:${h}%;${at}"></span></span>`;
            }).join('');
            const line = limAt != null && pos && limAt <= max
                ? `<i class="cons-limit" style="bottom:${(base + limAt / max * span).toFixed(1)}%"
                    title="${escapeHtml(t('the firm’s limit'))}: ${fNum(limAt)}"></i>` : '';
            return `<div class="cons-plot"><i class="cons-zero" style="bottom:${base}%"></i><div class="cons-bars" style="--n:${pts.length}">${bars}</div>${line}</div>`;
        }

        /* The lower half of the Payout card: the firm decides whether a
           payout is allowed by this score, so it reads under the target. */
        function consSection(L) {
            const row = L && routeRow(L.account_id);
            const r = row && row.rules;
            if (!r) return '';
            const c = r.consistency || {}, d = r.trading_days || {}, tl = r.time_limit,
                  mr = r.max_risk, dc = r.day_cap, po = r.payout;
            const has = c.score_pct != null;
            const tone = !has || c.limit_pct == null ? '' : c.ok ? 'good' : 'bad';
            const by = c.basis === 'trade' ? 'trade' : 'day';
            // The score already says its own breach; list only the other rules.
            const others = (r.warnings || []).filter(w => !/^consistency/i.test(w));
            const score = has
                ? `<b class="${tone}">${fixed(c.score_pct, 0)}%</b>${c.limit_pct
                    ? ` <span class="hint">/ ${fixed(c.limit_pct, 0)}%</span>`
                    : ` <span class="hint">${t('no limit set')}</span>`}`
                : `<span class="hint">${t('no profit yet')}</span>`;
            const foot = has && !c.ok && c.more_needed != null
                ? `<span class="bad">${t('make')} ${fNum(c.more_needed)} ${t('more on other days')}</span>` : '';
            return `<div class="cons-sec">
                <div class="cons-line"><span class="cons-k">${t('Consistency')} · ${
                    t(by === 'trade' ? 'by trade' : 'by day')}</span>
                    ${info([
                        ['score', t(by === 'trade' ? 'the best trade as a share of this stage’s profit' : 'the best day as a share of this stage’s profit')],
                        ['firm limit', c.limit_pct ? fixed(c.limit_pct, 0) + '%' : t('none set — Fleet → Firms → ✎')],
                        (has ? [by === 'trade' ? 'best trade' : 'best day', `${fNum(c.best)} ${t('of')} ${fNum(c.total)}`] : null),
                        ['this stage', fNum(r.stage_profit)],
                        ['trading days', d.min ? `${d.done} / ${d.min}` : `${d.done || 0} (${t('no minimum')})`],
                        (tl ? ['time left', `${fixed(tl.left, 1)} ${t('of')} ${tl.days} ${t('days')}`] : null),
                        (mr ? ['risk cap', `${fixed(mr.plan_pct, 2)}% / ${fixed(mr.limit_pct, 2)}%`] : null),
                        (dc ? ['day cap', `${fNum(dc.today)} / ${fNum(dc.cap)}`] : null),
                        (po ? ['payout', `${fixed(po.left, 1)} ${t('days left')}`] : null),
                        (r.rules && r.rules.dd_kind ? ['drawdown', t(DD_WORDS[r.rules.dd_kind] || r.rules.dd_kind)] : null),
                    ])}
                    <span class="cons-score">${score}</span></div>
                ${(c.series || []).length ? consBars(c) : ''}
                ${foot || others.length ? `<div class="cons-foot">${foot}${
                    others.length ? `<div class="cons-warn">⚠ ${escapeHtml(others.join(' · '))}</div>` : ''}</div>` : ''}
            </div>`;
        }

        document.getElementById('fsub-routing')
            .addEventListener('click', async (event) => {
                const o = event.target.closest('[data-rp-override]');
                if (!o) return;
                const id = o.dataset.rpOverride;
                const out = await post('/factory/route/override',
                    { account_id: id ? Number(id) : null });
                if (out && out.ok) {
                    toast(id ? t('The next signal goes to') + ' #' + id
                        : t('Override cleared'), 'good');
                    renderFactory();
                }
            });
        /* The settings dialog's index: one chip per section, built from the
           section headings so a new section appears without a second list. */
        (function buildSettingsIndex() {
            const dlg = document.getElementById('dlg-factory-policy');
            const nav = document.getElementById('fp-index');
            if (!dlg || !nav) return;
            const secs = [...dlg.querySelectorAll('.modal-body .form-section')];
            secs.forEach((el, i) => { if (!el.id) el.id = 'fp-sec-' + i; });
            // The heading's own words only: its ⓘ carries a hidden paragraph.
            const name = el => [...el.childNodes].filter(n => n.nodeType === 3)
                .map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
            nav.innerHTML = secs.map(el => `<button type="button" class="chip" data-sec="${el.id}">${
                escapeHtml(name(el))}</button>`).join('');
            nav.addEventListener('click', (e) => {
                const b = e.target.closest('[data-sec]');
                if (b) document.getElementById(b.dataset.sec).scrollIntoView({ block: 'start', behavior: 'smooth' });
            });
        })();
        document.getElementById('btn-route-settings').addEventListener('click', () => {
            document.getElementById('btn-factory-settings').click();
            setTimeout(() => document.getElementById('fp-routing-section')
                .scrollIntoView({ block: 'start' }), 150);
        });

        /* **TWO RENDERS RACE AND THE SLOWER ONE WINS.** `renderFactory`
           is called by the 2-second poll AND by the lineage switcher, so
           a click starts a fetch for #1 while the poll's fetch for the
           previously-focused lineage is still in flight. Whichever
           response lands last paints the cards -- and for a moment the
           page showed a BLOWN account's equity, loss and cover under the
           heading of the one actually selected.

           That is the worst shape this particular bug can take: every
           figure on the row is real, none of them belongs to the account
           named beside it, and it is gone before you can read it twice.

           A sequence number fixes it. Each render claims the next one and
           abandons its own response if a newer render has since started,
           so the last render to BEGIN is the one that paints, rather than
           the last to finish. */
        let factoryRenderSeq = 0;

        /* **WHAT IS LEFT BEFORE A TRADE IS HEDGED, IN ORDER.** Each of these
           was a separate page with nothing pointing at it. Gone entirely once
           everything is done. */
        function renderNextSteps(d) {
            const host = document.getElementById('factory-steps');
            const roles = d.roles || [], lines = d.lineages || [];
            const live = roles.filter(r => r.status === 'online');
            const hedge = live.find(r => r.role === 'hedge');
            const linked = lines.filter(l => live.some(r => r.role === 'prop'
                && Number(r.claimed_by) === Number(l.account_id)));
            const pol = d.policy || {};
            const steps = [
                ['Add the firm', d.firms > 0, 'firm', 'Add firm'],
                ['Start the hedge agent', !!hedge, '',
                 'Funding Factory window → Start all agents'],
                ['Buy a challenge', lines.length > 0, 'buy', 'Buy'],
                ['Connect each prop account',
                 lines.length > 0 && linked.length === lines.length, '',
                 `${linked.length} of ${lines.length} connected`],
                ['Switch hedging on', !!pol.execute, 'policy', 'Open settings'],
            ];
            const next = steps.findIndex(s => !s[1]);
            // A setup guide, not a fault list: once a firm and a challenge
            // exist, an agent down or shadow mode is the gate's to report.
            const setUp = d.firms > 0 && lines.length > 0;
            host.hidden = next < 0 || setUp;
            if (setUp) { host.innerHTML = ''; return; }
            if (next < 0) { host.innerHTML = ''; return; }
            host.innerHTML = steps.map((s, i) => `<div class="step ${
                s[1] ? 'done' : i === next ? 'now' : ''}">
                <span class="step-n">${s[1] ? '✓' : i + 1}</span>
                <span>${escapeHtml(s[0])}</span>${
                i !== next ? '' : s[2]
                    ? `<button type="button" class="btn" data-step="${s[2]}">${escapeHtml(s[3])}</button>`
                    : `<span class="hint">${escapeHtml(s[3])}</span>`}</div>`).join('');
        }

        document.getElementById('factory-steps').addEventListener('click', (event) => {
            const b = event.target.closest('button[data-step]');
            if (!b) return;
            if (b.dataset.step === 'firm') openFirm(null);
            else document.getElementById(b.dataset.step === 'buy'
                ? 'btn-factory-open' : 'btn-factory-settings').click();
        });

        async function renderFactory() {
            if (actionMenuFor) return;            // same rule as the fleet table
            const mine = ++factoryRenderSeq;
            const [d, rc] = await Promise.all([
                getJSON('/factory/state'
                    + (factoryFocus ? '?account_id=' + factoryFocus : '')),
                getJSON('/factory/route').catch(() => null)]);
            if (mine !== factoryRenderSeq) return;   // superseded mid-flight
            routeCard = rc;
            renderLineageSwitch(d);
            factoryCache = d;
            renderRouting();
            // Measured once a minute: it reads the whole trade record.
            if (!measuredLast || Date.now() - (measuredLast._at || 0) > 60000) {
                getJSON('/factory/measured').then(m => {
                    if (m) { m._at = Date.now(); measuredLast = m; }
                    renderMeasured(measuredLast);
                }).catch(() => renderMeasured(measuredLast));
            }
            lineageButtons();
            renderNextSteps(d);
            const L = d.lineage, pol = d.policy || {}, eff = d.effectiveness || {};
            const r = d.readiness || {}, lat = d.latency || {};

            // -- preflight ---------------------------------------------------
            /* Fetched separately from /factory/state because it answers a
               different question on a different clock: state describes the
               EXPERIMENT, preflight describes the next five seconds. */
            renderPreflight();

            // -- refusals ----------------------------------------------------
            const refusals = d.refusals || [];
            const naked = refusals.filter(x => x.prop_still_open).length;
            document.getElementById('factory-refusals').innerHTML = refusals.length
                ? refusals.map(x => `<tr>
                        <td>${fmtWhen(x.at) || x.at || "—"}</td>
                        <td>${x.account_id ? '#' + x.account_id : '—'}</td>
                        <td>${x.prop_ticket ?? '—'}</td>
                        <td>${x.reason || '—'}</td>
                        <td>${x.prop_still_open
                              ? '<span class="bad">STILL OPEN — unhedged</span>'
                              : '<span class="hint">closed</span>'}</td>
                     </tr>`).join('')
                : '';
            document.getElementById('factory-refusals').closest('.table-scroll').hidden = !refusals.length;
            document.getElementById('factory-refusals-empty').textContent =
                refusals.length
                    ? (naked ? `${naked} of these is on a prop position that is still open`
                             : 'all of these have since closed')
                    : t('No hedge has been refused — every prop trade got its mirror.');
            setLogBadge('refusals', naked || refusals.length, naked > 0);

            /* THE HEDGE BADGE, from the 4-second poll rather than the Hedge
               tab's own fetch -- a warning that only shows up once you have
               opened the panel it is about is not a warning. Red when the books
               and the broker disagree about real money; amber when nothing has
               said what an account was funded with, which means the
               reconciliation has nothing to check against. */
            const hb = d.hedge || {};
            if ((hb.checked && hb.agrees === false)
                || (r.allocation || {}).verdict === 'over') {
                setBadge('badge-hedge', 1, 'bad',
                    (r.allocation || {}).verdict === 'over'
                        ? 'The float is short of what the accounts reserve'
                        : 'The hedge books and the broker disagree');
            } else if (hb.funding_implied || (hb.accounts && !hb.checked)) {
                setBadge('badge-hedge', 1, 'warn',
                    'A hedge account has no stated funding, so it cannot be reconciled');
            } else {
                setBadge('badge-hedge', 0, 'warn');
            }

            renderDaily(d.daily);

            // -- header strip ------------------------------------------------
            // -- the hedge gate ------------------------------------------
            renderGate(d.hedge_gate);

            document.getElementById('factory-ready-title').innerHTML =
                `${r.ready ? '🟢' : '🟡'} Funding Factory`;
            document.getElementById('factory-attempt-note').textContent = L
                ? `#${L.account_id} · ${L.firm_id} · ${L.stage}`
                : 'nothing on the line';

            // -- row 1: what is on the line, right now -------------------------
            //
            // **THE TWO STATES THAT END AN ATTEMPT.** Reaching the target and
            // reaching the fail line both finish the lineage and both need a
            // button pressed, and both used to be a two-decimal number in a
            // hint beside five other two-decimal numbers. Account 35 sat
            // 0.013% from its fail line for seven hours on 4 Nov and nothing
            // on the page looked any different.
            //
            // TARGET is exact: `to_target_pct` is clamped at zero, so zero
            // means reached. It is measured on `fleet.the_mark` -- the WORSE
            // of balance and equity -- like every other figure on this card,
            // so the colour can never contradict the number printed under it.
            //
            // FAIL has a margin, because the last fraction of a point is not
            // recovered in practice and waiting for the exact figure means
            // the card never fires. `lineage_dead_margin_pct` is that margin
            // in points of the starting balance: 0.25 on a 100,000 account
            // failing at 9% calls anything at or below 91,250.
            //
            // **A BREACHED DAY IS NOT ONE OF THE TWO.** It was, and on
            // 5 Nov account 36 sat at 108,214.50 against a 108,000 target --
            // the stage PASSED -- painted red, captioned "FAILED, the day is
            // lost", with the glow on the button that writes `blown`.
            //
            // The max-loss line is this host's to judge: a fixed price, its
            // own books, permanent once crossed. The daily line is not. It is
            // rebuilt from `day_low_equity`, a MIN over raw terminal ticks,
            // so one bad print fails the day for the rest of it and nothing
            // clears it -- and the firm's verdict, the only one that settles
            // an attempt, may differ. It is said in `dayNote` and carried as
            // its own step; it does not colour the lineage.
            const live = pairs_open(d.pairs);
            const deadMargin = pol.lineage_dead_margin_pct ?? 0.25;
            const dayGone = !!(d.daily && d.daily.breached);
            const dayNote = dayGone
                ? ` · ⚠ today's worst tick passed the daily line — check the firm`
                : '';
            const hitTarget = !!L && L.to_target_pct <= 0;
            const hitFail = !!L && L.to_max_loss_pct <= deadMargin;
            // Failure wins a tie: an account can be past both lines at once,
            // and the firm settles that question in its own favour.
            const lineTone = hitFail ? 'dead' : (hitTarget ? 'hit' : null);
            /* **ONE CARD FOR THE ACCOUNT.** Live, Account and Equity were
               three, and two of them spent a card on a single word. Equity
               leads because it is the only one of the three that moves; the
               stage and the run mode are badges, and the firm's three lines
               are behind the badge.

               The bar is the climb from the starting balance to the target.
               Below the start it turns and measures the fall toward the fail
               line instead -- a losing account showing an empty progress bar
               reads as "nothing is happening", which is the one moment that
               is untrue. */
            /* **THE BAR MEASURED THE FIRM'S LOCK, NOT THIS LINEAGE'S
               PAYOUT.** `target_pct` is `StageParams.target_points`, which on
               a funded account is the firm's `funded_lock_pct` -- the same 5%
               for every lineage whatever it cost to get there. What this
               account is actually held to is `payout_plan.target_pct`, the
               figure `refresh_payout_target` tracks off its own sunk cost,
               and it is what the triangle button books against. Measured
               live: a funded account up 2,487 on a 2.31% payout target drew
               the bar at 50%, because 2,487 is half of the firm's 5,000. It
               is 108% of the 2,310 that actually decides anything.

               Read from `payout_plan` and nowhere else: the card computing a
               second answer out of two other numbers is the drift this file
               keeps paying for. */
            const start = L ? Number(L.starting_balance || 0) : 0;
            const payTgt = (L && L.stage === 'funded' && L.payout && L.payout.target_pct !== null
                            && L.payout.target_pct !== undefined)
                         ? Number(L.payout.target_pct) : null;
            const tgtPct = (payTgt !== null && payTgt > 0)
                         ? payTgt : (L ? Number(L.target_pct || 0) : 0);
            const targetPx = L ? start * (1 + tgtPct / 100) : 0;
            const failPx = L ? start * (1 - (L.max_loss_pct || 0) / 100) : 0;
            const eq = L ? Number(L.equity || 0) : 0;
            const up = eq - start;
            const climbed = (targetPx > start) ? (eq - start) / (targetPx - start) : 0;
            const fallen = (start > failPx) ? (start - eq) / (start - failPx) : 0;
            const barPct = up >= 0 ? climbed : fallen;
            const barTone = up >= 0 ? (hitTarget ? 'hit' : null) : 'danger';

            document.getElementById('factory-now').innerHTML = !L
                ? fCard('Nothing on the line', '\u2014',
                        'press \uff0b to buy a challenge and freeze K for Phase 1')
                : `<div class="glass-panel metric-card${lineTone ? ' tone-' + lineTone : ''}">
                    <div class="metric-title">Account #${L.account_id}
                        <span class="pill">${escapeHtml(L.stage)}</span>
                        <span class="pill ${pol.execute ? 'pill-bad' : 'pill-good'}">${
                            pol.execute ? 'LIVE' : 'shadow'}</span>
                        ${info([
                            (hitFail ? ['status', 'FAILED \u2014 press \u25bc to settle', 'bad']
                             : hitTarget ? ['status', 'TARGET REACHED \u2014 press \u25b2 to book', 'good']
                             : null),
                            ['firm', L.firm_id],
                            ['opened at', fNum(start, 0)],
                            ['target', `+${fNum(tgtPct, 2)}%  \u00b7  ${fNum(targetPx, 0)}`
                                + (payTgt !== null && payTgt > 0
                                   ? ` \u2014 this lineage's own payout target${
                                       L.payout.tracking ? ', tracked off its sunk cost'
                                                         : ', set by hand'
                                     }; the firm's lock is ${fNum(L.target_pct, 1)}%`
                                   : ''), 'good'],
                            ['fail line', `-${fNum(L.max_loss_pct, 2)}%  \u00b7  ${fNum(failPx, 0)}`, 'bad'],
                            ['to target', `${fNum(L.to_target_pct, 2)}%`],
                            ['to max loss', `${fNum(L.to_max_loss_pct, 2)}%`],
                            ['mode', pol.execute
                                ? (pol.require_confirm ? 'LIVE \u2014 each hedge waits for a click'
                                                       : 'LIVE \u2014 hedges sent automatically')
                                : 'shadow \u2014 nothing reaches a broker'],
                            'The bar is the climb to the target, or the fall toward the fail line once the account is below where it opened.',
                        ])}
                    </div>
                    ${statRow(
                        stat(fNum(eq, 0), 'equity'),
                        stat((up >= 0 ? '+' : '') + fNum(up, 2), 'since the start',
                             up >= 0 ? 'good' : 'bad'))}
                    <div class="card-meta"><span>${t('target')} <b>${fNum(targetPx, 0)}</b> <i>+${fNum(tgtPct, 2)}%</i></span><span>${
                        t('line')} <b>${fNum(failPx, 0)}</b> <i>−${fNum(L.max_loss_pct, 2)}%</i></span><span title="${escapeHtml(
                        t('Friction accrued this stage') + ': ' + fNum(L.friction_accrued))}">${t('this stage')} <b>${L.stage_trades ?? 0}</b> ${
                        t('trades')} · ${t('hedge')} ${fSigned(L.stage_hedge_pnl)}</span></div>
                    <!-- **PAST THE TARGET IS NOT 100%.** A payout target is
                         a floor -- the point at which taking the payout
                         clears the lineage -- not a ceiling, and on a funded
                         account every percent past it is real money at the
                         split. Clamping the label at 100 hid the one thing
                         the operator is waiting to see. The FILL still
                         clamps, because a bar cannot be more than full. -->
                    <div class="daily-bar${barTone ? ' bar-' + barTone : ''}"><span
                        style="width:${(Math.min(1, Math.max(0, barPct)) * 100).toFixed(1)}%"></span><b>${
                        (Math.max(0, barPct) * 100).toFixed(0)}%</b></div>
                    <!-- The call to action is in the tooltip with the rest of
                         the card's words; the card's tone and the glowing
                         button in the panel header are what carry it here. -->
                  </div>`;

            // **THE BUTTON GLOW IS NOT DECIDED HERE.** It was, for one
            // commit, from `hitTarget`/`hitFail` computed in this function --
            // and then `next_step` arrived on the server knowing about the
            // payout button, the float and the unreset broker as well. Two
            // places deciding one thing is exactly the drift that put a light
            // and the sentence under it on different columns once already.
            // `renderNextStep` owns every glow; this function owns the card
            // TONE, which describes the lineage rather than the work.
            //
            // The two agree by construction: both read `to_target_pct`,
            // `to_max_loss_pct` and `lineage_dead_margin_pct`, and the server
            // computes the list from the same header this card is drawn from.

            // -- row 2: what it costs, what it returns, what is exposed --------
            // `Open pairs` joins them because it is the only one of the four
            // that can change in the next second, and the only one that means
            // money is at risk right now. `K` left for Economics with the rest
            // of the instrument: it is frozen for the stage and cannot move
            // while you are looking at it.
            /* **ONE CARD FOR THE MONEY.** Sunk cost, Recovered and NET were
               three cards for three numbers that only mean anything together:
               what went in, what comes back, and the difference. The bar is
               the relationship -- recovered over sunk -- which is the whole
               claim of the design in one reading. */
            const sunk = L ? Number(L.sunk_cost || 0) : 0;
            const back = L ? Number(L.recovered_if_it_fails_now || 0) : 0;
            const covered = sunk > 0 ? back / sunk : 0;
            /* **A BAND ABOVE AS WELL AS BELOW.** `>= 0.97 ? null` had no
               ceiling, so 125% drew GREEN -- and over-cover is F4: a max
               loss paying back more than was sunk makes failing the
               challenge the outcome worth having, which `hedger.py` names
               as the one direction this system must never drift in. Under
               is a shortfall and over is an incentive inversion; a card
               that congratulates you for both is no use for either. */
            const coverTone = covered > 1.03 ? 'danger'
                            : covered >= 0.97 ? null
                            : (covered >= 0.85 ? 'warn' : 'danger');

            document.getElementById('factory-header').innerHTML = !L ? '' : (
                `<div class="glass-panel metric-card${coverTone ? ' tone-' + coverTone : ''}">
                    <div class="metric-title">Sunk &amp; cover
                        ${info([
                            ['sunk', 'the fee + what each passed stage cost the hedge'
                                     + (L.sunk_cost != null
                                        ? ' \u2014 ' + fNum(L.sunk_cost) : '')],
                            ['banked', fNum(L.recovered_banked)],
                            (L.recovered_unrealised
                                ? ['still open', fNum(L.recovered_unrealised)] : null),
                            ['still to fall', `K ${fNum(L.k_per_percent)} \u00d7 ${fNum(L.to_max_loss_pct, 2)}% = ${fNum(L.gain_on_remaining_fall)} the hedge gains from here`],
                            (L.shortfall
                                ? ['less friction', `${fNum(L.shortfall * 100, 2)}% K is grossed up for`]
                                : null),
                            ['covered', `${(covered * 100).toFixed(0)}% of the sunk cost`],
                            'NET is the number the whole design is about and should read about zero.',
                        ])}
                    </div>
                    ${statRow(
                        stat(fNum(sunk), 'sunk'),
                        stat(fNum(back), 'recovered'),
                        stat(fNum(L.net_if_it_fails_now), 'net if it fails',
                             /* Zero is the target and BOTH sides of it are
                                wrong -- see the tone above. A comfortable
                                positive here means a max loss pays more
                                than was sunk. */
                             (L.net_if_it_fails_now || 0) > 0.03 * (sunk || 1)
                                 ? 'bad'
                                 : ((L.net_if_it_fails_now || 0) >= -0.005
                                    ? 'good' : 'bad')))}
                    <div class="card-meta"><span>K <b>${fNum(L.k_per_percent, 2)}</b> ${t('per 1%')}</span><span>${
                        t('left to fall')} <b>${fNum(L.to_max_loss_pct, 2)}%</b></span></div>
                    <div class="daily-bar bar-${coverTone || 'good'}"><span
                        style="width:${(Math.min(1, Math.max(0, covered)) * 100).toFixed(1)}%"></span><b>${
                        (covered * 100).toFixed(0)}% covered</b></div>
                  </div>`
                + payoutCard(L));

            // -- the instrument, on ECONOMICS ----------------------------------
            const sampled = (r.pairs_observed ?? 0) >= (r.pairs_needed ?? 20);
            const basisLoose = r.median_basis != null && r.basis_threshold != null
                               && r.median_basis > r.basis_threshold;
            renderFloat((d.readiness || {}).allocation || {});

            document.getElementById('factory-ready').innerHTML = specCard(
                '⚙ The instrument',
                'how the hedge is set up',
                [spec('Hedge ratio', fNum(pol.hedge_ratio, 2),
                      '1.0 = full cover. Linear on both cost and cover, so a '
                      + 'half ratio halves what a failure returns as well as '
                      + 'what the cover costs to carry.'),
                 /* PER POINT, WHICH IS THE WHOLE POINT. The second line was
                    "Hedge/Trade 215.10" -- K times a nominal risk per trade.
                    There is no nominal risk; a trade's cover is K times that
                    trade's OWN size, and what K promises is the full fall. */
                 spec('Pairs observed',
                      `${r.pairs_observed ?? 0} / ${r.pairs_needed ?? 20}`,
                      sampled
                        ? 'Enough to believe the basis and latency figures beside '
                          + 'this one.'
                        : 'Fewer is not a sample — every measurement on this tab '
                          + 'is provisional until this fills.',
                      sampled ? 'good' : 'warn'),
                 spec('Median basis', `${fNum(r.median_basis, 0)} pts`,
                      `Threshold ${fNum(r.basis_threshold, 0)} — the number that `
                      + 'decides everything. Past it the two legs are far enough '
                      + 'apart that the cover stops covering.',
                      basisLoose ? 'bad' : 'good')]);

            // -- live pairs ----------------------------------------------------
            const pairs = d.pairs || [];
            const thr = pol.basis_alert_points ?? 30;
            document.getElementById('factory-pairs').innerHTML = pairs.map(q => {
                const loose = q.basis_points !== null && q.basis_points !== undefined
                              && q.basis_points > thr;
                const state = q.state === 'held'
                    ? '<span class="bad">held</span>' : q.state;
                return `<tr>
                    <td class="num lead">${q.prop_ticket}${
                        (d.lineages || []).length > 1 && q.account_id
                            ? ` <span class="share">#${q.account_id}</span>` : ''}</td>
                    <td class="num">${q.hedge_ticket ?? '<span class="unset">—</span>'}</td>
                    <td>${q.prop_side ?? '?'} → <b>${q.hedge_side ?? '?'}</b></td>
                    <td class="num">${fNum(q.lots, 2)}</td>
                    <td class="num">${fNum(q.prop_entry, 2)}</td>
                    <td class="num">${fNum(q.hedge_entry, 2)}</td>
                    <td class="num ${loose ? 'bad' : 'good'}">${
                        q.basis_points === null || q.basis_points === undefined
                            ? '—' : fNum(q.basis_points, 0) + ' pts'}</td>
                    <td class="num">${fNum(q.k_at_open, 2)}</td>
                    <td>${state}</td>
                    <td>${(q.state === 'held' || q.state === 'pending') && pol.require_confirm
                        ? `<button class="act" data-act="factory-confirm" data-id="${q.prop_ticket}" data-acct="${q.account_id ?? ''}"
                                   title="Release this hedge to the agent">✔ send</button>` : ''
                      }${q.hedge_ticket && !['closed','refused','token'].includes(q.state)
                        ? `<button class="act warn" data-act="factory-close" data-id="${q.prop_ticket}" data-acct="${q.account_id ?? ''}"
                                   title="Close this mirror NOW. The only alternative was a VNC session to the hedge terminal. There is no button for the prop leg: the prop side is read-only — close that trade on the MASTER and the copier closes the prop copy.">✕ close hedge</button>` : ''}</td>
                </tr>`;
            }).join('');
            // An empty table is one line, not a row of headers.
            const pairsTable = document.getElementById('factory-pairs').closest('.table-scroll');
            pairsTable.hidden = !pairs.length;
            document.getElementById('factory-pairs-empty').textContent =
                pairs.length ? '' : t('No open pairs — a prop trade and its mirror appear here while they are open.');

            maybeRenderTrades();
            maybeRenderPortfolio();

            // -- friction: what the cover costs to run -------------------------
            /* **EIGHT CARDS THAT WERE TWO SUBJECTS.** The friction allowance
               and its three inputs answer "what does the cover cost"; the
               stage counter, the two latencies and the mandate answer "where
               has this attempt got to". They shared a strip because they
               shared a fetch, which is not a reason. Two panels now, side by
               side, each a spec sheet of four rows. */
            const noStage = (title, hint, why) => specCard(title, hint,
                [`<div class="spec-empty">${why}</div>`]);
            document.getElementById('factory-ledger').innerHTML = L ? specCard(
                '\ud83d\udd2c Friction',
                'what the cover actually costs to run',
                [spec('Friction allowance Λ', fNum(L.friction_allowance, 3),
                      'Subtracted from the max-loss percentage before K is sized, '
                      + 'so a FAIL returns the sunk cost NET rather than gross. '
                      + 'Everything below is an estimate of this one number.'),
                 spec('λ execution', `${fNum(L.lambda_exec * 100, 2)}%`,
                      'Spread, slippage and commission per round turn — measured '
                      + 'from the fills, not configured.'),
                 spec('λ basis', `${fNum(L.lambda_basis * 100, 2)}%`,
                      'The gap between the two entry fills, folded into the same '
                      + 'sizing.'),
                 /* The two lambdas above are a parts list. This is the bill:
                    what settled stages actually failed to return, which
                    includes the exit spread and the slippage neither lambda
                    can see. It OVERRIDES them in the allowance once it exists,
                    so it has to be readable next to them. */
                 spec('Measured shortfall',
                      L.shortfall_samples ? `${fNum(L.shortfall * 100, 2)}%` : '—',
                      L.shortfall_samples
                        ? `What ${L.shortfall_samples} settled stage(s) actually `
                          + 'failed to return of what K promised. The two λ above '
                          + 'are a parts list and this is the bill — it includes '
                          + 'the exit spread, which neither of them can see, so it '
                          + 'OVERRIDES them in the allowance once it exists.'
                        : 'No settled stage has measured it yet, so the allowance '
                          + 'comes from λ alone.',
                      L.shortfall_samples ? '' : 'warn')],
                L.shortfall_samples
                    ? `the allowance is the larger of the parts and the bill`
                    : 'one settled stage is what turns the estimate into a '
                      + 'measurement')
              : noStage('\ud83d\udd2c Friction',
                        'what the cover actually costs to run',
                        'Nothing is on the line. The friction allowance is measured '
                        + 'from the stage that is running and from the stages that '
                        + 'have settled, so it reappears the moment a challenge is '
                        + 'bought and K is frozen for it.');

            // -- this attempt: where it has got to -----------------------------
            document.getElementById('factory-stage').innerHTML = L ? specCard(
                '\u23f1 How fast the cover lands',
                'detect and fill times for #' + L.account_id + ', and the mandate it is sized off',
                [
                 /* p50 AND p95. The average hid the thing that cost money:
                    one 1,557ms fill cost more entry basis than the two trades
                    either side of it combined, and the mean barely moved. */
                 spec('Latency p50', lat.n ? `${fNum(lat.p50_detect_ms, 0)} ms` : '—',
                      `Detect. Fill ${fNum(lat.p50_fill_ms, 0)} ms, over `
                      + `${lat.n ?? 0} pairs — the ordinary case.`),
                 spec('Latency p95', lat.n ? `${fNum(lat.p95_detect_ms, 0)} ms` : '—',
                      `Detect. Fill ${fNum(lat.p95_fill_ms, 0)} ms. The average hid `
                      + 'this: one slow fill costs more basis than the two trades '
                      + 'either side of it together, and the mean barely moves.'),
                 spec('Mandate', `v${L.mandate_version}`,
                      L.revoked
                        ? 'REVOKED — the agent will not open new pairs.'
                        : 'Live. The agent sizes off this without asking.',
                      L.revoked ? 'bad' : 'good')])
              : noStage('\u23f1 How fast the cover lands',
                        'detect and fill times, and the mandate',
                        'No attempt is running. Once one is, this shows how fast '
                        + 'each hedge is seen and filled, and the mandate the agent is sizing off.');

            // -- agents ----------------------------------------------------------
            // **A STALE ROW HAD NO WAY OFF THIS PAGE.** Every id an agent
            // has ever sent leaves a row, so a renamed node, a rehearsal or
            // a machine that moved sits here for ever beside the live ones
            // -- and saying which roles are healthy is this table's whole
            // job. node_forget has existed since the copier and the
            // Terminals page has offered it for as long; this table never
            // did. Offered only on a node that is NOT online, because
            // register_node upserts on every sync and the row would be back
            // within a poll. The attribute is deliberately NOT `data-forget`:
            // that one is claimed by a delegated handler for the copier's
            // `node` table, which is a DIFFERENT population -- pointing this
            // button at it answered "no node 'test-prop-1'" for a row sitting
            // in plain sight.
            agentsLast = { roles: d.roles || [], lineages: d.lineages || [] };
            renderAgentRows();

            // -- effectiveness -----------------------------------------------------
            const pct = v => `${fNum((v ?? 0) * 100, 1)}%`;
            /* **THE VERDICT IS THE ANSWER TO THIS PANEL, so it is this
               panel's footer.** It was a card of its own under the grid --
               one line of prose in a bordered box with nothing else in it,
               reading as a sixth equal section rather than as the conclusion
               of the four figures directly above it. */
            const saved = (eff.insurance_cost ?? 0) <= 0;
            document.getElementById('factory-effectiveness').innerHTML = specCard(
                '⚖ Is the insurance worth it',
                "against never having hedged, on this fleet's own rows",
                [spec('Settled lineages', eff.settled ?? 0,
                      `${eff.graduated ?? 0} passed · ${eff.blown ?? 0} blown. `
                      + 'Nothing below means anything until this is more than a '
                      + 'handful.'),
                 spec('Pass rate', pct(eff.pass_rate),
                      eff.break_even_pass_rate == null
                        ? 'The break-even rate needs a lineage that PASSED to '
                          + 'compare against, and nothing has yet.'
                        : `Break-even ${pct(eff.break_even_pass_rate)} — the hedge `
                          + 'wins BELOW this. Above it you are paying for cover on '
                          + 'challenges you were going to pass anyway.'),
                 spec('Net with hedge', fSigned(eff.net_hedged),
                      `Without it ${fNum(eff.net_unhedged)} — the same rows, with `
                      + 'every hedge leg taken back out.'),
                 /* `insurance_cost` is unhedged MINUS hedged, so it is negative
                    when the cover came out ahead -- and a card headed "cost"
                    showing a positive number for that read as money lost. */
                 spec(saved ? 'The insurance has SAVED' : 'Cost of the insurance',
                      fNum(Math.abs(eff.insurance_cost ?? 0)),
                      saved ? 'The difference between the two lines above, in your '
                              + 'favour.'
                            : 'What the cover has cost so far, against never having '
                              + 'hedged at all.',
                      saved ? 'good' : 'bad')],
                `<span class="panel-title" style="font-size:.9rem">\ud83d\udcca Verdict</span>
                 <span>${eff.verdict || 'nothing settled yet'}</span>`);

            // -- history ------------------------------------------------------
            /* `state.history` still carries the per-attempt totals, and the
               Journey sub-tab draws them WITH their stages, from
               /factory/journey. Two tables of the same attempts is half of why
               this tab had to be split up. */
            refreshFactorySubs();
        }

        /* TODAY'S LOSS AGAINST THE FIRM'S OWN DAILY LIMIT.

           Every number here is computed by `factory.daily_room` -- including
           the tone, because "near the daily limit" has to mean the same thing
           in the alert, in the log and on this card. The thresholds are shares
           of the FIRM's allowance (0.50 amber, 0.70 red by default), so a 5%
           rule turns amber at 2.5% and red at 3.5%, and a firm with a different
           rule moves both lines with it. Nothing here is hardcoded except the
           words. */
        /* HELD AND PENDING ARE NOT HEDGED YET. `state` carries five live values
           and only three of them mean a mirror actually exists, so "open pairs"
           counts those and names the rest as what they are: a prop position
           whose hedge has not been placed. */
        function pairs_open(rows) {
            const live = (rows || []);
            return {
                open: live.filter(q => ['confirmed', 'open', 'closing']
                                        .includes(q.state)).length,
                waiting: live.filter(q => ['pending', 'held']
                                        .includes(q.state)).length,
            };
        }

        /* A loss is printed with its sign, and nothing is printed as "−0.00". */
        const neg = (v) => (v > 0.004 ? '−' : '') + fNum(v, 2);

        function hhmm(seconds) {
            const s = Math.max(0, Math.round(seconds || 0));
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
            return h ? `${h}h ${m}m` : `${m}m`;
        }


        /* THE GATE. One light, a chip per factor, and the whole of `preflight` on
           hover. Everything it draws comes from the 4-second poll that draws the
           numbers beside it, so the light can never be stale next to fresh data --
           a green light over a figure from a minute ago is the exact shape of
           believing you are hedged when you are not. */
        const GATE_WORDS = {ready:'HEDGING READY', degraded:'READY',
                            blocked:'BLOCKED', shadow:'SHADOW'};
        const GATE_DOT = {ready:'ok', degraded:'warn', blocked:'bad', shadow:'warn'};

        /* Moved to <body> once, and shown by hand rather than by `:hover`.
           See the `.gate-card` note in the stylesheet: inside `.glass-panel`,
           which has `backdrop-filter` and therefore its own stacking context,
           the card painted behind the cards on the row below at any z-index. */
        function gateCardSetup() {
            const el = document.getElementById('factory-gate');
            const card = document.getElementById('gate-card');
            if (!el || !card || card.dataset.portalled) return;
            document.body.appendChild(card);
            card.dataset.portalled = '1';

            const place = () => {
                closeOtherFloaters('gate');
                const r = el.getBoundingClientRect();
                card.style.visibility = 'hidden';
                card.classList.add('open');
                const w = card.offsetWidth, h = card.offsetHeight;
                /* Clamped to the viewport on both axes, and flipped above the
                   strip when there is no room below. The strip sits at the top
                   of the page, so below is almost always the answer. */
                const left = Math.min(r.left, window.innerWidth - w - 12);
                let top = r.bottom + 8;
                if (top + h > window.innerHeight - 12) {
                    top = Math.max(12, Math.min(r.top - h - 8,
                                                window.innerHeight - h - 12));
                }
                card.style.left = Math.max(12, left) + 'px';
                card.style.top = top + 'px';
                card.style.visibility = '';
            };
            const shut = () => card.classList.remove('open');

            el.addEventListener('mouseenter', place);
            el.addEventListener('focus', place);
            /* **A PHONE HAS NO HOVER.** `mouseenter` never fires on a touch
               screen, so without this the card -- which is the only place the
               `fix` text for a failing row appears -- simply could not be
               opened on the device most likely to be the one in your hand when
               the light goes red. Tap toggles; tapping elsewhere closes it. */
            el.addEventListener('click', (e) => {
                if (card.contains(e.target)) return;   // scrolling inside it
                if (card.classList.contains('open')) shut(); else place();
            });
            document.addEventListener('click', (e) => {
                if (!el.contains(e.target) && !card.contains(e.target)) shut();
            });
            document.addEventListener('ui:floater', (e) => {
                if (e.detail.source !== 'gate') shut();
            });
            /* Leaving the strip only shuts it if the pointer did not land on
               the card itself -- the card scrolls, so it has to be reachable. */
            el.addEventListener('mouseleave', () => setTimeout(() => {
                if (!card.matches(':hover')) shut();
            }, 120));
            card.addEventListener('mouseleave', shut);
            el.addEventListener('blur', shut);
            /* Fixed positioning is relative to the viewport, so a page that
               scrolls under an open card leaves it pointing at nothing. */
            window.addEventListener('scroll', () => {
                if (card.classList.contains('open')) place();
            }, true);
            window.addEventListener('resize', () => {
                if (card.classList.contains('open')) place();
            });
            document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape') shut();
            });
        }

        function renderGate(g) {
            const el = document.getElementById('factory-gate');
            if (!el) return;
            if (!g) { el.style.display = 'none'; return; }
            el.style.display = '';
            gateCardSetup();
            const state = g.state || 'blocked';
            el.className = 'gate ' + state;
            document.getElementById('gate-dot').className =
                'ss-dot ' + (GATE_DOT[state] || 'bad');
            document.getElementById('gate-words').textContent =
                g.words || GATE_WORDS[state] || state.toUpperCase();
            document.getElementById('gate-headline').textContent =
                g.headline ? '· ' + g.headline : '';

            const groups = g.groups || [];
            document.getElementById('gate-chips').innerHTML = groups.map(x =>
                /* No `title`: the card under the cursor already says all of
                   this, and a browser tooltip fading in on top of it is two
                   answers to one question, one of them covering the other. */
                `<span class="gate-chip ${x.state === 'ok' ? '' : x.state}">
                   <span class="ss-dot ${x.state}"></span>${escapeHtml(x.label)}</span>`
            ).join('');

            /* EVERY ROW, not only the failing ones: "what is the system doing
               right now" is the question somebody opens a status light to ask,
               and answering only the unhappy half of it means a green light
               teaches you nothing about what green covers.

               But every row does not mean every SENTENCE. Each check writes
               two things -- a figure and an explanation -- and this draws the
               figure always and the explanation only where it is needed, which
               is under a row that is not green. See `preflight`'s `check()`. */
            const why = state === 'blocked'
                ? 'a hedge sent now would fail — nothing here stops the trader'
                : state === 'shadow'
                ? 'computed, not sent — arm the factory to go live'
                : state === 'degraded'
                ? 'the hedge goes out; something below wants a look'
                : 'the next prop trade will be hedged';

            const all = groups.reduce((acc, x) => acc.concat(
                x.rows && x.rows.length ? x.rows : [x]), []);
            /* Blocking is the SERVER's count: a red row that belongs to one
               account takes that account out, not the factory (see `_gate`). */
            const nbad = g.blockers ?? all.filter(r => r.state === 'bad').length;
            const out = g.out || [];
            const nwarn = all.filter(r => r.state === 'warn').length;
            const outTxt = out.length ? `${out.map(a => '#' + a).join(', ')} out` : '';
            const tally = nbad
                ? `${nbad} blocking${nwarn ? ` · ${nwarn} to watch` : ''}`
                : [outTxt, nwarn ? `${nwarn} to watch` : '',
                   `${all.length - nwarn - all.filter(r => r.state === 'bad').length} clear`]
                    .filter(Boolean).join(' · ');

            /* A row inside the MANDATE tile called "mandate lineage" says
               "mandate" twice. The server keeps the full label because two
               checks key rows by it; the tile drops its own name off the
               front, so the column reads lineage / max loss rather than
               mandate lineage / max loss under a heading saying MANDATE. */
            const trim = (label, group) => {
                const l = String(label || ''), gl = String(group || '');
                return (l.toLowerCase().startsWith(gl.toLowerCase() + ' ')
                        && l.length > gl.length + 1) ? l.slice(gl.length + 1) : l;
            };

            /* ONE ROW PER ANSWER, NOT PER ACCOUNT. Five accounts that say the
               same thing -- the same value, the same sentence, the same fix --
               drew five identical paragraphs, and the tile ran the length of
               the screen to say one thing. Rows whose labels differ only by
               the trailing account number (#1, room to max loss #3) and agree
               on everything else fold into one, labelled #1–5. An account
               that disagrees keeps its own row, so the odd one out stands out. */
            const fold = rows => {
                const out = [], at = {};
                rows.forEach(r => {
                    const m = /^(.*?)\s*#(\d+)$/.exec(String(r.label || ''));
                    if (!m) { out.push(r); return; }
                    const key = [m[1], r.state, r.value, r.detail, r.fix].join('\u0001');
                    if (key in at) { at[key].ids.push(+m[2]); return; }
                    at[key] = { ...r, prefix: m[1], ids: [+m[2]] };
                    out.push(at[key]);
                });
                return out.map(r => {
                    if (!r.ids) return r;
                    const ids = [...r.ids].sort((a, b) => a - b), parts = [];
                    for (let i = 0; i < ids.length; ) {
                        let j = i;
                        while (j + 1 < ids.length && ids[j + 1] === ids[j] + 1) j++;
                        parts.push(j > i + 1 ? `#${ids[i]}–${ids[j]}`
                                   : j > i ? `#${ids[i]}, #${ids[j]}` : `#${ids[i]}`);
                        i = j + 1;
                    }
                    return { ...r, label: (r.prefix ? r.prefix + ' ' : '') + parts.join(', ') };
                });
            };

            document.getElementById('gate-card').innerHTML =
                `<div class="gate-card-h">
                   <span class="ss-dot ${GATE_DOT[state] || 'bad'}"></span>
                   <span class="w">${escapeHtml(g.words || '')}</span>
                   <span class="q">${escapeHtml(why)}</span>
                   <span class="tally ${nbad ? 'bad' : nwarn ? 'warn' : ''}"
                     >${escapeHtml(tally)}</span>
                 </div>
                 <div class="gate-tiles">`
                + groups.map(x => {
                    const rows = fold((x.rows && x.rows.length) ? x.rows : [x]);
                    return `<div class="gate-tile ${x.state === 'ok' ? '' : x.state}">
                      <div class="gate-tile-h">
                        <span class="ss-dot ${x.state}"></span>${escapeHtml(x.label)}
                      </div>
                      ${rows.map(r => {
                          const v = r.value || r.detail || '—';
                          /* The sentence is kept on the row as a native title
                             even when it is not drawn. There is no second
                             surface here to fight with -- the card IS the
                             surface -- so it costs nothing and the long form
                             stays one hover away on a row that is passing. */
                          const long = (r.detail && r.detail !== v) ? r.detail : '';
                          return `<div class="gate-r ${r.state === 'ok' ? '' : r.state}"
                                   ${long ? `title="${escapeHtml(long)}"` : ''}>
                              ${r.state === 'ok' ? ''
                                  : `<span class="ss-dot ${r.state}"></span>`}
                              <span class="k">${escapeHtml(trim(r.label, x.label))}</span>
                              <span class="v">${escapeHtml(v)}</span>
                            </div>`
                            + (r.state !== 'ok' && (long || r.fix)
                                ? `<div class="gate-note">${escapeHtml(long)}
                                     ${r.fix ? `<span class="fix">→ ${escapeHtml(r.fix)}</span>` : ''}
                                   </div>`
                                : '');
                      }).join('')}
                    </div>`;
                  }).join('')
                + `</div>`;
        }

        function renderDaily(q) {
            const el = document.getElementById('factory-daily');
            if (!el) return;
            if (!q) { el.innerHTML = ''; return; }   // nothing on the line
            const tone = q.status === 'breached' ? 'danger'
                       : q.status === 'none' ? 'stale' : q.status;

            /* NO RULE IS NOT ZERO ROOM. A firm that publishes no daily limit
               gets one grey card saying so -- drawing 0 / 0 here would read as
               "no allowance left" on an account that has no daily rule at
               all. */
            if (q.rule_pct === null || q.rule_pct === undefined
                    || q.lost === null || q.lost === undefined) {
                el.innerHTML = fCard(
                    `🗓 Today — ${q.day || '—'}`,
                    q.status === 'none' ? 'no daily rule' : 'not known yet',
                    q.why || '', tone);
                return;
            }

            /* **THE CARD PRINTED TWO DIFFERENT QUANTITIES AS ONE NUMBER.**
               "ROOM LEFT" is `mark - floor`, which includes the cushion a
               banked gain puts above a floor fixed when the day opened. The
               bar beside it was `1 - worst/allowance`, which does not. On a
               day up 2,487.16 against a 5,000 allowance the card read
               "7,487.16" and "84% left" side by side, and each was right
               about something different: 7,487.16 IS 150% of the allowance,
               and 84% was how much of the grant was still there at the
               day's worst point.

               The percentage is now the SAME quantity as the dollars beside
               it, so the two cannot disagree, and it is deliberately NOT
               clamped at 100 -- a banked gain really is extra room, which is
               the entire point of a floor that does not move.

               The worst point is not lost. It still sets the TONE, because a
               day that dipped to its last 10% and recovered must not read
               calm just because it is green now; it is still in the tooltip
               and in the `worst today` row; and a breach is decided on the
               server from that figure, never from this bar. */
            const allowance = Number(q.allowance || 0);
            const used = Math.max(0, Math.min(1, q.used_share || 0));
            const worstLeft = allowance
                ? Math.max(0, 1 - (q.worst_lost || 0) / allowance) : 0;
            const roomLeft = allowance
                ? Math.max(0, Number(q.left || 0)) / allowance : 0;
            const worstUsed = 1 - worstLeft;
            const tightest = Math.min(roomLeft, worstLeft);
            const roomTone = tightest <= 0.15 ? 'bar-danger'
                           : tightest <= 0.40 ? 'bar-warn' : 'bar-good';
            /* TODAY'S LINE IS NOT ALWAYS THE FIRM'S PERCENTAGE. The floor sits
               `allowance` below where the day OPENED and does not move, so a
               day that has banked a closed gain has that much further to fall:
               4% banked against a 5% rule is 9% of room. The card used to
               print the firm's 5% here while the fleet table's `to daily`
               printed the true 9% from the same two numbers.
               `banked` is zero unless the gain is CLOSED -- the server's mark
               is the worse of balance and equity, so floating profit is never
               counted as room. */
            const banked = (q.banked || 0) > 0.005;
            /* **HOW MUCH OF IT IS REAL.** The server measures the day on
               EQUITY in both directions, so `banked` counts a gain that is
               still floating -- correct for the distance to the floor, which
               is the number this card is for, and wrong for the word
               "banked". `banked_closed` is the part a close actually put
               there, and the gap between them is said out loud rather than
               left for the reader to be surprised by when the position
               reverses. */
            const floating = Math.max(0, (q.banked || 0) - (q.banked_closed || 0));
            /* ONE CARD, not a banner. Everything the wide strip carried is
               still here -- it is two hint lines and a bar instead of five
               columns across the page. */
            el.innerHTML = `
              <div class="glass-panel metric-card daily-card tone-${tone}">
                <div class="metric-title">${banked ? "Today's gain" : "Today's loss"}
                    <span class="metric-note">${q.breached
                        ? `<span class="daily-flag">${(q.left || 0) > 0
                            ? 'LIMIT BREACHED EARLIER' : 'LIMIT BREACHED'
                          }</span> · `
                        : ''}resets ${q.reset_label} in ${hhmm(q.seconds_to_reset)}</span>
                    ${info([
                        ['allowance', `the firm's ${q.rule_pct}% of ${fNum(q.anchor, 0)}`
                            + (banked ? ` + ${fNum(q.banked_pct, 2)}% the day is up` : '')],
                        ['fails below', fNum(q.floor, 2), 'bad'],
                        ['worst today', `${fNum(q.worst_lost, 2)} (${fNum(q.worst_pct, 2)}%)`],
                        (q.net_if_daily_kills_now === null
                         || q.net_if_daily_kills_now === undefined ? null
                         : ['net if it dies here', fNum(q.net_if_daily_kills_now, 2)]),
                        (floating > 0.005
                            ? ['still floating', fNum(floating, 2)] : null),
                        'The floor is fixed when the day opens. The bar is the room still there, measured off the worst point of the day.',
                    ])}
                </div>
                <!-- **TWO FIGURES, BOTH FULL SIZE.** What is gone and what
                     is left are the two numbers this card is for, and the
                     second was a bold run inside a hint, which is to say it
                     was the small print. They read as a pair now: spent on
                     the left in the tone of the day, room on the right in
                     green, because the eye should not have to find it. -->
                ${statRow(
                    stat(banked ? '+' + fNum(q.banked, 2) : neg(q.lost),
                         banked ? 'up today' : 'lost today',
                         banked ? 'good' : 'bad'),
                    stat(fNum(q.left, 2), 'room left', 'good'))}
                <div class="card-meta"><span>${t('floor')} <b>${fNum(q.floor, 2)}</b></span><span>${
                    t('allowance')} <b>${fNum(allowance, 0)}</b></span></div>
                <!-- Two marks on one bar: where the day stands, and how far it
                     went. The worst point is the figure the firm judges. -->
                <!-- **IT SHOWS WHAT IS LEFT, NOT WHAT IS SPENT.** It filled
                     as the day was lost, which reads as progress toward
                     something -- and the thing it was approaching was the
                     breach. A room gauge empties: full at the open, shorter
                     with every loss, and it changes colour on the way down
                     rather than on the way up. Measured on the WORST point of
                     the day, because that is the figure the firm judges. -->
                <!-- The FILL is clamped at full, because a bar cannot be
                     more than full; the LABEL is not, because the room can. -->
                <div class="daily-bar ${roomTone}"
                     title="${fNum(q.left, 2)} above a floor fixed at ${fNum(q.floor, 2)} when the day opened, which is ${(roomLeft * 100).toFixed(0)}% of the firm's ${fNum(allowance, 0)} allowance. At its worst today the day still had ${(worstLeft * 100).toFixed(0)}% of that allowance.">
                    <span style="width:${(Math.min(1, roomLeft) * 100).toFixed(1)}%"></span>
                    <b>${(roomLeft * 100).toFixed(0)}% left</b>
                </div>
                <!-- The allowance, the floor and the worst point moved to the
                     info tooltip: they are reference, not news. What stays on
                     the card is what changed since you last looked. -->
                ${q.awaiting_broker ? `<div class="hint" style="color:var(--accent-amber)"
                    title="A balance cannot move without a trade, so a reading
                    that disagrees with freshly-stated books is the terminal
                    still showing the PREVIOUS account. It is ignored until
                    this account trades — otherwise the day gets anchored on
                    the old account's balance, which is how this card once read
                    a 9.82% gain that nobody made."
                    >⏳ the terminal is showing ${fNum(q.unproven_reading, 2)} —
                    that is the previous account. These are this one's opening
                    books; switch the terminal over and it takes
                    over.</div>` : ''}
                <!-- A STALE AGENT IS NEWS, so it stays on the card. The worst
                     point and what it would settle at are in the tooltip. -->
                ${q.stale_seconds !== null && q.stale_seconds > 30
                    ? `<div class="card-call bad">agent last reported ${
                        Math.round(q.stale_seconds)}s ago</div>` : ''}
              </div>`;
        }

        /* **TAP TO OPEN, TAP ANYWHERE TO CLOSE.** `:hover` is the whole
           affordance on a desktop and does not exist on a phone, where every
           card's explanation now lives behind this badge. One delegated
           listener rather than one per card: the cards are re-rendered on
           every poll, so anything bound to an element would be bound to an
           element that is about to be replaced. */
        /* Measured and clamped rather than positioned by CSS, because the
           thing it has to stay inside is the VIEWPORT, which no ancestor of
           the badge knows the size of. Prefers right-aligned to the badge
           (reads as belonging to it), slides left only as far as it must, and
           flips above the badge if there is no room below. */
        const tipHost = document.createElement('div');
        tipHost.className = 'card-tip-host';
        tipHost.setAttribute('popover', 'manual');
        document.body.appendChild(tipHost);
        let tipStuck = null;

        function placeTip(badge) {
            const src = badge.querySelector('.card-tip');
            if (!src) return;
            tipHost.innerHTML = src.innerHTML;
            /* Into the top layer, or an open dialog paints over it. Shown
               again each time: whatever was shown last is on top. */
            if (tipHost.showPopover) {
                if (tipHost.matches(':popover-open')) tipHost.hidePopover();
                tipHost.showPopover();
            }
            tipHost.classList.add('on');
            /* Measured AFTER the content is in, because the width is
               `max-content` -- measuring the previous card's text would place
               this one by the wrong width. */
            const r = badge.getBoundingClientRect();
            const pad = 8;
            const w = tipHost.offsetWidth, h = tipHost.offsetHeight;
            let left = Math.min(r.left - 12, window.innerWidth - w - pad);
            let top = r.bottom + 8;
            if (top + h > window.innerHeight - pad && r.top - h - 8 > pad) {
                top = r.top - h - 8;
            }
            tipHost.style.left = Math.max(pad, left) + 'px';
            tipHost.style.top = Math.max(pad, top) + 'px';
        }
        function hideTip() {
            tipHost.classList.remove('on');
            tipStuck = null;
        }

        document.addEventListener('close', hideTip, true);
        document.addEventListener('mouseover', (event) => {
            const badge = event.target.closest && event.target.closest('.card-info');
            if (badge) placeTip(badge);
            else if (!tipStuck && !(event.target.closest
                     && event.target.closest('.card-tip-host'))) hideTip();
        });
        document.addEventListener('focusin', (event) => {
            const badge = event.target.closest && event.target.closest('.card-info');
            if (badge) placeTip(badge);
        });
        window.addEventListener('scroll', () => {
            /* It is positioned against the window, so it does not travel with
               the card it belongs to. */
            if (tipStuck) placeTip(tipStuck); else hideTip();
        }, true);

        document.addEventListener('click', (event) => {
            const badge = event.target.closest('.card-info');
            if (badge) { tipStuck = badge; placeTip(badge); }
            else hideTip();
            // Inside a label the press would also focus or tick its field.
            if (badge) { event.preventDefault(); event.stopPropagation(); }
        });

        // ---- factory sub-tabs ---------------------------------------------
        /* The tab answered four questions in one scroll and the urgent one was
           at the bottom. Same mechanics as the top-level tabs -- a button and a
           section, no framework -- and the choice is remembered, because an
           operator who lives in Journey should not have to find it again. */
        let factorySub = localStorage.getItem('tradesync_sub_factory')
                      || localStorage.getItem('tradesync_factory_sub') || 'portfolio';

        /* ONE SUB-TAB IMPLEMENTATION, TWO PANELS USING IT.
           The factory's was hard-wired to `#factory-subtabs`, `fsub-` and the
           `tradesync_factory_sub` key, so Guardrails could not have sub-tabs without
           a second copy of it -- and a second copy is how the two would come
           to disagree about what happens to an unknown name.

           A NAME THAT NO LONGER EXISTS MUST NOT BLANK THE TAB. The choice is
           remembered in localStorage, and 'preflight' and 'refusals' were both
           real names until they merged into 'log' -- so a browser holding one
           of them would come back to a tab with no panel showing and no way to
           tell why. Same rule now protects 'agents', which is about to stop
           existing when its table moves into Now. */
        function showSub(panel, prefix, names, name, after) {
            if (!names.includes(name)) name = names[0];
            localStorage.setItem('tradesync_sub_' + panel, name);
            document.querySelectorAll('#' + panel + '-subtabs .subtab').forEach(b =>
                b.classList.toggle('active', b.dataset.sub === name));
            document.querySelectorAll('#panel-' + panel + ' .sub-panel').forEach(s =>
                s.classList.toggle('active', s.id === prefix + name));
            if (after) after(name);
            return name;
        }

        function wireSubtabs(panel, onPick) {
            document.getElementById(panel + '-subtabs').addEventListener('click', (e) => {
                const b = e.target.closest('.subtab');
                if (b) onPick(b.dataset.sub);
            });
        }

        // 'agents' retired here when its table moved into Now; a browser
        // holding it falls back to 'now' rather than to a blank tab, which
        // is the rule `showSub` exists to apply.
        // 'float' and 'rules' folded into Hedge and the Now cards.
        const FACTORY_SUBS = ['portfolio', 'now', 'routing', 'hedge',
                               'journey', 'trades', 'economics', 'log'];
        function showFactorySub(name) {
            factorySub = showSub('factory', 'fsub-', FACTORY_SUBS, name, (picked) => {
                // Recorded FIRST: every maybeRender* below checks it, and
                // without it a click drew nothing until the next poll.
                factorySub = picked;
                if (picked === 'journey') maybeRenderJourney(true);
                // ECONOMICS NEEDS IT TOO, now that the bankroll cards live
                // there: `renderHedge` is what writes `#hedge-money`, and
                // without this the strip was blank until you had visited the
                // Hedge tab in the same session.
                if (picked === 'hedge' || picked === 'economics') maybeRenderHedge(true);
                if (picked === 'log') maybeRenderLog(true);
                if (picked === 'trades') maybeRenderTrades(true);
                if (picked === 'portfolio') maybeRenderPortfolio(true);
            });
            // The old key, kept writing so a browser mid-upgrade is not thrown
            // back to Now once. Read below, in the boot.
            localStorage.setItem('tradesync_factory_sub', factorySub);
        }
        // ---- the float: reservations and the trade calculator -------------
        let fcAim = 'rr', fcSeq = 0, fcPlan = null, fcTimer = null,
            floatLast = null;
        const FC_NOTES = {
            no_float: 'The hedge agent has not reported its float, so this cannot say yes.',
            past_target: 'This trade goes past the account’s target. Its take profit is trimmed there, so the hedge is charged only up to the target.',
            past_payout: 'This trade goes past the payout target. A funded account’s take profit is not trimmed, so the hedge is charged for the whole move.',
            past_line: 'This risk is more than the account has left before its max-loss line.',
            trade_open: 'A trade is already open on this account. What it still needs is not added here.',
            margin_unknown: 'The hedge agent has not priced the margin, so it is left out.',
        };
        const floatName = r => `#${r.account_id}${r.login
            ? ' · ' + escapeHtml(r.login) : ''}`;

        function renderFloat(al) {
            const rows = al.lineages || [];
            floatLast = al;
            const usable = Number(al.usable_equity || 0);
            const tone = al.verdict === 'over' ? 'bad'
                       : al.verdict === 'tight' ? 'warn' : 'good';
            const v = document.getElementById('float-verdict');
            v.textContent = !al.known ? t('float unknown')
                : al.verdict === 'over' ? t('short')
                : al.verdict === 'tight' ? t('tight') : t('fits');
            v.className = 'pill pill-' + (al.known ? tone : 'warn');

            document.getElementById('float-stats').innerHTML = statRow(
                stat(fNum(usable), 'available'),
                stat(fNum(al.committed), 'reserved'),
                stat(fNum(al.headroom), al.headroom < 0 ? 'short by' : 'free', tone));
            const scale = Math.max(usable, Number(al.committed || 0)) || 1;
            document.getElementById('float-bar').innerHTML = rows
                .filter(r => r.reservation > 0)
                .map((r, i) => `<span class="seg s${i % 4}" style="width:${
                    (r.reservation / scale * 100).toFixed(2)}%" title="#${
                    r.account_id} · ${escapeHtml(t('reserved'))} ${fNum(r.reservation)}${(() => {
                    const x = routeRow(r.account_id);
                    return x && x.drawn ? ' · ' + escapeHtml(t('drawn')) + ' ' + fNum(x.drawn) : ''; })()}">#${r.account_id}</span>`)
                .join('') + (al.committed > usable && usable > 0
                    ? `<i style="inset-inline-start:${
                        (usable / scale * 100).toFixed(2)}%"></i>` : '');

            document.getElementById('float-foot').textContent =
                al.verdict === 'over'
                    ? t('The float is short. Settle finished accounts, reserve less, or add money to the hedge account. Trades are still hedged.')
                    : '';

            // The form is only touched when the list of accounts changes:
            // this runs on the poll and somebody may be typing in it.
            const pick = document.getElementById('fc-account');
            const live = rows.filter(r => !r.ended);
            const key = live.map(r => r.account_id + ':' + r.login).join();
            if (pick.dataset.key !== key) {
                const was = pick.value;
                pick.innerHTML = live.map(r =>
                    `<option value="${r.account_id}">${floatName(r)}</option>`).join('');
                if (live.some(r => String(r.account_id) === was)) pick.value = was;
                else if (factoryFocus && live.some(r => Number(r.account_id) === factoryFocus)) {
                    pick.value = String(factoryFocus);
                }
                pick.dataset.key = key;
                if (pick.value !== was) fcSeed(); else fcCalc();
            } else if (factorySub === 'hedge') {
                fcCalc();
            }
        }

        /* The calculator starts from the chosen account's own next trade
           (its risk and R, as typed on its card), not from 1% and 2R. */
        function fcSeed() {
            const r = routeRow(document.getElementById('fc-account').value);
            if (r && r.risk_pct > 0) {
                document.getElementById('fc-risk').value = fixed(r.risk_pct, 2);
                if (r.rr > 0) {
                    document.getElementById('fc-aim-value').value = fixed(r.rr, 1);
                    fcSetAim('rr');
                    return;
                }
            }
            fcCalc();
        }

        function fcBody() {
            const num = id => document.getElementById(id).value;
            const body = { account_id: num('fc-account'),
                           risk_pct: num('fc-risk') || 0,
                           lots: num('fc-lots') || 0 };
            if (fcAim === 'full') body.full = true;
            else body[fcAim === 'rr' ? 'rr' : 'reward_pct'] = num('fc-aim-value') || 0;
            return body;
        }

        async function fcCalc() {
            const host = document.getElementById('fc-answer');
            if (!document.getElementById('fc-account').value) {
                host.innerHTML = '<p class="hint">no challenge is open</p>';
                return;
            }
            const mine = ++fcSeq;
            let p;
            try { p = await post('/factory/float/plan', fcBody(), { quiet: true }); }
            catch (err) { p = { ok: false, error: String(err.message || err) }; }
            if (mine !== fcSeq) return;
            fcPlan = p && p.ok ? p : null;
            if (!fcPlan) {
                host.innerHTML = `<p class="hint">${escapeHtml((p && p.error) || '')}</p>`;
                return;
            }
            const cell = (k, val, cls) => `<div class="fa-cell"><b class="${
                cls || ''}">${val}</b><span>${k}</span></div>`;
            const html = `<div class="fa-row">
                <div class="fa-head ${p.fits ? 'good' : 'bad'}">${
                    !p.known ? 'Float unknown'
                    : p.fits ? '✓ Fits' : `Short by ${fNum(Math.abs(p.after))}`}</div>
                ${cell(`prop hits TP · +${fNum(p.reward_pct, 2)}%`, `−${fNum(p.hedge_cost)}`, 'bad')}
                ${p.risk_pct ? cell(`prop hits SL · −${fNum(p.risk_pct, 2)}%`, `+${fNum(p.hedge_gain)}`, 'good') : ''}
                ${p.hedge_lots ? cell('hedge lots', fNum(p.hedge_lots, 2)) : ''}
                ${p.margin != null ? cell('margin', fNum(p.margin)) : ''}
                ${cell('available', fNum(p.usable))}
                ${cell('kept for others', fNum(p.others))}
                ${cell('left after', fNum(p.after), p.fits ? 'good' : 'bad')}
                ${p.max_reward_pct == null ? '' : cell('biggest target that fits',
                    `+${fNum(p.max_reward_pct, 2)}%${p.max_rr != null ? ` · ${fNum(p.max_rr, 2)}R` : ''}`)}
                <button type="button" class="btn good" data-fc-reserve title="${escapeHtml(t(fcAim === 'rr'
                    ? 'Saves this risk and R as the account’s next trade: the same risk Fleet and the copier use.'
                    : 'Keeps this much of the float for the account.'))}">${
                    fcAim === 'full' ? t('Reserve full target') : fcAim === 'rr' ? t('Use for this account') : t('Reserve this')}</button>
                </div>${(p.notes || []).map(n =>
                    `<p class="fa-note">${FC_NOTES[n] || n}</p>`).join('')}`;
            // The poll asks again every few seconds; only a real change redraws,
            // so the button is never swapped out from under a click.
            if (host.dataset.html !== html) {
                host.innerHTML = html;
                host.dataset.html = html;
            }
        }

        async function floatReserve(body) {
            const out = await post('/factory/float/reserve', body);
            if (out && out.ok) {
                toast(body.rr ? t('Saved as the account’s next trade') : t('Reservation saved'), 'good');
                renderFactory();
                refreshFleet(true);
            }
        }

        function fcSetAim(aim) {
            fcAim = aim;
            document.querySelectorAll('#fc-aim .chip').forEach(b =>
                b.classList.toggle('on', b.dataset.aim === aim));
            document.getElementById('fc-aim-value').hidden = aim === 'full';
            fcCalc();
        }
        document.getElementById('float-form').addEventListener('submit',
            e => e.preventDefault());
        document.getElementById('fc-account').addEventListener('change', () => fcSeed());
        document.getElementById('float-form').addEventListener('input', (e) => {
            if (e.target.id === 'fc-account') return;
            clearTimeout(fcTimer);
            fcTimer = setTimeout(fcCalc, 200);
        });
        document.getElementById('fc-aim').addEventListener('click', e => {
            const b = e.target.closest('[data-aim]');
            if (b) fcSetAim(b.dataset.aim);
        });
        document.getElementById('hedge-float').addEventListener('click', e => {
            if (e.target.closest('[data-fc-reserve]') && fcPlan) {
                const body = fcBody();
                body.mode = fcAim === 'full' ? 'full' : 'trade';
                floatReserve(body);
            }
        });

        // ---- Firm Lab -------------------------------------------------------
        /* A profile is a document and this page only edits it: every answer is
           `/firmlab/judge`, so no rule of the hedge is written twice. */
        const LAB_TOP = [
            ['name', 'Name', 'text'], ['size', 'Account size $'],
            ['fee', 'Challenge fee $', '', 'What you really pay, after any discount.'],
            ['activation_fee', 'Activation fee $', '', 'Charged once after passing. 0 if none.'],
            ['monthly_fee', 'Monthly fee $', '', 'Billed while the challenge runs. 0 if none.'],
        ];
        // [key, label, tip, where: s = steps, f = funded, sf = both]
        const LAB_RULES = [
            ['target', 'Profit target %', 'What the step must make. The funded one is worked out for you.', 's'],
            ['mll', 'Max loss % (MLL)', 'The total loss that ends the account. The most important number on the page.', 'sf'],
            ['dll', 'Daily loss % (DLL)', '0 if the firm has none.', 'sf'],
            ['dd', 'Drawdown type', 'Static never moves. Trailing follows your best balance at the day close (end of day), your best balance after each closed trade (on each close), or your best equity (intraday).', 'sf'],
            ['lock', 'Trailing stops at start', 'Yes if the line stops moving once it reaches the starting balance. Ignored when static.', 'sf'],
            ['consistency', 'Consistency %', 'The most one day (or one trade, see Terms) may be of the total profit. 0 if the firm has no such rule.', 'sf'],
            ['day_cap', 'Day cap %', 'The most one day may make, as % of the target. 0 if none.', 'sf'],
            ['min_days', 'Min trading days', '', 'sf'],
            ['max_days', 'Time limit (days)', '0 if there is none.', 's'],
            ['max_risk', 'Firm max risk per trade %', '0 if the firm sets no limit.', 'sf'],
            ['risk', 'Your risk per trade %', 'What you plan to risk.', 'sf'],
            ['rr', 'Your RR', 'Reward for each 1 of risk.', 'sf'],
        ];
        // Where each group of rule rows starts.
        const LAB_GROUP = { target: 'Targets and limits', dd: 'Drawdown',
                            consistency: 'Firm rules', risk: 'Your plan' };
        // Rules a firm may not have: blank means none.
        const LAB_OPTIONAL = new Set(['dll', 'consistency', 'day_cap', 'min_days',
                                      'max_days', 'max_risk']);
        const LAB_PAYOUT = [
            ['split', 'Your split %'],
            ['min_payout', 'Min payout %', '', 'The smallest profit the firm will pay out, as % of the account.'],
            ['max_payout', 'Max first payout %', '', '0 if there is no cap.'],
            ['buffer', 'Profit that must stay %', '', 'A safety net the firm keeps in the account. 0 if none.'],
            ['cycle_days', 'Days to first payout'],
            ['pay_lag_days', 'Days for the money to land', '', 'After asking. The money is late, not smaller.'],
            ['refund', 'Fee refunded %', '', 'How much of the fee comes back with the first payout.'],
        ];
        const LAB_TERMS = [
            ['hedge_forbidden', 'Terms forbid hedging on another account'],
            ['copy_forbidden', 'EAs or copy trading not allowed'],
            ['news_restricted', 'News trading restricted'],
            ['weekend_closed', 'No weekend holding'],
        ];
        const LAB_HEDGE = [
            ['accounts', 'Accounts at once', '', 'They share one hedge account. The float is multiplied, because one trader’s accounts win on the same day.'],
            ['float_have', 'Float you have $', '', 'Optional. Says whether it is enough.'],
            ['friction', 'Hedge friction %', '', '0 for a clean calculation. Above 0 adds spread, slippage and commission.'],
            ['hedge_ratio', 'Hedge ratio', '', '1 returns everything on a fail.'],
            ['payout_cushion', 'Payout cushion %', '', 'Climbed beyond break-even before the payout is taken.'],
            ['win_rate', 'Win rate % at your RR', '', 'Leave 0 for no edge. That is the honest setting: an edge you do not have makes every number here too good.'],
            ['trades_per_day', 'Trades per day'],
            ['refuse_pct', 'Hedges refused %', '', 'A refused hedge leaves its trade naked. Measured live on Factory → Economics.'],
            ['gap_chance_pct', 'Stops that gap %', '', 'Losing trades that close past their stop. The mirror pays only to the stop.'],
            ['gap_size_pct', 'Gap size, % of a stop', '', 'How far past the stop, on average.'],
            ['max_attempts', 'Challenges before giving up', '', 'A chain that has not graduated after this many is counted stuck.'],
        ];
        const LAB_VERDICT = { good: ['Works', 'good'], warn: ['Tight', 'warn'],
                              bad: ['Do not use', 'bad'],
                              dynamic: ['Needs dynamic K', 'warn'] };
        let lab = null, labP = null, labId = null, labSeq = 0, labTimer = null,
            labDirty = false, labAns = null;

        const labCopy = o => JSON.parse(JSON.stringify(o));
        const labTip = why => why ? info(why) : '';

        async function labOpen() {
            const got = await getJSON('/firmlab');
            if (!got) return;
            lab = got;
            document.getElementById('lab-template').innerHTML =
                '<option value="">Start from a template</option>'
                + got.templates.map((x, i) =>
                    `<option value="${i}">${escapeHtml(x.name)}</option>`).join('');
            labList();
            if (!labP) {
                const first = got.profiles.find(x => x.ok);
                if (first) labLoad(first.profile, first.profile_id);
                else labLoad(labFresh(got.templates[2] || got.default), null);
            }
        }
        function labFresh(from) {
            return labCopy(from);
        }
        function labLoad(profile, id) {
            labP = labCopy(profile);
            labId = id;
            labDirty = false;
            labForm();
            labJudge();
            labList();
        }
        function labList() {
            const rows = (lab && lab.profiles) || [];
            document.getElementById('lab-list').innerHTML = rows.map(x => {
                if (!x.ok) return `<tr><td class="lead">${escapeHtml(x.name)}</td>
                    <td colspan="8" class="bad">${escapeHtml(x.error || '')}</td>
                    <td><button type="button" class="linkbtn" data-lab-del="${x.profile_id}">✕</button></td></tr>`;
                const p = x.plan, s = x.sim, v = LAB_VERDICT[p.verdict];
                const or = (val, d) => val == null ? '—' : fNum(val, d);
                return `<tr class="rowlink${x.profile_id === labId ? ' lab-on' : ''}" data-lab="${x.profile_id}" tabindex="0">
                    <td class="lead">${escapeHtml(x.name)}</td>
                    <td><span class="pill pill-${v[1]}">${v[0]}</span></td>
                    <td class="num">${or(p.score, 2)}</td>
                    <td class="num">${or(x.need.float, 0)}</td>
                    <td class="num">${or(x.need.fees, 0)}</td>
                    <td class="num">${p.climb == null ? 'never' : '+' + fNum(p.climb, 2) + '%'}</td>
                    <td class="num">${p.possible ? fNum(s.attempts, 1) : '—'}</td>
                    <td class="num">${fSigned(s.net_mean)}</td>
                    <td class="num">${or(s.days_p50, 0)}</td>
                    <td><button type="button" class="linkbtn" data-lab-del="${x.profile_id}"
                        title="Delete ${escapeHtml(x.name)}">✕</button></td></tr>`;
            }).join('') || '<tr><td colspan="10" class="hint">nothing saved yet</td></tr>';
            // No saved products: a line, not a header row over nothing.
            const thead = document.getElementById('lab-list').closest('table').tHead;
            if (thead) thead.hidden = !rows.length;
            const first = document.querySelector('#lab-list td.hint');
            if (first) first.textContent = t('No product saved yet — fill in the rules below and press Save to compare it here.');
        }

        function labField(path, label, type, tip, value) {
            return `<label><span class="label-line">${label}${labTip(tip)}</span>
                <input data-lab-f="${path}" type="${type || 'number'}" ${
                    type ? '' : 'step="any" min="0"'} value="${escapeHtml(String(value ?? ''))}"></label>`;
        }
        function labForm() {
            const p = labP, n = p.steps.length;
            const cols = p.steps.map((s, i) => [`steps.${i}`, s, 's', `Step ${i + 1}`])
                .concat([['funded', p.funded, 'f', 'Funded']]);
            const opt = (v, l, on) =>
                `<option value="${v}"${on ? ' selected' : ''}>${l}</option>`;
            const cell = (path, part, key) => {
                if (key === 'dd') return `<select data-lab-f="${path}.dd">${
                    [['static', 'Static'], ['eod', 'Trailing, end of day'],
                     ['close', 'Trailing, on each close'],
                     ['intraday', 'Trailing, intraday']].map(([v, l]) =>
                        opt(v, l, part.dd === v)).join('')}</select>`;
                if (key === 'lock') return `<select data-lab-f="${path}.lock"${
                    part.dd === 'static' ? ' disabled' : ''}>${
                    opt(1, 'Yes', part.lock)}${opt(0, 'No', !part.lock)}</select>`;
                // A rule the firm does not have reads "none", not a 0 that looks like a limit.
                const none = LAB_OPTIONAL.has(key) && !Number(part[key]);
                return `<input type="number" step="any" min="0" data-lab-f="${path}.${key}" value="${
                    none ? '' : part[key]}"${LAB_OPTIONAL.has(key) ? ' placeholder="none"' : ''}>`;
            };
            const fields = (list, src, pre) => list.map(([k, l, ty, tip]) =>
                labField(pre + k, l, ty, tip, src[k])).join('');
            document.getElementById('lab-form').innerHTML = `
                <div class="panel-head"><span class="panel-title">Rules</span>
                    <span class="spacer"></span>
                    ${labId ? '<button type="button" class="btn small" data-lab-act="copy">Duplicate</button>' : ''}
                    <button type="button" class="btn small" data-lab-act="firm">Use in factory</button>
                    <button type="button" class="btn small good" data-lab-act="save">Save</button></div>
                <div class="lab-body">
                ${p.note ? `<p class="lab-note">${escapeHtml(p.note)}</p>` : ''}
                <div class="lab-fields">${fields(LAB_TOP, p, '')}
                    <label><span class="label-line">Steps</span><select data-lab-steps="1">${
                        [[0, 'Instant funded'], [1, '1 step'], [2, '2 steps'], [3, '3 steps']]
                            .map(([v, l]) => opt(v, l, v === n)).join('')}</select></label>
                </div>
                <div class="table-scroll"><table class="lab-rules">
                    <thead><tr><th></th>${cols.map(c => `<th>${c[3]}</th>`).join('')}</tr></thead>
                    <tbody>${LAB_RULES.map(([k, l, tip, where], i) => (LAB_GROUP[k]
                        ? `<tr class="lab-group"><th colspan="${cols.length + 1}">${LAB_GROUP[k]}</th></tr>` : '')
                        + `<tr><td>${l}${labTip(tip)}</td>${
                        cols.map(c => `<td>${where.includes(c[2]) ? cell(c[0], c[1], k) : ''}</td>`).join('')}</tr>`).join('')}
                    </tbody></table></div>
                <h4>Payout</h4>
                <div class="lab-fields">${fields(LAB_PAYOUT, p.funded, 'funded.')}</div>
                <h4>Terms</h4>
                <div class="lab-checks">${LAB_TERMS.map(([k, l]) =>
                    `<label><input type="checkbox" data-lab-f="${k}"${p[k] ? ' checked' : ''}> ${l}</label>`).join('')}
                    <label>Breaking the daily limit <select data-lab-f="dll_breach">${
                        opt('fail', 'fails the account', p.dll_breach === 'fail')}${
                        opt('pause', 'only stops the day', p.dll_breach === 'pause')}</select></label>
                    <label>Consistency counts <select data-lab-f="consistency_basis">${
                        opt('day', 'the best day', p.consistency_basis !== 'trade')}${
                        opt('trade', 'the best single trade', p.consistency_basis === 'trade')}</select></label></div>
                <h4>Hedge and trading</h4>
                <div class="lab-fields">${fields(LAB_HEDGE, p, '')}</div>
                </div>`;
        }

        async function labJudge() {
            const mine = ++labSeq;
            const a = await post('/firmlab/judge', labP, { quiet: true });
            if (mine !== labSeq) return;        // an older question's answer
            labAns = a && a.ok ? a : null;
            labResult(a);
        }
        const labK = (k, last, strikes) => strikes
            ? `${fNum(k, 1)} → ${fNum(last, 1)}` : fNum(k, 1);
        function labResult(a) {
            const host = document.getElementById('lab-out');
            if (!a || !a.ok) {
                host.innerHTML = `<div class="lab-body"><p class="bad">${
                    escapeHtml((a && a.error) || 'no answer from the server')}</p></div>`;
                return;
            }
            const p = a.plan, s = a.sim, n = a.need, v = LAB_VERDICT[p.verdict];
            const line = (k, val, cls, why) => `<div class="fa-line${cls ? ' ' + cls : ''}">
                <span>${k}${labTip(why)}</span><b>${val}</b></div>`;
            const pct = x => fNum(x * 100, 0) + '%';
            const or = (val, d) => val == null ? '—' : fNum(val, d);
            const f = p.fixes;
            const fix = (k, val, text) => line(k, val != null ? text : 'not enough alone',
                                               val != null ? '' : 'dim');
            const loud = p.warnings.filter(w => w.level !== 'info');
            const soft = p.warnings.filter(w => w.level === 'info');
            host.innerHTML = `
                <div class="panel-head"><span class="panel-title">Result</span><span class="spacer"></span>
                    <span class="pill pill-${v[1]}">${v[0]}</span></div>
                <div class="lab-body">
                <div class="lab-big">${statRow(
                    stat(or(n.float, 0), 'float needed'),
                    stat(or(n.fees, 0), 'fees'),
                    stat(p.climb == null ? 'never' : '+' + fNum(p.climb, 2) + '%', 'payout at',
                         p.climb == null ? 'bad' : ''),
                    stat(or(p.score, 2), 'score',
                         p.score == null || p.score >= 2 ? 'good' : p.score > 1 ? 'warn' : 'bad'))}</div>
                ${n.enough == null ? '' : `<p class="${n.enough ? 'good' : 'bad'}">${n.enough
                    ? 'Your float is enough.'
                    : `Your float is short by ${fNum(n.float - a.profile.float_have, 0)}.`}</p>`}
                ${loud.map(w => `<div class="lab-warn ${w.level}"><b>${
                    escapeHtml(w.title)}</b>${info(w.why)}</div>`).join('')}
                ${soft.length ? `<div class="lab-infos">${soft.map(w =>
                    `<span class="chip">${escapeHtml(w.title)}${info(w.why)}</span>`).join('')}</div>` : ''}

                <h4>The money, step by step ${info('The clean run: every step passed first time. Passing costs the hedge, and that is added to what the next stage must win back.')}</h4>
                <div class="table-scroll"><table class="data-table lab-path">
                    <thead><tr><th>stage</th><th class="num">to win back</th><th class="num">K per 1%</th>
                        <th class="num">passing costs</th><th class="num">failing returns</th><th class="num">pass chance</th></tr></thead>
                    <tbody>${p.rows.map(r => `<tr><td class="lead">${r.name}</td>
                        <td class="num">${fNum(r.owed_in, 0)}</td><td class="num">${labK(r.k, r.k_last, r.strikes)}</td>
                        <td class="num bad">−${fNum(r.cost, 0)}</td><td class="num good">+${fNum(r.fail_returns, 0)}</td>
                        <td class="num">${pct(r.chance)}</td></tr>`).join('')}
                    <tr><td class="lead">Funded</td><td class="num">${fNum(p.owed, 0)}</td>
                        <td class="num">${labK(p.k_funded, p.k_funded_last, p.climb == null ? 0 : p.funded_strikes)}</td>
                        <td class="num bad">${p.funded_cost == null ? '—' : '−' + fNum(p.funded_cost, 0)}</td>
                        <td class="num good">+${fNum(p.owed * a.profile.hedge_ratio, 0)}</td>
                        <td class="num">${p.funded_chance == null ? '—' : pct(p.funded_chance)}</td></tr></tbody></table></div>
                ${line('Each 1% funded pays you', '+' + fNum(p.pays, 0), 'good')}
                ${line('Each 1% funded costs the hedge', '−' + fNum(p.costs, 0)
                    + (p.funded_strikes && p.climb != null ? ' → ' + fNum(p.costs * p.k_funded_last / p.k_funded, 0) : ''), 'bad',
                    p.funded_strikes ? 'It rises each time K is re-struck on a higher line.' : '')}
                ${line('Break-even climb', p.break_even == null ? 'never' : '+' + fNum(p.break_even, 2) + '%', p.break_even == null ? 'bad' : '')}
                ${p.float_clean == null ? '' : line('Float, clean run', fNum(p.eval_cost, 0) + ' + '
                    + fNum(p.funded_cost, 0) + ' = ' + fNum(p.float_clean, 0), '',
                    'The hedge losses of passing every step and climbing to the payout. Nothing is added.')}
                ${p.payout == null ? '' : line('First payout', '+' + fNum(p.payout, 0), 'good')}
                ${p.net == null ? '' : line('Left after a clean run', fSigned(p.net), '', 'After the fee and every hedge loss. You also keep the funded account.')}

                <h4>Stress test ${info([['chains', fNum(s.chains, 0)],
                    'Each chain buys challenges until one graduates, trading with no edge unless you typed a win rate. It includes choppy days, deaths after a climb, trailing lines, daily limits, and floating losses on the hedge.'])}</h4>
                ${line('Chains that graduate', pct(s.graduated), s.graduated < 0.9 ? 'bad' : 'good')}
                ${line('Challenges bought, on average', fNum(s.attempts, 1))}
                ${line('Float used: typical', fNum(s.float_p50, 0))}
                ${line('Float used: 1 in 20', fNum(s.float_p95, 0))}
                ${line('Float used: 1 in 100', fNum(s.float_p99, 0))}
                ${line('Float and fees together: 1 in 100', fNum(s.capital_p99, 0), '', 'All the money that can be out at once, fees included.')}
                ${line('Average result', fSigned(s.net_mean), s.net_mean < 0 ? 'bad' : '')}
                ${line('Worst 1 in 20', fSigned(s.net_p05))}
                ${line('Chains ending at a loss', pct(s.lost), s.lost > 0.1 ? 'bad' : '')}
                ${line('Not returned by a death: 1 in 20', fNum(s.hole_p95, 0), '', 'Money a failed account leaves owed, carried into the next challenge.')}
                ${line('Days to graduate', or(s.days_p50, 0))}

                <h4>What to look for ${info('Changing one rule and leaving the rest. It says when the payout becomes reachable on paper; the stress test still has the last word.')}</h4>
                ${f.works ? line('On paper', 'works as it is', 'good') : line('On paper', 'does not work', 'bad')}
                ${fix('Fee at most', f.max_fee, '$' + fNum(f.max_fee, 0))}
                ${fix('Funded max loss at least', f.min_funded_mll, fNum(f.min_funded_mll, 2) + '%')}
                ${fix('Split at least', f.min_split, fNum(f.min_split, 0) + '%')}
                ${a.profile.steps.length ? fix('Challenge max loss at least', f.min_step_mll, fNum(f.min_step_mll, 2) + '%')
                    + fix('Targets at most', f.max_target_share,
                        a.profile.steps.map(x => fNum(x.target * f.max_target_share, 1) + '%').join(' then ')) : ''}

                <h4>The formula</h4>
                <div class="lab-formula"><code>score = (size × split × funded max loss) ÷ (g × to win back)</code>
                <code>to win back = fee × (1 + g × target ÷ max loss), once per step</code>
                ${p.dynamic ? `<code>trailing: K = owed now ÷ (room × (1 − friction)), re-struck each time the line moves</code>
                <code>trailing: to win back = fee × (1 + g × gain ÷ room), once per winning ${
                    a.profile.steps.concat([a.profile.funded]).some(x => x.dd === 'intraday' || x.dd === 'close') ? 'trade' : 'day'}</code>` : ''}
                <code>g = (1 + friction) ÷ (1 − friction) = ${fNum(p.g, 3)}</code></div>
                ${line('About 2 or more', 'works', 'good')}${line('1 to 2', 'payout is too far')}${line('1 or less', 'can never pay', 'bad')}
                </div>`;
        }

        function labChanged() {
            labDirty = true;
            labAns = null;                  // the answer on screen is not for this
            clearTimeout(labTimer);
            labTimer = setTimeout(labJudge, 300);
        }
        document.getElementById('lab-form').addEventListener('input', e => {
            const el = e.target, path = el.dataset.labF;
            if (!path) return;
            let at = labP;
            const keys = path.split('.');
            keys.slice(0, -1).forEach(k => { at = at[k]; });
            const last = keys[keys.length - 1];
            at[last] = el.type === 'checkbox' ? (el.checked ? 1 : 0)
                : ['name', 'dd', 'dll_breach', 'consistency_basis'].includes(last) ? el.value
                : el.value === '' ? 0 : Number(el.value);
            if (last === 'dd') labForm();
            labChanged();
        });
        document.getElementById('lab-form').addEventListener('change', e => {
            if (!e.target.dataset.labSteps) return;
            const n = Number(e.target.value);
            while (labP.steps.length < n) {
                labP.steps.push(labCopy(labP.steps[labP.steps.length - 1]
                    || lab.default.steps[0]));
            }
            labP.steps.length = n;
            labForm();
            labChanged();
        });
        document.getElementById('lab-form').addEventListener('submit',
            e => e.preventDefault());
        async function labSave() {
            const out = await post('/firmlab/save',
                { profile: labP, profile_id: labId });
            if (!out || !out.ok) return;
            labId = out.profile_id;
            labDirty = false;
            toast('Product saved', 'good');
            await labOpen();
            labForm();
        }
        document.getElementById('lab-form').addEventListener('click', async e => {
            const b = e.target.closest('[data-lab-act]');
            if (!b) return;
            if (b.dataset.labAct === 'save') { labSave(); return; }
            if (b.dataset.labAct === 'copy') {
                labLoad(Object.assign(labCopy(labP), { name: labP.name + ' copy' }), null);
                labDirty = true;
                return;
            }
            const ans = labAns;
            if (!ans) { toast('Wait for the result first', 'bad'); return; }
            const stop = ans.plan.warnings.filter(w => w.level === 'bad')
                .map(w => '• ' + w.title);
            if (ans.plan.dynamic) stop.push('• The live hedge does not re-strike K yet, '
                + 'so a death after a climb returns less than you spent');
            if (stop.length && !await yes('Use it anyway?\n\n' + stop.join('\n'))) return;
            openFirm(null);
            const form = document.getElementById('form-firm');
            Object.entries(ans.firm).forEach(([k, val]) => {
                if (form.elements[k] && val !== null) form.elements[k].value = val;
            });
            form.elements.firm_id.value = ans.profile.name.toLowerCase()
                .replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
            document.getElementById('firm-steps').value =
                ans.profile.steps.length > 1 ? '2' : '1';
            applyFirmSteps();
        });
        async function labLeave() {
            return !labDirty
                || yes('Leave without saving?\n\nYour changes to this product are not saved.');
        }
        document.getElementById('lab-list').addEventListener('click', async e => {
            const del = e.target.closest('[data-lab-del]');
            if (del) {
                if (!await yes('Delete this product?\n\nOnly the rules saved here. Firms and accounts are not touched.')) return;
                const out = await post(`/firmlab/${del.dataset.labDel}/delete`, {});
                if (out) {
                    if (Number(del.dataset.labDel) === labId) { labId = null; labForm(); }
                    labOpen();
                }
                return;
            }
            const row = e.target.closest('[data-lab]');
            const x = row && lab.profiles.find(q => q.profile_id === Number(row.dataset.lab));
            if (x && await labLeave()) labLoad(x.profile, x.profile_id);
        });
        document.getElementById('lab-new').addEventListener('click', async () => {
            if (lab && await labLeave()) labLoad(labFresh(lab.default), null);
        });
        document.getElementById('lab-template').addEventListener('change', async e => {
            const x = e.target.value !== '' && lab && lab.templates[Number(e.target.value)];
            e.target.value = '';
            if (x && await labLeave()) labLoad(labFresh(x), null);
        });

        // ---- trade & hedge history ----------------------------------------
        /* Its own endpoint and its own clock: the record only grows, and a
           table that redraws every two seconds cannot be read. */
        const FT_STATUS = {
            hedged: ['hedged', 'good'], open: ['open', ''],
            hedge_open: ['hedge still open', 'warn'], token: ['day-count', ''],
            refused: ['refused', 'bad'], unhedged: ['unhedged', 'bad'],
            unmeasured: ['hedge not measured', 'warn'],
            never_filled: ['never filled', ''], resting: ['resting order', ''],
        };
        const FT_EXIT = { sl: 'SL', tp: 'TP', stop_out: 'stop-out',
            manual: 'manual', master_close: 'manual', expert: 'expert' };
        const FT_DASH = '<span class="unset">—</span>';
        const FT_PAGE = 50;
        const ftOpen = new Set();
        let ftOffset = 0, ftSeq = 0, ftAt = 0, ftLast = null;

        const ftVal = (v, d = 2) => v == null ? FT_DASH : fNum(v, d);
        const ftMoney = (v, approx) => v == null ? FT_DASH
            : `<span class="${v < 0 ? 'bad' : v > 0 ? 'good' : ''}"${approx
                ? ' title="The last floating figure before it closed. The settled result has not been reported."' : ''}>${
                approx ? '~' : ''}${v > 0 ? '+' : ''}${fNum(v, 2)}</span>`;
        const ftPair = (a, b, sep) => a == null && b == null ? FT_DASH
            : `${ftVal(a)} <span class="hint">${sep}</span> ${ftVal(b)}`;
        const ftPct = v => v == null ? FT_DASH : fNum(v, 2) + '%';
        const ftCard = (title, body, hint) => `<div class="glass-panel metric-card">
            <div class="metric-title">${title}</div>
            <div class="${body.includes('stat-row') ? '' : 'metric-value'}">${body}</div>
            <div class="hint">${hint}</div></div>`;
        const ftKey = r => `${r.account_id}:${r.prop.ticket}`;

        function ftRow(r) {
            const p = r.prop, h = r.hedge, approx = p.source === 'floating';
            const [label, tone] = FT_STATUS[r.status] || [r.status, ''];
            const cell = (name, html, cls = '') =>
                `<td class="${cls}" data-label="${name}">${html}</td>`;
            const open = ftOpen.has(ftKey(r));
            return `<tr class="ft-row${open ? ' open' : ''}" data-key="${ftKey(r)}" tabindex="0" aria-expanded="${open}">
                ${cell('when', fmtWhen(r.closed_at || r.opened_at) || FT_DASH, 'hint')}
                ${cell('account', (r.account_id == null ? FT_DASH : '#' + r.account_id)
                    + (r.stage ? ` <span class="hint">${escapeHtml(r.stage)}</span>` : ''), 'lead')}
                ${cell('symbol', escapeHtml(r.symbol || '—'))}
                ${cell('side', escapeHtml(p.side || '—'), 'ft-edge')}
                ${cell('prop lots', ftVal(p.lots), 'num ft-wide')}
                ${cell('prop net', ftMoney(p.net, approx), 'num')}
                ${cell('R', p.r == null ? FT_DASH : fNum(p.r, 2) + 'R', 'num')}
                ${cell('hedge lots', ftVal(h.lots), 'num ft-edge ft-wide')}
                ${cell('hedge net', ftMoney(h.net), 'num')}
                ${cell('combined', ftMoney(r.combined, r.combined_approx), 'num ft-edge')}
                ${cell('status', `<span class="ft-status ${tone}">${label}</span>`)}
            </tr>` + (open ? ftDetail(r) : '');
        }

        function ftDetail(r) {
            const p = r.prop, h = r.hedge;
            const SRC = { copier: 'settled deal (copier)', agent: 'settled deal (agent)',
                floating: 'last floating figure — approximate', deal: 'settled deal',
                position: 'read before the close — approximate' };
            const line = (k, v) => `<div><dt>${k}</dt><dd>${v}</dd></div>`;
            const when = v => v ? fmtWhen(v) : FT_DASH;
            const ms = v => v == null ? FT_DASH : fNum(v, 0) + ' ms';
            const moves = p.mods.map(m => `<li><span class="hint">${when(m.at)}</span>
                SL ${ftVal(m.sl)} · TP ${ftVal(m.tp)}${m.price == null ? '' : ' · ' + ftVal(m.price)}</li>`).join('');
            const parts = p.partials.map(x => `<li><span class="hint">${when(x.at)}</span>
                ${ftVal(x.lots)} lots</li>`).join('');
            return `<tr class="ft-detail"><td colspan="11"><div class="ft-cols">
                <section><h4>Prop</h4><dl>
                    ${line('ticket', p.ticket ?? FT_DASH)}${line('side', escapeHtml(p.side || '—'))}
                    ${line('in → out', ftPair(p.entry, p.exit, '→'))}${line('SL / TP', ftPair(p.sl, p.tp, '/'))}${line('order', escapeHtml(r.order_type || '—'))}
                    ${line('opened', when(p.opened_at))}${line('closed', when(p.closed_at))}
                    ${line('opening SL / TP', ftPair(p.sl_open, p.tp_open, '/'))}
                    ${line('gross', ftMoney(p.gross))}${line('commission', ftVal(p.commission))}
                    ${line('swap', ftVal(p.swap))}${line('net', ftMoney(p.net, p.source === 'floating'))}
                    ${line('exit', p.reason ? escapeHtml(FT_EXIT[p.reason] || p.reason) : FT_DASH)}
                    ${line('P&amp;L source', SRC[p.source] || FT_DASH)}</dl></section>
                <section><h4>Hedge</h4><dl>
                    ${line('ticket', h.ticket ?? FT_DASH)}${line('side', escapeHtml(h.side || '—'))}
                    ${line('in → out', ftPair(h.entry, h.exit, '→'))}${line('SL / TP', ftPair(h.sl, h.tp, '/'))}${line('gross', ftMoney(h.gross))}
                    ${line('cost', ftVal(h.cost))}${line('net', ftMoney(h.net))}
                    ${line('of it, after the prop closed', ftMoney(h.runon || null))}
                    ${line('basis', r.basis_points == null ? FT_DASH : fNum(r.basis_points, 0) + ' pts')}
                    ${line('offset / plan', `${ftPct(r.offset_pct)} / ${ftPct(r.planned_pct)}`)}
                    ${line('K', ftVal(r.k))}${line('seen after', ms(h.detect_ms))}
                    ${line('filled after', ms(h.fill_ms))}${line('P&amp;L source', SRC[h.source] || FT_DASH)}</dl></section>
                <section><h4>History</h4>
                    ${moves ? `<p class="hint">SL / TP changes</p><ul>${moves}</ul>` : ''}
                    ${parts ? `<p class="hint">Partial closes</p><ul>${parts}</ul>` : ''}
                    ${!moves && !parts ? '<p class="hint">no changes after entry</p>' : ''}
                    ${r.note ? `<p class="hint">Note</p><p>${escapeHtml(r.note)}</p>` : ''}</section>
            </div></td></tr>`;
        }

        function ftFill(id, values, all, text) {
            const el = document.getElementById(id), sig = values.join('|');
            if (el.dataset.sig === sig) return;
            el.dataset.sig = sig;
            const keep = el.value;
            el.innerHTML = `<option value="">${all}</option>` + values.map(v =>
                `<option value="${escapeHtml(String(v))}">${escapeHtml(text ? text(v) : String(v))}</option>`).join('');
            el.value = keep;
        }

        function ftDraw(d) {
            ftFill('ft-account', d.accounts, 'every account', v => 'account ' + v);
            ftFill('ft-stage', d.stages, 'every stage');
            ftFill('ft-symbol', d.symbols, 'every symbol');
            ftFill('ft-status', d.statuses, 'hedged and open',
                   v => (FT_STATUS[v] || [v])[0]);
            const t = d.totals, by = t.by_status;
            const problems = (by.unhedged || 0) + (by.refused || 0);
            document.getElementById('ft-stats').innerHTML =
                ftCard('Trades', statRow(stat(t.trades, 'trades'),
                        stat(by.hedged || 0, 'hedged'),
                        stat(problems, 'unhedged', problems ? 'bad' : '')),
                     t.hedge_unmeasured ? `${t.hedge_unmeasured} hedge result(s) not measured` : 'under these filters')
                + ftCard('Prop net', ftMoney(t.prop_net, t.prop_approx > 0),
                     `${t.prop_won} won of ${t.prop_measured}`
                     + (t.prop_approx ? ` · ${t.prop_approx} approximate` : ''))
                + ftCard('Hedge net', ftMoney(t.hedge_net),
                     `${t.hedge_measured} settled · after costs`)
                + ftCard('Offset', ftPct(t.offset_pct),
                     `planned ${t.planned_pct == null ? '—' : fNum(t.planned_pct, 2) + '%'} · weighted by trade size`);
            document.getElementById('ft-rows').innerHTML = d.trades.length
                ? d.trades.map(ftRow).join('')
                : '<tr><td colspan="11" class="hint">no trades match these filters</td></tr>';
            const from = d.total ? d.offset + 1 : 0, to = Math.min(d.offset + d.limit, d.total);
            const hid = Object.entries(d.hidden).map(([s, n]) =>
                `${n} ${(FT_STATUS[s] || [s])[0]}`).join(', ');
            document.getElementById('ft-foot').innerHTML =
                `<button class="btn small" data-step="-1"${d.offset ? '' : ' disabled'}>‹ newer</button>
                 <button class="btn small" data-step="1"${to >= d.total ? ' disabled' : ''}>older ›</button>
                 <span>showing ${from}–${to} of ${d.total}, newest first${hid ? ` · hidden: ${hid}` : ''}</span>`;
        }

        // ---- Portfolio: every open account on one table ------------------
        let pfAt = 0, pfSeq = 0;
        const PF_STATE = {
            won: ['target reached', 'good'], lost: ['past the line', 'bad'],
        };
        function pfState(r) {
            if (r.ended && PF_STATE[r.ended]) return PF_STATE[r.ended];
            if (r.lock) return ['held', 'warn'];
            if (r.open) return [`${r.open} open`, 'good'];
            return ['trading', ''];
        }
        const pfPct = (v, cls) => v == null ? FT_DASH
            : `<span class="${cls || ''}">${fNum(v, 2)}%</span>`;
        function pfRow(r) {
            const [word, tone] = pfState(r);
            const day = r.daily_status === 'breached'
                ? `<span class="bad" title="worst point ${fNum(r.daily_worst_pct, 2)}% down today">LOST</span>`
                : r.daily_used == null ? FT_DASH
                : `<span class="${r.daily_used >= 0.7 ? 'bad' : r.daily_used >= 0.5 ? 'warn' : ''}">${
                    Math.round(r.daily_used * 100)}%</span>`;
            const trades = `${r.trades} <span class="hint">· ${r.hedged} · </span>`
                + `<span class="${r.refused ? 'bad' : 'hint'}">${r.refused}</span>`;
            const hedge = `<span title="${r.runon_pnl ? 'after the prop closed: '
                + fNum(r.runon_pnl, 2) : 'nothing ran on'}">${ftMoney(r.hedge_pnl)}</span>`;
            return `<tr class="pfo-row pfo-${tone || 'plain'}" data-id="${r.account_id}" tabindex="0">
                <td><b>#${r.account_id}</b> <span class="hint">${escapeHtml(r.login || '')}</span></td>
                <td>${escapeHtml(r.stage || '')}</td>
                <td><span class="pfo-pill ${tone}" title="${escapeHtml(r.lock || '')}">${word}</span></td>
                <td class="num ft-edge">${fNum(r.balance, 2)}</td>
                <td class="num${r.equity !== r.balance ? (r.equity > r.balance ? ' good' : ' bad') : ''}"
                    title="floating ${fNum(r.equity - r.balance, 2)}">${fNum(r.equity, 2)}</td>
                <td class="num">${ftMoney(r.pnl)} <span class="hint">${fNum(r.pnl_pct, 2)}%</span></td>
                <td class="num">${pfPct(r.to_target_pct, r.to_target_pct === 0 ? 'good' : '')}</td>
                <td class="num">${pfPct(r.to_fail_pct, r.to_fail_pct === 0 ? 'bad'
                    : r.to_fail_pct < 2 ? 'warn' : '')}</td>
                <td class="num">${day}</td>
                <td class="num ft-edge">${pfPct(r.risk_pct)}</td>
                <td class="num">${trades}</td>
                <td class="num">${hedge}</td>
                <td class="num ft-edge">${fNum(r.sunk, 2)}</td>
                <td class="num">${fNum(r.recovered, 2)}</td>
                <td class="num">${ftMoney(r.net_if_fails)}</td>
            </tr>`;
        }
        function pfDraw(d) {
            const t = d.totals, b = d.bankroll || {};
            document.getElementById('pf-stats').innerHTML =
                ftCard('Accounts', statRow(stat(t.accounts, 'open'),
                        stat(t.passed, 'at target', t.passed ? 'good' : ''),
                        stat(t.failed, 'past the line', t.failed ? 'bad' : ''),
                        stat(t.held, 'held', t.held ? 'warn' : '')),
                     `${t.trades} trades · ${t.hedged} hedged · ${t.refused} refused`)
                // Four cards, one per question: the prop books, the cover,
                // the money behind both. Balance and equity are one fact
                // (equity is balance plus what is open), and the hedge's
                // result and what it would return are two halves of one.
                + ftCard('Prop accounts', statRow(
                        stat(fNum(t.balance, 2), 'balance'),
                        stat(ftMoney(t.pnl), 'P&amp;L')),
                     `equity ${fNum(t.equity, 2)} · ${fNum(t.pnl_pct, 2)}% on ${fNum(t.start, 0)}`)
                + ftCard('Hedge', statRow(
                        stat(ftMoney(t.hedge_pnl), 'P&amp;L'),
                        stat(ftMoney(t.net_if_fails), 'net if all fail')),
                     `recovers ${fNum(t.recovered, 2)} of ${fNum(t.sunk, 2)} sunk`)
                + ftCard('Bankroll', statRow(
                        stat(ftMoney(b.net), 'net'),
                        stat(fNum(b.in_hedge_accounts, 2), 'hedge float')),
                     `${fNum(b.fees_paid, 2)} paid in fees`);
            document.getElementById('pf-rows').innerHTML = d.rows.length
                ? d.rows.map(pfRow).join('')
                : '<tr><td colspan="15" class="hint">no open accounts</td></tr>';
            document.getElementById('pf-foot').innerHTML = d.rows.length
                ? `<tr class="pfo-total"><td colspan="3"><b>Total</b> <span class="hint">${t.accounts} accounts</span></td>
                    <td class="num ft-edge">${fNum(t.balance, 2)}</td>
                    <td class="num">${fNum(t.equity, 2)}</td>
                    <td class="num">${ftMoney(t.pnl)} <span class="hint">${fNum(t.pnl_pct, 2)}%</span></td><td colspan="4"></td>
                    <td class="num">${t.trades} <span class="hint">· ${t.hedged} · ${t.refused}</span></td>
                    <td class="num">${ftMoney(t.hedge_pnl)}</td>
                    <td class="num ft-edge">${fNum(t.sunk, 2)}</td>
                    <td class="num">${fNum(t.recovered, 2)}</td>
                    <td class="num">${ftMoney(t.net_if_fails)}</td></tr>` : '';
        }
        async function renderPortfolio() {
            const mine = ++pfSeq;
            pfAt = Date.now();
            try {
                const d = await getJSON('/factory/portfolio');
                if (mine === pfSeq) pfDraw(d);
            } catch (e) {
                console.error('portfolio failed:', e);
                if (mine === pfSeq) document.getElementById('pf-rows').innerHTML =
                    '<tr><td colspan="15" class="bad">could not load the portfolio</td></tr>';
            }
        }
        function maybeRenderPortfolio(force) {
            if (factorySub !== 'portfolio') return;
            if (force || Date.now() - pfAt > 8000) renderPortfolio();
        }
        // A row opens that account on Now, where its buttons are.
        function pfOpen(e) {
            const tr = e.target.closest('.pfo-row');
            if (!tr || (e.type === 'keydown' && e.key !== 'Enter')) return;
            showFactorySub('now');
            focusLineage(Number(tr.dataset.id));
        }
        document.getElementById('pf-rows').addEventListener('click', pfOpen);
        document.getElementById('pf-rows').addEventListener('keydown', pfOpen);

        async function renderTrades() {
            const mine = ++ftSeq;
            ftAt = Date.now();
            const q = new URLSearchParams({ limit: FT_PAGE, offset: ftOffset });
            for (const [id, name] of [['ft-account', 'account_id'], ['ft-stage', 'stage'],
                    ['ft-symbol', 'symbol'], ['ft-status', 'status'],
                    ['ft-since', 'since'], ['ft-until', 'until']]) {
                const v = document.getElementById(id).value;
                if (v) q.set(name, v);
            }
            try {
                const d = await getJSON('/factory/trades?' + q);
                if (mine !== ftSeq) return;
                ftLast = d;
                ftDraw(d);
            } catch (e) {
                console.error('trades failed:', e);
                if (mine === ftSeq && !ftLast) document.getElementById('ft-rows').innerHTML =
                    '<tr><td colspan="11" class="bad">could not load the trades</td></tr>';
            }
        }
        function maybeRenderTrades(force) {
            if (factorySub !== 'trades') return;
            if (force || Date.now() - ftAt > 10000) renderTrades();
        }
        const FT_FILTERS = ['ft-account', 'ft-stage', 'ft-symbol', 'ft-status', 'ft-since', 'ft-until'];
        // "Clear filters" shows only while something is narrowed.
        function ftFiltered() {
            const on = FT_FILTERS.some(id => {
                const el = document.getElementById(id);
                return el.tagName === 'SELECT' ? el.selectedIndex > 0 : !!el.value;
            });
            document.getElementById('ft-clear').hidden = !on;
        }
        for (const id of FT_FILTERS) {
            document.getElementById(id).addEventListener('change', () => {
                ftOffset = 0; ftFiltered(); renderTrades(); });
        }
        document.getElementById('ft-clear').addEventListener('click', () => {
            for (const id of FT_FILTERS) {
                const el = document.getElementById(id);
                if (el.tagName === 'SELECT') el.selectedIndex = 0; else el.value = '';
            }
            ftOffset = 0; ftFiltered(); renderTrades();
        });
        document.getElementById('ft-foot').addEventListener('click', (e) => {
            const step = e.target.dataset?.step;
            if (!step) return;
            ftOffset = Math.max(0, ftOffset + Number(step) * FT_PAGE);
            renderTrades();
        });
        function ftToggle(row) {
            const key = row.dataset.key;
            ftOpen.has(key) ? ftOpen.delete(key) : ftOpen.add(key);
            if (ftLast) ftDraw(ftLast);
            document.querySelector(`#ft-rows [data-key="${key}"]`)?.focus();
        }
        document.getElementById('ft-rows').addEventListener('click', (e) => {
            const row = e.target.closest('.ft-row');
            if (row && !String(window.getSelection())) ftToggle(row);
        });
        document.getElementById('ft-rows').addEventListener('keydown', (e) => {
            const row = e.target.closest('.ft-row');
            if (row && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); ftToggle(row); }
        });

        wireSubtabs('factory', showFactorySub);
        // A reload comes back to the sub-tab you were on: the panel shown
        // and the name every renderer checks have to agree from the start.
        showFactorySub(factorySub);

        /* GUARDRAILS. Each sub renders on its own clock -- see `refreshFleet`,
           where News is deliberately exempt from the version gate because its
           countdown moves when nothing else does. */
        /* ----------------------------------------------------------------
           THE AUDIT LOG.

           **A DIFF, NOT TWO JSON BLOBS.** `before_json` and `after_json`
           are whole objects and most of an entry is unchanged keys; a
           row that prints both makes the reader find the difference by
           eye, which on a table about money is where mistakes are made.
           Only the keys that MOVED are shown, as `key: old -> new`.

           It is NOT on the 2-second poll. The log only changes when
           somebody acts, and a table that reorders under the cursor
           while you are reading it is the thing this page is for
           avoiding. It loads when the tab opens and on the filters.
        ---------------------------------------------------------------- */
        /* Typing in a search box must not be one request per keystroke.
           There is no debounce in this file yet and this is the first
           free-text filter on it, so here is one, local to the audit
           tab rather than bolted onto the global helpers. */
        function debounce(fn, ms) {
            let timer = null;
            return (...args) => {
                clearTimeout(timer);
                timer = setTimeout(() => fn(...args), ms);
            };
        }

        /* The fleet's own name. Loaded when Guardrails opens rather
           than on the 2-second poll: it changes when somebody types it,
           and a field that rewrites itself under the cursor is the bug
           the fleet table's selects already guard against. */
        async function renderOperator() {
            const box = document.getElementById('operator-id');
            if (!box || box === document.activeElement) return;
            const d = await getJSON('/control/operator');
            if (d) box.value = d.operator_id || '';
        }
        const opSave = document.getElementById('btn-operator-save');
        if (opSave) opSave.addEventListener('click', async () => {
            const box = document.getElementById('operator-id');
            const r = await post('/control/operator',
                                 { operator_id: box.value.trim() });
            if (r && r.ok !== false) {
                toast(r.operator_id
                    ? `this fleet now reports as ${r.operator_id}`
                    : 'name cleared', 'good');
            }
        });

        /* Seed firms from the config files. It ADDS what is missing and
           leaves what is there -- `firm_import` is an upsert of rows the
           operator has already written down, not a sync that could
           silently move a fail line an account is being judged on. */
        const impFirms = document.getElementById('btn-import-firms');
        if (impFirms) impFirms.addEventListener('click', async () => {
            if (!await confirmDialog('Import firms from config?',
                    'Reads tradesync/config/firms/*.yaml and adds any firm '
                    + 'that is not on file yet.\n\nExisting firms are left '
                    + 'exactly as they are: the numbers your accounts are '
                    + 'measured against do not move because a file says '
                    + 'something else.')) return;
            const r = await post('/control/firms/import', {});
            if (r && r.ok !== false) {
                const got = (r.imported || []).length;
                const miss = (r.skipped || []).length;
                toast(
                    got ? `${got} firm(s) imported`
                        + (miss ? `, ${miss} file(s) skipped as incomplete` : '')
                        : (miss ? `nothing imported — ${miss} file(s) are `
                                + `missing required numbers`
                                : 'every firm in config is already on file'),
                    got ? 'good' : (miss ? 'warn' : 'info'));
                renderFleet();
            }
        });

        let auditOffset = 0;
        const AUDIT_PAGE = 50;

        function auditDiff(beforeJson, afterJson) {
            let a, b;
            try { a = beforeJson ? JSON.parse(beforeJson) : null; } catch (e) { a = null; }
            try { b = afterJson ? JSON.parse(afterJson) : null; } catch (e) { b = null; }
            /* Not objects (or unparseable) -> show what there is rather
               than nothing. An entry whose detail will not parse is still
               evidence, and swallowing it would be the quiet failure this
               whole tab exists to end. */
            if ((a && typeof a !== 'object') || (b && typeof b !== 'object')
                || (!a && !b)) {
                const raw = afterJson || beforeJson || '';
                return raw ? `<span class="hint">${escapeHtml(raw.slice(0, 160))}</span>` : '';
            }
            const keys = [...new Set([...Object.keys(a || {}), ...Object.keys(b || {})])];
            const show = (v) => v === undefined ? '—'
                : (v === null ? 'null'
                : (typeof v === 'object' ? JSON.stringify(v) : String(v)));
            const moved = keys.filter(k => show(a?.[k]) !== show(b?.[k]));
            /* Nothing moved, but something was recorded: an operation
               whose detail is a statement rather than a change (a fee, a
               count, a reason). Print it, or the row reads as empty. */
            const pick = moved.length ? moved : keys;
            if (!pick.length) return '';
            return pick.slice(0, 8).map(k => {
                const from = show(a?.[k]), to = show(b?.[k]);
                if (!moved.length) {
                    return `<span class="hint">${escapeHtml(k)}</span> ${escapeHtml(from)}`;
                }
                return `<span class="hint">${escapeHtml(k)}</span> `
                     + `<span class="bad">${escapeHtml(from)}</span> &rarr; `
                     + `<span class="good">${escapeHtml(to)}</span>`;
            }).join('<br>') + (pick.length > 8
                ? `<br><span class="hint">…and ${pick.length - 8} more</span>` : '');
        }

        async function renderAudit() {
            const q = document.getElementById('audit-q');
            const actorSel = document.getElementById('audit-actor');
            const actionSel = document.getElementById('audit-action');
            if (!q) return;
            const params = new URLSearchParams({
                limit: AUDIT_PAGE, offset: auditOffset });
            if (q.value.trim()) params.set('q', q.value.trim());
            if (actorSel.value) params.set('actor', actorSel.value);
            if (actionSel.value) params.set('action', actionSel.value);
            const d = await getJSON('/control/audit?' + params.toString());
            if (!d) return;

            /* The facets come from the WHOLE log, not the filtered slice,
               so a filter can always be undone. Rebuilt only when the set
               changes, or picking one would reset it under the cursor. */
            for (const [sel, list, label] of [[actorSel, d.actors, 'every actor'],
                                              [actionSel, d.actions, 'every action']]) {
                const sig = (list || []).join(',');
                if (sel.dataset.sig !== sig) {
                    sel.dataset.sig = sig;
                    const keep = sel.value;
                    sel.innerHTML = `<option value="">${label}</option>`
                        + (list || []).map(v =>
                            `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`).join('');
                    sel.value = keep;
                }
            }

            const rows = d.audit || [];
            document.getElementById('audit-rows').innerHTML = rows.length
                ? rows.map(r => `<tr>
                    <td class="hint">${escapeHtml((r.at_ts || '').slice(0, 19).replace('T', ' '))}</td>
                    <td>${escapeHtml(r.actor || '—')}</td>
                    <td class="lead">${escapeHtml(r.action || '')}</td>
                    <td>${r.subject_type
                        ? escapeHtml(r.subject_type) + ' '
                          + '<b>' + escapeHtml(String(r.subject_id ?? '')) + '</b>'
                        : '<span class="unset">—</span>'}</td>
                    <td>${auditDiff(r.before_json, r.after_json)}</td>
                  </tr>`).join('')
                : '<tr><td colspan="5" class="hint">nothing matches</td></tr>';

            const from = d.total ? auditOffset + 1 : 0;
            const to = Math.min(auditOffset + AUDIT_PAGE, d.total || 0);
            document.getElementById('audit-count').textContent =
                `showing ${from}–${to} of ${d.total || 0}, newest first`;
            document.getElementById('audit-newer').disabled = auditOffset <= 0;
            document.getElementById('audit-older').disabled = to >= (d.total || 0);
        }

        for (const id of ['audit-q', 'audit-actor', 'audit-action']) {
            const el = document.getElementById(id);
            if (el) el.addEventListener(id === 'audit-q' ? 'input' : 'change',
                                        debounce(() => { auditOffset = 0; renderAudit(); }, 250));
        }
        const auditNewer = document.getElementById('audit-newer');
        if (auditNewer) auditNewer.addEventListener('click', () => {
            auditOffset = Math.max(0, auditOffset - AUDIT_PAGE); renderAudit(); });
        const auditOlder = document.getElementById('audit-older');
        if (auditOlder) auditOlder.addEventListener('click', () => {
            auditOffset += AUDIT_PAGE; renderAudit(); });

        const GUARD_SUBS = ['alerts', 'news', 'channel', 'audit'];
        let guardSub = localStorage.getItem('tradesync_sub_guardrails') || 'alerts';
        function showGuardSub(name) {
            guardSub = showSub('guardrails', 'gsub-', GUARD_SUBS, name,
                (picked) => {
                    if (picked === 'audit') renderAudit();
                    if (picked === 'channel') renderOperator();
                });
            refreshFleet(true);
        }
        wireSubtabs('guardrails', showGuardSub);

        /* TERMINALS. Four unrelated panels were stacked on one scroll -- the
           box's terminals, three fleet totals, the table of what is
           reporting, and the whole trade linker. Picking a sub refreshes the
           one being shown: the terminals panel reads the filesystem on its
           own endpoint, so it has to be asked when it becomes visible rather
           than waiting up to four seconds for the next poll. */
        const TERMINAL_SUBS = ['box', 'live', 'trades'];
        let terminalsSub = localStorage.getItem('tradesync_sub_terminals') || 'box';
        function showTerminalsSub(name) {
            terminalsSub = showSub('terminals', 'tsub-', TERMINAL_SUBS, name,
                                   function (picked) {
                if (picked === 'box') refreshTerminals(true);
            });
        }
        wireSubtabs('terminals', showTerminalsSub);
        showTerminalsSub(terminalsSub);

        /* A count on the sub-tab, because a panel that is one click away is a
           panel nobody is looking at. These two are the exceptions on this tab:
           a failing preflight row means the next trade will not be hedged, and
           a refusal on a prop position that is STILL OPEN means one is unhedged
           right now. Both have to be visible from whichever sub-tab you are on.
           Zero hides -- a badge reading 0 teaches you to stop reading badges. */
        function setBadge(id, count, severity, why) {
            const el = document.getElementById(id);
            if (!el) return;
            el.textContent = count;
            el.className = 'badge' + (severity === 'warn' ? ' warn' : '');
            el.style.display = count ? '' : 'none';
            // A number on a tab has to say what it counts.
            el.title = count ? t(why || '') : '';
        }

        /* ONE BADGE FOR THE LOG TAB, fed from two renderers on two different
           clocks: refusals come with the 4-second `/factory/state` poll and the
           preflight rows with their own. So each side records its own count and
           the badge is the sum, with red winning -- otherwise whichever
           rendered last would wipe the other's number out.

           Two badges competing for the same glance is how both get ignored. */
        const logCounts = { refusals: 0, preflight: 0 };
        let logBad = { refusals: false, preflight: false };
        function setLogBadge(source, count, bad) {
            logCounts[source] = count || 0;
            logBad[source] = !!bad;
            const total = logCounts.refusals + logCounts.preflight;
            setBadge('badge-log', total,
                     (logBad.refusals || logBad.preflight) ? 'bad' : 'warn',
                     [logCounts.preflight ? `${logCounts.preflight} ${t('preflight checks need attention')}` : '',
                      logCounts.refusals ? `${logCounts.refusals} ${t('refused hedges')}` : '']
                         .filter(Boolean).join(' · '));
        }

        // ---- what the factory has raised about itself ----------------------
        let logAt = 0;
        async function maybeRenderLog(force) {
            if (factorySub !== 'log') return;
            if (!force && Date.now() - logAt < 20000) return;
            logAt = Date.now();
            try {
                const a = await getJSON('/alerts');
                renderFactoryAlerts(a.alerts || a || []);
            } catch (e) { console.error('factory alerts failed:', e); }
        }

        /* These had no home on this tab at all. `hedge_foreign_close`,
           `hedge_unmeasured`, `hedge_ledger_drift`, `hedge_account_new` and
           `factory_event_failed` are every one of them raised by this system
           about its own books, and they were only visible on the Safety tab
           mixed in with the ladder's -- so the conditions hardest to interpret
           were also the hardest to find. */
        const FACTORY_ALERT_KINDS = [
            'hedge_refused', 'hedge_unmeasured', 'hedge_ledger_drift',
            'hedge_daily_breach',
            'hedge_foreign_close', 'hedge_account_new', 'hedge_basis',
            'factory_event_failed', 'hedge_mandate_stale', 'hedge_agent_down'];

        const ALERT_WORDS = {
            hedge_refused: 'hedge refused', hedge_unmeasured: 'hedge result not measured',
            hedge_ledger_drift: 'books and broker disagree', hedge_daily_breach: 'daily loss line crossed',
            hedge_foreign_close: 'hedge closed outside the system', hedge_account_new: 'new hedge account found',
            hedge_basis: 'wide entry gap', factory_event_failed: 'an event could not be booked',
            hedge_mandate_stale: 'mandate out of date', hedge_agent_down: 'hedge agent down',
        };
        function renderFactoryAlerts(alerts) {
            const mine = (alerts || []).filter(
                a => FACTORY_ALERT_KINDS.includes(a.kind)
                     || String(a.kind || '').startsWith('hedge_'));
            /* Live first, then what cleared -- a condition that resolved is
               also an answer, and the clear is the only way to stop watching. */
            mine.sort((a, b) => (a.cleared_at ? 1 : 0) - (b.cleared_at ? 1 : 0)
                             || String(b.raised_at).localeCompare(String(a.raised_at)));
            const sev = { critical: 'bad', warn: 'warn', info: 'hint' };
            document.getElementById('factory-alerts').innerHTML = mine.slice(0, 40)
                .map(a => {
                    /* A sentence first; the raw fields behind a click. The
                       detail arrives as JSON text, and printing it as-is was
                       a column of braces with a scrollbar. */
                    let obj = a.detail;
                    if (typeof obj === 'string') {
                        try { obj = JSON.parse(obj); } catch (e) { /* plain text */ }
                    }
                    let sentence = a.summary || '', raw = '';
                    if (obj && typeof obj === 'object') {
                        if (!sentence) sentence = obj.note || obj.reason || obj.why || '';
                        raw = Object.entries(obj).filter(([k]) => k !== 'note')
                            .map(([k, v]) => `<div><dt>${escapeHtml(k.replace(/_/g, ' '))}</dt><dd>${
                                escapeHtml(typeof v === 'number' ? fNum(v, 2) : String(v))}</dd></div>`).join('');
                    } else if (!sentence) sentence = obj || '';
                    const detail = `<span>${escapeHtml(sentence || '—')}</span>${raw
                        ? `<details class="al-raw"><summary>${t('details')}</summary><dl>${raw}</dl></details>` : ''}`;
                    return '<tr' + (a.cleared_at ? ' class="dim"' : '') + '>'
                         + '<td>' + ((fmtWhen(a.raised_at) || a.raised_at) || '—') + '</td>'
                         + '<td class="' + (sev[a.severity] || '') + '" title="' + escapeHtml(a.kind) + '">'
                         + escapeHtml(t(ALERT_WORDS[a.kind] || String(a.kind || '').replace(/^hedge_/, '').replace(/_/g, ' '))) + '</td>'
                         + '<td>' + (a.account_id ? 'attempt ' + a.account_id
                                     : (a.node_id ? escapeHtml(a.node_id)
                                        : '<span class="hint">—</span>')) + '</td>'
                         + '<td class="num">' + (a.seen_count || 1) + '</td>'
                         + '<td>' + (a.cleared_at
                             ? '<span class="good">cleared</span>'
                             : '<span class="' + (sev[a.severity] || '') + '">live</span>')
                         + '</td>'
                         + '<td class="al-detail">' + detail + '</td>'
                         /* Only what is live: a cleared row has nothing left
                            to dismiss, and a button that does nothing is worse
                            than no button. */
                         + '<td>' + (a.cleared_at ? '' :
                             '<button class="act" data-act="clear-alert" data-key="'
                             + escapeHtml(a.dedupe_key || '')
                             + '" title="Dismiss this one. If the condition is still '
                             + 'true it raises again on the next check">✕</button>') + '</td>'
                         + '</tr>';
                }).join('');
            /* The same door as the Safety tab, because it is the same table.
               Re-assigned per render; `onclick` replaces rather than stacks. */
            document.getElementById('factory-alerts').onclick = async (event) => {
                const dismiss = event.target.closest('button[data-act="clear-alert"]');
                if (!dismiss) return;
                const result = await post('/control/alerts/clear',
                                          { dedupe_key: dismiss.dataset.key });
                if (!result) return;
                toast('dismissed ' + result.kind, 'good');
                maybeRenderLog(true);
            };
            document.getElementById('factory-alerts-empty').textContent =
                mine.length ? '' : 'nothing raised — this is the quiet state, '
                + 'not a missing feed';
        }

        // ---- the hedge accounts --------------------------------------------
        /* Its own endpoint and its own clock. The hedge account is not part of
           an attempt's journey -- it outlives every attempt and is the thing
           they are all paid for out of -- and a chart that can be zoomed needs
           more points than the 4-second poll can carry. */
        let hedgeAt = 0;
        let hedgePick = Number(localStorage.getItem('tradesync_hedge_pick')) || null;
        /* The suggestion currently on screen, so the button records the
           figure the operator READ rather than one re-fetched behind them.
           Re-checked against a fresh offer before anything is written. */
        let hedgeOffer = null;
        // Whether the detail dialog is up. The Vega chart inside it is the
        // expensive part and re-embedding it under the operator's cursor is
        // the thing the open-dialog rule exists to prevent, so the curve is
        // redrawn only when its spec actually changes.
        let hedgeOpen = false;
        let hedgeCurveStamp = null;

        async function maybeRenderHedge(force) {
            // TWO SUB-TABS DRAW FROM `/factory/hedge` now: Hedge draws the
            // accounts, Economics draws the bankroll cards off the same
            // payload. One fetch answers both; gating on 'hedge' alone left
            // the bankroll strip blank on a first visit to Economics.
            if (factorySub !== 'hedge' && factorySub !== 'economics') return;
            if (!force && Date.now() - hedgeAt < 20000) return;
            hedgeAt = Date.now();
            try { await renderHedge(); }
            catch (e) { console.error('hedge render failed:', e); }
        }

        const H_PILL = { active: 'running', discovered: 'warn', retired: 'gone' };

        async function renderHedge() {
            const d = await getJSON('/factory/hedge'
                                    + (hedgePick ? '?hedge_account_id=' + hedgePick : ''));
            if (!d) return;
            const accounts = d.accounts || [], sel = d.selected, b = d.bankroll || {};

            /* THE THREE POTS. Spendable cash, float at the broker, and the prop
               accounts -- which are NOT here, because that money is the firm's
               until a payout clears. */
            /* **FOUR CARDS BECOME ONE PANEL, AND THE FIGURES GET BIGGER
               RATHER THAN SMALLER.** These are the one thing on the Economics
               tab you act on today, so they keep headline type -- but they
               are four readings of ONE quantity (where the money is), and
               four separate boxes said they were four separate subjects.
               Across one panel they share a baseline, so the eye adds them up
               the way the arithmetic does: available plus float is total.

               The sentences under each card move to the footer, because three
               of the four needed no explanation at all and the fourth -- what
               is still sunk in a running attempt -- is the only thing here
               that changes what you would do. */
            document.getElementById('hedge-money').innerHTML = `
                <div class="panel-head">
                  <span class="panel-title">💰 The bankroll</span>
                  <span class="hint">what the factory has and what it has made
                    — prop balances are the firm&#39;s until a payout clears</span>
                </div>
                <div class="money-row">${statRow(
                    stat(fNum(b.available, 2), 'available'),
                    stat(fNum(b.in_hedge_accounts, 2), 'at the broker'),
                    /* THE SETTLED ATTEMPTS. A fee is paid the day a challenge
                       is bought and earned back over the weeks after it, so
                       the raw net reads as a loss for the whole of every
                       attempt: with two settled at +1.87 between them and a
                       third just purchased it said -598.13 and -33%, which is
                       true and describes nothing anybody did. What is still
                       in flight is named in the footer. */
                    stat(fSigned(b.net_settled ?? b.net), 'settled result'),
                    stat(fNum(b.total, 2), 'total'))}</div>
                <div class="panel-foot money-foot">
                  <span>cash in ${fNum(b.deposited, 2)} · fees out
                    ${fNum(b.fees_from_bankroll, 2)} · float at the broker is
                    carrying the hedges</span>
                  <span>${fSigned(b.hedge_pnl)} hedged against
                    ${fNum((b.fees_paid ?? 0) - (b.committed ?? 0), 2)} of settled fees${
                      b.roi_pct === null || b.roi_pct === undefined
                        ? '' : ' · ' + fNum(b.roi_pct, 2) + '%'}</span>
                  ${b.committed
                    ? `<span class="warn">${fNum(b.committed, 2)} sunk in
                         ${b.attempts_running} attempt${
                         b.attempts_running === 1 ? '' : 's'} still running — not
                         in the settled figure above</span>`
                    : ''}
                </div>`;

            // -- the accounts ------------------------------------------------
            const rows = accounts.map(a => {
                const drift = a.drift === null ? '—'
                    : (a.agrees ? '<span class="good">' + fSigned(a.drift) + '</span>'
                                : '<span class="bad">' + fSigned(a.drift) + '</span>');
                return '<tr class="clickable' + (sel && a.hedge_account_id === sel.hedge_account_id ? ' sel' : '')
                     + '" data-hedge="' + a.hedge_account_id + '">'
                     + '<td>' + escapeHtml(a.label) + '</td>'
                     + '<td><span class="pill ' + (H_PILL[a.status] || 'gone') + '">'
                     + a.status.toUpperCase() + '</span></td>'
                     /* A WARNING AT CREATION TIME IS A WARNING THAT EXPIRES.
                        The one thing that makes a hand-written row different
                        -- that nothing can place a hedge on it -- is invisible
                        the moment the dialog closes, and `last seen` reading a
                        quiet "never" is exactly how a row with no terminal
                        behind it passes for a healthy one. So the cell says
                        what the silence MEANS. It clears itself: the first
                        heartbeat that names this login stamps `node_id`, and
                        `unclaimed` is derived from that rather than from a
                        flag somebody has to remember to clear. */
                     + '<td>' + (a.unclaimed
                         ? '<span class="bad" title="No agent has ever reported this login, so nothing can place a hedge here. Start the hedge agent against it and this clears by itself.">UNCLAIMED</span>'
                         : (ago(a.last_seen) || '<span class="bad">never</span>')) + '</td>'
                     + '<td class="num">' + escapeHtml(a.broker_login || '—') + '</td>'
                     + '<td class="num">' + (a.funded ? fNum(a.funded, 2)
                         : '<span class="hint">' + fNum(a.first_balance, 2) + '?</span>') + '</td>'
                     + '<td class="num">' + fSigned(a.hedge_pnl) + '</td>'
                     + '<td class="num">' + (a.withdrawn || a.fees_paid
                         ? fNum(a.withdrawn + a.fees_paid, 2) : '—') + '</td>'
                     + '<td class="num">' + fNum(a.book, 2) + '</td>'
                     + '<td class="num">' + (a.balance === null ? '—' : fNum(a.balance, 2)) + '</td>'
                     + '<td class="num">' + drift + '</td></tr>'
                     /* A disagreement is a warning with its fix beside it,
                        not a number in the last column. */
                     + (a.drift !== null && !a.agrees
                         ? '<tr class="row-warn" data-hedge="' + a.hedge_account_id + '"><td colspan="10">⚠ '
                           + escapeHtml(t('The books and the broker disagree by')) + ' <b>' + fNum(Math.abs(a.drift), 2) + '</b>. '
                           + escapeHtml(a.funded ? t('Open the account and record the deposit or withdrawal that was not written down.')
                                                 : t('Nothing says what this account was funded with: open it and record where its money came from.'))
                           + '</td></tr>' : '');
            }).join('');
            document.getElementById('hedge-accounts').innerHTML = rows;
            document.getElementById('hedge-accounts-empty').textContent =
                accounts.length
                ? ''
                : 'no hedge account has reported yet. Start the hedge agent and it '
                + 'registers itself — nothing here is typed in.';

            if (!sel) {
                ['hedge-selected', 'hedge-movements', 'hedge-attempts']
                    .forEach(id => document.getElementById(id).innerHTML = '');
                document.getElementById('hedge-curve').innerHTML = '';
                return;
            }

            // -- the movement nobody wrote down ------------------------------
            const offer = d.transfer_offer;
            const offerEl = document.getElementById('hedge-offer');
            if (offer && offer.action === 'settle_at_broker') {
                /* **THE MONEY HAS NOT MOVED YET, so there is nothing to
                   record and NO BUTTON.** A drift means one of two things
                   and they look identical in arithmetic: the money moved and
                   nobody wrote it down, or it was written down and the money
                   has not. On 4 Nov a withdrawal was recorded here before
                   the transfer was made at Exness, and the card offered to
                   book a DEPOSIT of the same size -- which would have left
                   the books agreeing by accident with two invented
                   movements in them. Nothing on this page moves money at the
                   broker, so a button here would be the worst control on it. */
                hedgeOffer = null;
                const out = offer.kind === 'hedge_withdrawal';
                offerEl.style.display = '';
                offerEl.innerHTML = `<div class="glass-panel panel offer-card">
                    <div class="offer-lead">⟳ ${fNum(offer.amount, 2)} is
                        recorded here but has not moved at the broker</div>
                    <div class="hint">The books show the
                        ${out ? 'withdrawal' : 'deposit'} and read
                        ${fNum(offer.book, 2)}; ${escapeHtml(offer.label)}
                        still holds ${fNum(offer.broker_balance, 2)}.
                        <b>Make the transfer at the broker</b> — this clears
                        itself when the balance catches up. Nothing here can
                        do it for you.</div>
                    <div class="offer-acts">
                        <span class="hint">recorded
                            ${Math.round(offer.standing_for_seconds / 60)} min ago${
                            offer.note ? ' · ' + escapeHtml(offer.note) : ''}</span>
                    </div></div>`;
            } else if (offer) {
                hedgeOffer = offer;
                const out = offer.kind === 'hedge_withdrawal';
                offerEl.style.display = '';
                offerEl.innerHTML = `<div class="glass-panel panel offer-card">
                    <div class="offer-lead">⟳ ${fNum(offer.amount, 2)} went
                        ${escapeHtml(offer.direction)} and is not recorded</div>
                    <div class="hint">The broker says
                        ${fNum(offer.broker_balance, 2)}; the books say
                        ${fNum(offer.book, 2)}. Recording it as
                        <b>${out ? 'money out' : 'capital in'}</b> brings them
                        together at ${fNum(offer.book_after, 2)}${
                            offer.lands_on_target
                                ? ', which is the float you keep' : ''}.
                        The amount is measured from the balance, not typed —
                        nothing is written until you say so.</div>
                    <div class="offer-acts">
                        <button class="offer-btn" id="btn-offer-record">Record
                            ${out ? 'money out' : 'capital in'} of
                            ${fNum(offer.amount, 2)}</button>
                        <span class="hint">standing for
                            ${Math.round(offer.standing_for_seconds / 60)} min ·
                            or use the buttons below if this was something
                            else</span>
                    </div></div>`;
            } else {
                hedgeOffer = null;
                offerEl.style.display = 'none';
                offerEl.innerHTML = '';
            }

            // -- the selected account ----------------------------------------
            const rec = d.reconciliation || {};
            const ccy = sel.currency || 'USD';
            document.getElementById('hedge-selected').innerHTML =
                /* THE FLOAT, NOT THE RUNNING TOTAL OF EVERY DEPOSIT.
                   `opening` is every funding row added together, because
                   that is what `reconcile`'s book is built from and it has
                   to stay that. As "what did I put in" it is wrong the
                   moment a drawn-down account is topped back up: 5,635.81
                   on a float of 3,000, of which 2,635.81 replaced money
                   trading had lost. `capital` is what is standing in there
                   -- see `_chart_events` -- and it is the chart's line. */
                  fCard('Capital in it', fNum(sel.capital ?? sel.opening, 2),
                        sel.funding_implied
                            /* A GUESS, AND SAID SO. With no funding row the
                               opening figure is whatever the account happened
                               to be holding when the agent first looked -- on
                               the real 474724154 that reading landed mid-trade
                               and was 32.83 out. */
                            ? '<span class="warn">assumed from the first balance '
                              + 'seen — record the funding</span>'
                            : (sel.capital != null
                               && Math.abs(sel.capital - sel.opening) > 0.005
                                ? fNum(sel.opening, 2) + ' ' + ccy
                                  + ' paid in altogether, '
                                  + fNum(sel.opening - sel.capital, 2)
                                  + ' of it replacing losses'
                                : ccy + ' put in by you'))
                + fCard('Broker says', sel.balance === null ? '—' : fNum(sel.balance, 2),
                        'equity ' + fNum(sel.equity, 2) + ' · free margin '
                        + fNum(sel.margin_free, 2))
                /* AGAINST THE CAPITAL, which is the figure the Withdraw
                   button acts on. It was `balance - opening`, and read
                   -2,638.26 on an account that is 1,972.29 up overall --
                   so the second line says that one too, out of the cash
                   flows, where no judgement about any transfer is needed. */
                + fCard('Above its capital', fSigned(sel.profit),
                        (sel.net_profit == null
                            ? ''
                            : fSigned(sel.net_profit) + ' made in total · ')
                        + sel.pairs + ' settled pair(s) · '
                        + fSigned(sel.hedge_gross)
                        + ' gross less ' + fNum(sel.exec_cost, 2) + ' of cost')
                /* BOOK vs BROKER. Every figure in the book is something an
                   agent said over a wire; the balance is what a broker did.
                   Attempt 13 had them 390 apart for two days and nothing
                   compared them. */
                + (rec.checked
                   ? fCard('Book vs broker',
                           rec.agrees
                               ? '<span class="good">agrees</span>'
                               : '<span class="bad">off by ' + fNum(rec.drift) + '</span>',
                           'book ' + fNum(rec.book, 2) + ' · broker '
                           + fNum(rec.broker_balance, 2)
                           + (rec.pairs_at_zero
                              ? ' · <span class="bad">' + rec.pairs_at_zero
                                + ' pair(s) recorded at 0.00</span>' : ''))
                   : fCard('Book vs broker', '—', rec.why || 'not checked'));

            document.getElementById('hedge-curve-title').textContent = sel.label;
            document.getElementById('hedge-modal-title').textContent =
                '💰 ' + sel.label;
            document.getElementById('hedge-modal-sub').innerHTML =
                '<span class="pill ' + (H_PILL[sel.status] || 'gone') + '">'
                + String(sel.status || '').toUpperCase() + '</span>'
                + ' · ' + escapeHtml(sel.broker_login || 'no login on file')
                + ' · last seen ' + (ago(sel.last_seen) || 'never');

            const box = document.getElementById('hedge-curve');
            const empty = document.getElementById('hedge-curve-empty');
            /* ONE EMBED PER SPEC, AND ONLY WHILE THE DIALOG IS OPEN.
               `vegaEmbed` tears the canvas down and builds it again, so running
               it on every 20s refresh re-rendered a chart somebody was panning
               -- the spec is the identity of the drawing, and if it has not
               moved neither has the chart.

               But the container now lives inside a `<dialog>`, and this
               renderer also runs from the Hedge sub-tab's own poll while that
               dialog is SHUT. Vega measured a closed dialog, drew into a box
               of zero width, and set the stamp -- so when the dialog was then
               opened the spec had not changed, the embed was skipped, and the
               panel was blank. A chart cannot be drawn into something that is
               not being displayed, so it is not attempted: the stamp is
               cleared when the dialog opens, which makes the first visible
               render always draw. */
            const stamp = d.curve_spec ? JSON.stringify(d.curve_spec) : null;
            if (!d.curve_spec) {
                box.innerHTML = '';
                hedgeCurveStamp = null;
                empty.textContent = 'no history kept for this account yet — the '
                    + 'next heartbeat draws the first point';
            } else if (typeof vegaEmbed === 'undefined') {
                box.innerHTML = '';
                empty.textContent = 'chart library unavailable (offline?)';
            } else if (!hedgeOpen) {
                // Deliberately nothing: no embed, no stamp. The open handler
                // draws it, at a size that exists.
            } else if (stamp !== hedgeCurveStamp) {
                empty.textContent = '';
                hedgeCurveStamp = stamp;
                await vegaEmbed('#hedge-curve', d.curve_spec,
                                { actions: false, renderer: 'canvas',
                                  tooltip: chartTooltip('#hedge-curve') });
            }
            /* MONEY THE TABLE BELOW LISTS AND THE CHART COULD NOT DRAW.
               The two are different records of the same money -- the chart
               from what the agent reported, the table from `cash_flow` --
               and when they disagree the page says which rows rather than
               leaving the reader to count them and find three where there
               are five. Empty is the ordinary answer. */
            const lost = d.curve_unplaced || [];
            if (lost.length) {
                empty.innerHTML = '<span class="warn">⚠ ' + lost.length
                    + ' recorded movement(s) are not on this chart</span> — '
                    + lost.map(m => fSigned(-m.amount) + ' on '
                        + (fmtWhen(m.at) || m.at || '?')).join(', ')
                    + '. The chart is drawn from what the agent reported, so '
                    + 'a movement whose balance step predates the telemetry, '
                    + 'or that the broker never actually moved, has nowhere '
                    + 'to sit. The table below is the record.';
            }

            // -- its money ---------------------------------------------------
            const M_WHAT = { hedge_funding: 'funded', hedge_withdrawal: 'taken out',
                             eval_fee: 'evaluation fee', chargeback: 'chargeback',
                             payout: 'payout' };
            document.getElementById('hedge-movements').innerHTML =
                (d.movements || []).map(m =>
                    '<tr><td>' + (fmtWhen(m.at_ts) || m.at_ts || "—") + '</td>'
                  + '<td>' + (M_WHAT[m.kind] || m.kind) + '</td>'
                  + '<td>' + (m.account_id
                        ? 'attempt ' + m.account_id
                          + (m.account_label ? ' · ' + escapeHtml(m.account_label) : '')
                        : '<span class="hint">—</span>') + '</td>'
                  + '<td class="num ' + (m.amount < 0 ? 'bad' : 'good') + '">'
                  + fSigned(-m.amount) + '</td>'
                  + '<td class="num">' + fNum(m.running, 2) + '</td>'
                  + '<td>' + escapeHtml(m.note || '') + '</td></tr>').join('');
            document.getElementById('hedge-movements-empty').textContent =
                (d.movements || []).length ? '' :
                'nothing recorded. Press 💵 to say what this account was funded '
                + 'with — until then its opening balance is a guess and the '
                + 'reconciliation cannot check anything.';

            // -- what it carried ---------------------------------------------
            document.getElementById('hedge-attempts').innerHTML =
                (d.attempts || []).map(a =>
                    '<tr><td>#' + a.account_id + '</td><td>' + a.stage + '</td>'
                  + '<td>' + stagePill(a) + '</td>'
                  + '<td class="num">' + a.pairs + '</td>'
                  + '<td class="num">' + fSigned(a.hedge_pnl) + '</td>'
                  + '<td class="num">' + fNum(a.exec_cost, 2) + '</td>'
                  + '<td>' + (a.closed_at ? (fmtWhen(a.closed_at) || a.closed_at)
                              : '<span class="hint">running</span>') + '</td></tr>'
                ).join('');
            document.getElementById('hedge-attempts-empty').textContent =
                (d.attempts || []).length ? '' : 'no attempt has been hedged on '
                + 'this account yet';
        }

        /* The one thing about a hedge account no API can know: where its money
           came from and where it went. Everything else on this tab is read off
           the agent's heartbeat. */
        async function hedgeAccountNow() {
            const d = await getJSON('/factory/hedge'
                                    + (hedgePick ? '?hedge_account_id=' + hedgePick : ''));
            return d && d.selected;
        }

        async function recordMovement(kind, a, amount, note) {
            const body = { hedge_account_id: a.hedge_account_id, kind: kind,
                           amount: Number(amount), note: note || null };
            let r = await post('/factory/hedge/movement', body, { quiet: true });
            /* THE GUARD HAS TO BE ANSWERABLE. The host refuses an identical
               transfer recorded seconds ago -- see `factory.hedge_movement`
               -- and a refusal with no way to say "yes, twice" would just
               teach people to work around it. Asked once, in the operator's
               own words, and then sent deliberately. */
            if (r && r.ok === false && r.duplicate) {
                const ok = await confirmDialog('⚠️ Record this twice?',
                    r.reason + '\n\nThis moves real money. Record it anyway?');
                if (!ok) { toast('not recorded', 'warn'); return; }
                body.duplicate_ok = true;
                r = await post('/factory/hedge/movement', body);
            } else if (r && r.ok === false) {
                toast(r.reason || r.error || 'refused', 'bad');
                return;
            }
            if (!r) return;
            const agrees = Math.abs(r.drift || 0) < 1;
            toast((kind === 'funding' ? 'funded ' : 'withdrew ')
                  + fNum(r.amount, 2) + ' — book ' + fNum(r.book, 2)
                  + (r.drift === null ? ''
                     : (agrees ? ', agrees with the broker'
                               : ', off by ' + fNum(r.drift, 2))),
                  agrees ? 'good' : 'warn');
            hedgeAt = 0; maybeRenderHedge(true);
            renderFactory();
        }

        /* The float's house level, for the two dialogs that move money into
           and out of it. `factoryCache` is the 4-second poll's payload; a
           missing policy simply means no sentence, never a wrong one. */
        function hedgeFloatTarget() {
            const p = (factoryCache && factoryCache.policy) || {};
            const t = Number(p.hedge_float_target || 0);
            return t > 0 ? t : null;
        }

        document.getElementById('btn-hedge-fund').addEventListener('click', async () => {
            const a = await hedgeAccountNow();
            if (!a) { toast('no hedge account selected', 'warn'); return; }
            const floatTarget = hedgeFloatTarget();
            /* Prefilled with the first balance when nothing has been recorded
               yet, because "what was it holding when we first saw it" is the
               answer almost every time. */
            // ONE FORM, NOT TWO PROMPTS. Cancelling the note used to leave
            // the amount answered and nothing recorded, and `recordMovement`
            // took the amount as a STRING -- a typo travelled as NaN into a
            // ledger entry about real money.
            const got = await ask('💵 Fund ' + a.label, [
                /* **AND WHAT THE FLOAT IS KEPT AT.** On 4 Nov this form
                   took 571.14 into a float that was already 571.14 above
                   the line -- the right amount through the wrong button,
                   recorded without anything on screen contradicting it.
                   The house rule was in the data (fourteen of fifteen
                   withdrawals land the book on 3,000.00) and nowhere in the
                   product. It is a SENTENCE, not a limit: nothing refuses,
                   but a funding that takes the float further from the
                   number you keep now says so while you are typing it. */
                { name: 'amount', label: 'Capital IN', type: 'number',
                  required: true,
                  value: a.funded ? '' : (a.first_balance ?? ''),
                  hint: 'it holds ' + fNum(a.balance, 2) + ' and the books say '
                        + fNum(a.book, 2) + '. This moves money from the bankroll '
                        + 'to the broker — it is not spent, it becomes float.'
                        + (floatTarget
                            ? ' You keep ' + fNum(floatTarget, 2)
                              + ' in this float'
                              + (a.book > floatTarget + 0.005
                                  ? ', and it is already '
                                    + fNum(a.book - floatTarget, 2)
                                    + ' above that — did you mean Withdraw?'
                                  : '.')
                            : '') },
                { name: 'note', label: 'A note, if it helps later',
                  value: a.funded ? 'more capital' : 'initial funding' },
            ], 'Record it');
            if (!got || got.amount === null) return;
            const amount = got.amount, note = got.note;
            await recordMovement('funding', a, amount, note);
        });

        /* **IT OFFERS, IT NEVER BOOKS.** The amount is measured from the
           broker's own balance and the direction from which way it moved, so
           neither can be mistyped -- but a swap, a correction or a pair whose
           P&L went unmeasured also move a balance, and the ledger must not
           invent a story for them. So this is one click on a figure that is
           already on screen, through `hedge_movement` like any typed
           movement, with the same audit row. See `factory.transfer_offer`. */
        document.getElementById('hedge-offer').addEventListener('click', async (event) => {
            if (!event.target.closest('#btn-offer-record')) return;
            const o = hedgeOffer;
            if (!o) { toast('the books agree now — nothing to record', 'warn'); return; }
            const a = await hedgeAccountNow();
            if (!a) { toast('no hedge account selected', 'warn'); return; }
            /* **THE FIGURE MAY HAVE MOVED WHILE THE CARD SAT THERE.** The
               poll redraws every few seconds and a settling trade changes
               the drift, so the offer is re-read and compared before it is
               written -- recording a stale amount would create exactly the
               drift this exists to remove. */
            const fresh = await getJSON('/factory/hedge?hedge_account_id='
                                        + o.hedge_account_id);
            const now_ = fresh && fresh.transfer_offer;
            if (!now_ || now_.kind !== o.kind
                || Math.abs(now_.amount - o.amount) > 0.005) {
                toast('that figure has changed — look again', 'warn');
                hedgeAt = 0; maybeRenderHedge(true);
                return;
            }
            const out = o.kind === 'hedge_withdrawal';
            const ok = await confirmDialog(
                out ? '🏧 Record money out?' : '💵 Record capital in?',
                fNum(o.amount, 2) + ' ' + o.direction + '.' + PARA
                + 'The broker says ' + fNum(o.broker_balance, 2)
                + ' and the books say ' + fNum(o.book, 2)
                + '. Recording this brings them together at '
                + fNum(o.book_after, 2) + '.' + PARA
                + 'Only do this if the money really moved.',
                'Record it');
            if (!ok) return;
            await recordMovement(out ? 'withdrawal' : 'funding', a, o.amount,
                                 out ? 'profit taken' : 'more capital');
        });

        document.getElementById('btn-hedge-withdraw').addEventListener('click', async () => {
            const a = await hedgeAccountNow();
            if (!a) { toast('no hedge account selected', 'warn'); return; }
            const floatTarget = hedgeFloatTarget();
            /* THE PROFIT, prefilled: "take it back to what I put in" is what a
               withdrawal almost always is, and it is the number that is
               tedious to work out by hand. Anything else can be typed over it. */
            /* THE CAPITAL, not every deposit ever made. Against `opening`
               this came to -2,638.26 on an account holding 575.33 of
               takeable profit, so the form offered nothing and the hint
               about what it was above vanished -- on the one button whose
               whole job is "take back what I did not put in". */
            const basis = a.capital != null ? a.capital : a.opening;
            const profit = (a.balance !== null && basis !== null
                            && basis !== undefined)
                ? Math.round((a.balance - basis) * 100) / 100 : 0;
            const got = await ask('🏧 Withdraw from ' + a.label, [
                { name: 'amount', label: 'Money OUT', type: 'number',
                  required: true,
                  value: profit > 0 ? profit.toFixed(2) : '',
                  hint: 'it holds ' + fNum(a.balance, 2)
                        + (profit > 0
                            ? ', which is ' + fNum(profit, 2) + ' above the '
                              + fNum(basis, 2) + ' of capital in it'
                            : '')
                        + '. This goes back to the bankroll, where it can pay '
                        + 'for the next challenge.'
                        + (floatTarget
                            ? ' You keep ' + fNum(floatTarget, 2)
                              + ' in this float.' : '') },
                { name: 'note', label: 'A note, if it helps later',
                  value: profit > 0 ? 'profit taken' : '' },
            ], 'Record it');
            if (!got || got.amount === null) return;
            const amount = got.amount, note = got.note;
            await recordMovement('withdrawal', a, amount, note);
        });

        document.getElementById('btn-hedge-edit').addEventListener('click', async () => {
            const d = await getJSON('/factory/hedge'
                                    + (hedgePick ? '?hedge_account_id=' + hedgePick : ''));
            const a = d && d.selected;
            if (!a) { toast('no hedge account selected', 'warn'); return; }
            const label = await askOne('What to call ' + a.broker_login + '?',
                                 a.label || '');
            if (label === null) return;
            const body = { hedge_account_id: a.hedge_account_id, label: label };
            /* ONE ACTIVE ACCOUNT. Hedges are placed by one agent on one
               terminal, so "which account is this system's" has exactly one
               answer -- and it decides the chart, the reconciliation and the
               default fee source. */
            if (a.status !== 'active'
                && await yes('Make this the ACTIVE hedge account?\n\n'
                           + 'It becomes the one the chart, the reconciliation '
                           + 'and the fee prompt all mean. Whichever is active '
                           + 'now steps back.')) {
                body.status = 'active';
            }
            const r = await post('/factory/hedge/account', body);
            if (r) {
                toast(r.changed ? 'saved' : 'nothing changed', 'good');
                hedgeAt = 0; maybeRenderHedge(true);
            }
        });

        /* ADDING ONE BY HAND, with the warning that makes it honest.
           The agent is still the way in: its heartbeat carries the login, the
           balance and the currency read off the terminal that will place the
           orders, which cannot be mistyped and which proves something can
           trade there. This is for the gap that leaves -- an account whose
           agent is not running that you need in the books now, usually to
           record what it was funded with before the figure is forgotten.

           The confirm is not ceremony. The row it writes looks like every
           other row, and the one thing that distinguishes it -- that no hedge
           can be placed on it -- is invisible until you go looking. So it is
           said before the row exists, not after. */
        document.getElementById('btn-hedge-add').addEventListener('click', async () => {
            const got = await ask('＋ Add a hedge account by hand', [
                { name: 'broker_login', label: 'Broker login', required: true,
                  hint: 'the number the agent will report. This row is matched '
                        + 'on it, so an agent starting later adopts this one '
                        + 'rather than making a second.' },
                { name: 'label', label: 'What to call it',
                  hint: 'how it reads on this page — blank uses the login' },
                { name: 'broker', label: 'Broker', hint: 'optional' },
                { name: 'broker_server', label: 'Server', hint: 'optional' },
                { name: 'currency', label: 'Currency', value: 'USD' },
            ], 'Add it');
            if (!got || !got.broker_login) return;

            if (!await yes(
                'Add ' + (got.label || got.broker_login) + ' with NO agent behind it.'
                + '\n\n'
                + 'NOTHING CAN BE HEDGED ON THIS ACCOUNT. A hedge is placed by an '
                + 'agent on a terminal, and no agent has reported this login — so '
                + 'until one does, this row is bookkeeping only: you can record '
                + 'what it was funded with, and that is all.'
                + '\n\n'
                + 'It also cannot be made the ACTIVE account, because active is '
                + 'where hedges are sent.'
                + '\n\n'
                + 'Start the hedge agent against ' + got.broker_login + ' and it '
                + 'claims this row on its first heartbeat — balance, equity and '
                + 'terminal filled in, no second row, nothing to merge.')) return;

            const result = await post('/factory/hedge/account/new', got);
            if (result) {
                toast('added ' + (got.label || got.broker_login)
                      + ' — unclaimed until an agent reports it', 'warn');
                hedgePick = result.hedge_account_id;
                localStorage.setItem('tradesync_hedge_pick', String(hedgePick));
                hedgeAt = 0; maybeRenderHedge(true);
            }
        });

        document.getElementById('btn-hedge-retire').addEventListener('click', async () => {
            const d = await getJSON('/factory/hedge'
                                    + (hedgePick ? '?hedge_account_id=' + hedgePick : ''));
            const a = d && d.selected;
            if (!a) { toast('no hedge account selected', 'warn'); return; }
            /* Retiring is NOT deleting. The attempts it carried are settled
               against it and its funding rows are what explain the bankroll,
               so the row stays and stops being the active one. */
            if (!await yes('Retire ' + a.label + '?\n\n'
                + 'It keeps its history — the attempts it hedged and the money '
                + 'that went through it — and stops being the account this '
                + 'system means. Closing balance ' + fNum(a.balance, 2) + '.')) return;
            const r = await post('/factory/hedge/retire',
                                 { hedge_account_id: a.hedge_account_id });
            if (r) {
                toast('retired at ' + fNum(r.closing_balance, 2), 'good');
                hedgePick = null;
                localStorage.removeItem('tradesync_hedge_pick');
                hedgeAt = 0; maybeRenderHedge(true);
            }
        });

        /* Pick an account to look at, and remember which -- the 20s refresh
           rebuilds this table and a rebuild that forgot would snap the view
           back to the active account mid-read. */
        document.getElementById('hedge-accounts').addEventListener('click', (e) => {
            const row = e.target.closest('tr[data-hedge]');
            if (!row) return;
            hedgePick = Number(row.dataset.hedge);
            localStorage.setItem('tradesync_hedge_pick', String(hedgePick));
            hedgeOpen = true;
            // A FRESH DRAW EVERY TIME IT OPENS. The box had no width until
            // this instant, and it may be a different account from the last
            // one -- so whatever was stamped describes a chart that is not on
            // screen any more.
            hedgeCurveStamp = null;
            document.getElementById('hedge-curve').innerHTML = '';
            openModal('dlg-hedge');
            maybeRenderHedge(true);
        });

        /* THE DIALOG'S OWN BUSINESS -- ESC, the ✕ and the backdrop all end up
           here -- so the flag is cleared on `close` rather than by each of the
           three paths separately. Same shape as the trades-history modal.
           `hedgePick` SURVIVES the close: the 20s refresh still fetches that
           account's detail, so reopening is instant and the Fund / Withdraw
           buttons keep acting on the row you last looked at. */
        /* ---- the journey of one lineage ---------------------------------

           Everything here is the lesson the hedge curve beside it already
           paid for. `vegaEmbed` tears the container down and rebuilds it,
           so it runs once per spec and not once per poll; and a chart
           cannot be drawn into a dialog that is shut -- Vega measures a
           zero-width box, caches that, and the panel is then blank when the
           dialog is finally opened. So the stamp is cleared on open and the
           first VISIBLE render always draws. */
        let journeyOpen = false;
        let journeyCurveStamp = null;

        async function openJourney(accountId, onlyStage) {
            const host = document.getElementById('journey-panels');
            const empty = document.getElementById('journey-curve-empty');
            document.getElementById('journey-modal-title').textContent =
                'Account ' + accountId + (onlyStage ? ' \u00b7 ' + onlyStage : '')
                + ' \u2014 the journey';
            document.getElementById('journey-modal-sub').textContent = '';
            host.innerHTML = '';
            empty.textContent = 'loading\u2026';
            journeyOpen = true;
            openModal('dlg-journey');

            let d = null;
            try { d = await getJSON('/factory/journey/' + accountId); }
            catch (e) { empty.textContent = 'could not load: ' + e; return; }
            /* **THE ROW THAT WAS CLICKED, AND NOTHING ELSE.** Every row
               of `Every stage, flat` IS one stage, so opening it on the
               whole lineage answers a question nobody asked and buries the
               one they did under a stage they were not looking at. A pass
               issues new books, so two stages are two different broker
               accounts with two different bases -- there is no reading that
               spans them, and nothing is lost by showing one at a time.

               The filter falls back to the whole lineage if the stage is
               not found, rather than drawing an empty dialog: a row whose
               stage has no recorded events is a gap in the record, and
               showing what there IS beats showing nothing. */
            let panels = (d && d.panels) || [];
            if (onlyStage) {
                const one = panels.filter(p => p.stage === onlyStage);
                if (one.length) panels = one;
            }
            if (!d || !d.ok || !panels.length) {
                empty.textContent = (d && d.reason)
                    ? d.reason : 'nothing recorded for this lineage yet';
                return;
            }
            document.getElementById('journey-modal-sub').textContent =
                panels.map(p => p.stage + ' ' + (p.outcome || '')).join('  \u00b7  ');
            if (typeof vegaEmbed === 'undefined') {
                empty.textContent = 'chart library unavailable (offline?)';
                return;
            }
            empty.textContent = '';

            /* ONE PLOT PER STAGE, each in its own box with its own heading.
               A pass issues a new broker account, so two stages are two
               different sets of books with two different bases -- drawing
               them on one axis puts +5.07% of an evaluation and +2.49% of a
               funded account on the same gridline as if they were readings
               of one quantity. The y scales ARE shared (the server hands
               every panel the same domains) so they stay comparable; only
               the timeline is each stage's own. */
            host.innerHTML = panels.map((p, n) => {
                const won = p.outcome === 'passed' || p.outcome === 'paid_out';
                const tone = won ? 'good' : (p.outcome === 'blown' ? 'bad' : '');
                const from = p.prop_in != null ? fNum(p.prop_in, 0) : '?';
                const to = p.prop_out != null ? fNum(p.prop_out, 0) : '\u2014';
                return `<div class="glass-panel panel" style="margin-bottom:1.25rem">
                    <div class="panel-head">
                        <span class="panel-title">${escapeHtml(p.stage)} <span class="${tone}">${escapeHtml(String(p.outcome || ''))}</span></span>
                        <span class="hint">${from} &rarr; ${to} &middot; ${p.events} &middot; ${escapeHtml(fmtWhen(p.opened_at) || '')}</span>
                    </div>
                    <div class="panel-body"><div id="journey-p${n}" style="width:100%"></div></div>
                </div>`;
            }).join('');

            for (let n = 0; n < panels.length; n++) {
                await vegaEmbed('#journey-p' + n, panels[n].spec,
                                { actions: false, renderer: 'canvas',
                                  tooltip: chartTooltip('#journey-p' + n) });
            }
            journeyCurveStamp = 'drawn';
        }

        /* Delegated on the table, which `renderFactory` rebuilds every
           2 seconds -- a listener bound to the button would not survive it. */
        /* One press from "this terminal has no challenge" to it having one. */
        async function linkTerminal(login, server) {
            const open = (factoryCache && factoryCache.lineages) || [];
            const free = open.filter(l => !l.login);
            const got = await ask(`Link ${login}`, [
                { name: 'account_id', label: 'Which challenge', type: 'select',
                  required: true,
                  value: free.length ? free[0].account_id : '',
                  options: open.map(l => [l.account_id,
                      `#${l.account_id} \u00b7 ${l.label} \u00b7 ${l.stage} \u00b7 `
                      + (l.login || 'no login yet')]) },
            ], 'Link it');
            if (!got) return;
            const body = { account_id: Number(got.account_id), broker_login: login };
            if (server) body.broker_server = server;
            const r = await post('/factory/lineage/edit', body);
            if (r) { toast(`${login} is on lineage #${got.account_id}`, 'good'); renderFactory(); }
        }

        document.getElementById('factory-roles')
            .addEventListener('click', async (event) => {
                const link = event.target.closest('button[data-link-login]');
                if (link) { linkTerminal(link.dataset.linkLogin, link.dataset.server); return; }
                const b = event.target.closest('button[data-forget-role]');
                if (!b) return;
                const id = b.dataset.forgetRole;
                if (!await confirmDialog(`Remove agent ${id}?`,
                        'It is not reporting, so nothing is being stopped. '
                        + 'Its hedges, pairs and stages are untouched — this '
                        + 'is the row only. If that machine starts again it '
                        + 'reappears.')) return;
                const r = await post('/factory/roles/'
                                     + encodeURIComponent(id) + '/forget', {});
                if (r && r.ok !== false) {
                    toast(`${id} removed`, 'good');
                    renderFactory();
                }
            });

        document.getElementById('journey-stages')
            .addEventListener('click', (e) => {
                const tr = e.target.closest('[data-journey]');
                if (tr) openJourney(Number(tr.dataset.journey), tr.dataset.stage);
            });

        dlg('dlg-journey').addEventListener('close', () => {
            journeyOpen = false;
            journeyCurveStamp = null;
        });

        dlg('dlg-hedge').addEventListener('close', () => {
            hedgeOpen = false;
            // The canvas inside a shut dialog is measured at zero on the next
            // open, so it is dropped rather than left to be reused.
            hedgeCurveStamp = null;
        });

        // ---- the journey ---------------------------------------------------
        /* NOT part of the 4-second poll. `/factory/state` describes the present
           and is polled; this reads every attempt and every stage and only
           changes when a stage does. Fetched when the sub-tab is opened, every
           20s while it is, and forced after any lifecycle action. */
        let journeyAt = 0;

        /* Both of the sub-tabs with their own endpoints are refreshed from the
           factory poll rather than a timer of their own, so there is one clock
           to reason about and nothing keeps fetching for a panel nobody has
           open. */
        function refreshFactorySubs() {
            maybeRenderJourney(false);
            maybeRenderHedge(false);
            maybeRenderLog(false);
        }

        async function maybeRenderJourney(force) {
            if (factorySub !== 'journey') return;
            if (!force && Date.now() - journeyAt < 20000) return;
            journeyAt = Date.now();
            try { await renderJourney(); }
            catch (e) { console.error('journey render failed:', e); }
        }

        const J_PILL = { running: 'running', passed: 'passed', blown: 'blown',
                         paid_out: 'paid', failed: 'blown' };

        /* THE ROW IS A STAGE, SO THE STAGE'S OWN OUTCOME IS THE ANSWER.
           The Hedge tab's "what it carried" table drew
           `a.close_reason || a.outcome`, and `close_reason` belongs to the
           ACCOUNT -- so every stage of a lineage that ended blown was
           labelled BLOWN, including the ones that PASSED. Account 16 cleared
           eval1 at 110,188 and then blew eval2, and the table said BLOWN
           twice: the pass the whole K ladder is built on, erased from the one
           view that exists to show what each stage did.

           `close_reason` stays as the fallback, because a stage left
           `running` on an account that has closed never got settled, and the
           account's own reason is then the only thing that knows. */
        const stagePill = (row) => {
            if (row.outcome && row.outcome !== 'running') return jPill(row.outcome);
            if (row.close_reason) return jPill(row.close_reason);
            return jPill('running');
        };

        const jPill = (outcome) => {
            const cls = J_PILL[outcome] || 'gone';
            const text = outcome === 'paid_out' ? 'PAID OUT' : String(outcome || '—').toUpperCase();
            return '<span class="pill ' + cls + '">' + text + '</span>';
        };

        /* AN ENDING IS NOT A STAGE OUTCOME, so it does not go through
           `jPill`: "blown in eval1" is not a key in `J_PILL` and every row
           would have come out grey, which is the colour for "we do not know".
           Blowing up is red wherever it happened, a payout is green, and an
           attempt still running is blue. */
        const endPill = (how) => {
            const h = String(how || '');
            const cls = h.startsWith('blown') ? 'blown'
                : h.startsWith('paid') ? 'paid'
                : h === 'running' ? 'running' : 'gone';
            return '<span class="pill ' + cls + '">'
                + escapeHtml(h.toUpperCase()) + '</span>';
        };

        /* ONE PHASE PER ROW, THE WIDTH BEING THE ATTRITION. An attempt
           reaches phase 2 only by clearing phase 1, so the tracks narrow by
           themselves and the gap between them is the thing worth seeing. */
        const PHASE_NAME = { eval1: 'Phase 1', eval2: 'Phase 2',
                             funded: 'Funded' };

        function renderFunnel(f) {
            const stages = f.stages || [];
            const widest = Math.max(1, ...stages.map(s => s.reached || 0));

            document.getElementById('funnel-sub').innerHTML =
                '<b>' + (f.bought ?? 0) + '</b> bought · <b>'
                + (f.traded ?? 0) + '</b> traded · <b>'
                + (f.running ?? 0) + '</b> still running'
                + (f.erased ? ' · <b>' + f.erased + '</b> erased' : '');

            /* A SEGMENT WITH NOTHING IN IT IS NOT A ZERO-WIDTH SEGMENT, it is
               no segment: `flex:0` still renders the border radius and leaves
               a sliver of colour claiming something happened. */
            const seg = (n, cls, word) => !n ? '' :
                `<span class="${cls}" style="flex:${n}" title="${n} ${word}">`
                + (n) + '</span>';

            document.getElementById('funnel-stages').innerHTML = stages.map(s => {
                const width = (s.reached / widest) * 100;
                return '<div class="funnel-row">'
                    + '<span class="funnel-name">'
                    + escapeHtml(PHASE_NAME[s.stage] || s.stage) + '</span>'
                    + '<span class="funnel-reached" title="attempts that opened '
                    + 'this phase">' + s.reached + '</span>'
                    + '<span class="funnel-track"><span class="funnel-bar" '
                    + 'style="width:' + width.toFixed(1) + '%">'
                    + seg(s.cleared, 'funnel-cleared', 'cleared it')
                    + seg(s.blown, 'funnel-blown', 'blown here')
                    + seg(s.running, 'funnel-onit', 'still on it')
                    + '</span></span>'
                    /* No settled attempt means NO RATE. A zero there reads as
                       "everything that tried it failed", which is the opposite
                       of what an empty sample says. */
                    + '<span class="funnel-rate" title="cleared, of the ones '
                    + 'that settled">'
                    + (s.clear_rate == null ? '<span class="unset">—</span>'
                       : fNum(s.clear_rate * 100, 0) + '%') + '</span>'
                    + '<span class="funnel-money" title="what the hedge '
                    + 'returned in this phase, net of its own costs">'
                    + fSigned(s.hedge_net) + '</span>'
                    + '</div>';
            }).join('') || '<span class="hint">no attempt has opened a phase '
                          + 'yet.</span>';

            const endings = f.endings || [];
            document.getElementById('funnel-endings').innerHTML =
                endings.map(e => {
                    const live = e.how === 'running';
                    return '<tr>'
                        + '<td>' + endPill(e.how) + '</td>'
                        + '<td class="num">' + e.n + '</td>'
                        + '<td class="num">' + fNum(e.fee) + '</td>'
                        + '<td class="num">' + fSigned(e.hedge_net) + '</td>'
                        + '<td class="num">' + (e.payout
                            ? fNum(e.payout) : '<span class="unset">—</span>')
                        + '</td>'
                        + '<td class="num"><b>' + fSigned(e.net) + '</b>'
                        + (live ? ' <span class="hint">so far</span>' : '')
                        + '</td></tr>';
                }).join('') || '<tr><td colspan="6" class="hint">nothing has '
                              + 'ended yet.</td></tr>';

            /* THE LINE THE WHOLE DESIGN IS JUDGED BY. K is sized so that a
               full max-loss returns the sunk cost, so the attempts that BLEW
               should come to about zero between them -- and this is the first
               place on the page that can be read off directly. */
            const blown = endings.filter(e => e.how.startsWith('blown'));
            const n = blown.reduce((t, e) => t + e.n, 0);
            const net = blown.reduce((t, e) => t + e.net, 0);
            document.getElementById('funnel-foot').innerHTML = !n ? '' :
                '<b>' + n + '</b> attempt(s) have blown, for '
                + fSigned(net) + ' between them — <b>'
                + fSigned(net / n) + '</b> each. The hedge is sized so a full '
                + 'max-loss returns the fee exactly, so this is the number '
                + 'that should read about zero'
                + (f.erased ? '. The ' + f.erased + ' erased attempt(s) are '
                            + 'counted nowhere here: deleting a lineage says '
                            + 'it never belonged, which is not a loss' : '')
                + '.';
        }

        async function renderJourney() {
            const d = await getJSON('/factory/journey');
            if (!d) return;
            const attempts = d.attempts || [], tot = d.totals || {};

            // -- the three numbers that describe the whole experiment --------
            document.getElementById('journey-totals').innerHTML =
                  fCard('Attempts', tot.attempts ?? 0,
                        (tot.settled ?? 0) + ' settled · ' + (tot.running ?? 0)
                        + ' running'
                        + (tot.deleted_attempts
                           ? ' · ' + tot.deleted_attempts + ' erased'
                           : ''))
                + fCard('Spent on challenges', fNum(tot.fee),
                        'what the factory has cost to run')
                + fCard('Hedge + payouts', fSigned((tot.hedge_pnl ?? 0) + (tot.payout ?? 0)),
                        'what came back: ' + fNum(tot.payout) + ' in payouts')
                + fCard('NET', fSigned(tot.net),
                        'fees out, payouts in, hedge net of its own costs');

            // -- how far they got --------------------------------------------
            renderFunnel(d.funnel || {});

            // -- one block per attempt ---------------------------------------
            document.getElementById('journey-list').innerHTML = attempts.map(a => {
                const live = !a.closed_at;
                const open = live || String(a.account_id) === localStorage.getItem('tradesync_journey_open');
                const stages = (a.stages || []).map(s => {
                    const facts = [
                        'K <b>' + fNum(s.k_per_percent) + '</b>',
                        '<b>' + fNum(s.lots_per_prop_lot, 4) + '</b> lots/lot',
                        'sunk <b>' + fNum(s.sunk_at_entry, 0) + '</b>'
                            + (s.sunk_at_exit === null ? '' : ' → <b>' + fNum(s.sunk_at_exit, 0) + '</b>'),
                        '<b>' + (s.pairs ?? 0) + '</b> pairs',
                    ];
                    if (s.refusals) facts.push('<span class="bad"><b>' + s.refusals + '</b> refused</span>');
                    facts.push('hedge <b>' + fNum(s.hedge_pnl) + '</b>');
                    if (s.exec_cost) facts.push('cost <b>' + fNum(s.exec_cost) + '</b>');
                    if (s.avg_basis) facts.push('basis <b>' + fNum(s.avg_basis, 0) + '</b> pts');
                    if (s.booked_pass_cost) facts.push('booked <b>' + fNum(s.booked_pass_cost, 0) + '</b>');
                    return '<div class="jstage">'
                        + '<div class="jname">' + s.stage + '</div>'
                        + '<div class="jfacts">' + facts.join('') + '</div>'
                        + '<div class="jout">' + jPill(s.outcome) + '</div>'
                        + '</div>';
                }).join('');

                /* An attempt opened before v23 has no stage rows, and six on
                   this box were deleted outright. Saying so beats a blank that
                   reads as a failed fetch. */
                const note = (a.stages || []).length ? ''
                    : '<div class="jnote">No stage rows for this attempt — it ran '
                    + 'before the journey was recorded. Its fee, hedge P&L and '
                    + 'net above are still exact; only the stage-by-stage '
                    + 'breakdown is missing.</div>';

                return '<div class="jattempt' + (live ? ' live' : '')
                    + (open ? ' open' : '') + '" data-attempt="' + a.account_id + '">'
                    + '<div class="jhead">'
                    +   '<span class="jchev">▶</span>'
                    +   '<span class="jid">#' + a.account_id + '</span>'
                    +   '<span class="jfirm">' + (a.label || a.firm_id || '') + '</span>'
                    +   jPill(a.outcome)
                    +   '<span class="jfirm">' + (a.stages || []).length + ' stage'
                    +     ((a.stages || []).length === 1 ? '' : 's') + '</span>'
                    +   '<span class="jspacer"></span>'
                    +   '<span class="jfirm">fee ' + fNum(a.fee, 0) + '</span>'
                    // **A STAKE WITH NO CASH-FLOW ROW STILL HAS TO BE VISIBLE.**
                    // A lineage that entered at Phase 2 or funded was already
                    // owing hedge losses from the evaluations it did
                    // elsewhere. That money is gone from the float and is part
                    // of what this attempt had to win back, but it never
                    // passed through a `cash_flow` row -- so without this the
                    // net looks like it quietly ignored 1,200.
                    +   (a.carried_in > 0.005
                            ? '<span class="jfirm" title="hedge losses carried '
                              + 'in from earlier phases \u2014 already out of '
                              + 'the float, and part of the stake this attempt '
                              + 'had to win back">carried '
                              + fNum(a.carried_in, 0) + '</span>'
                            : '')
                    +   '<span class="jnet">' + fSigned(a.net_result) + '</span>'
                    + '</div>'
                    + '<div class="jbody">' + stages + note + '</div>'
                    + '</div>';
            }).join('') || '<p class="hint">no attempts yet — press ＋ to buy a '
                          + 'challenge and freeze K for Phase 1</p>';

            document.getElementById('journey-note').textContent =
                tot.deleted_attempts
                    ? tot.deleted_attempts + ' attempt(s) were deleted rather than '
                      + 'settled — a rehearsal is not a loss and does not count '
                      + 'in the pass rate'
                    : '';

            // -- every stage, flat -------------------------------------------
            /* **IN THE ORDER THEY HAPPENED.** `attempts` arrives newest
               account first and each one's stages are in `seq` order, so
               flattening them gave account-descending with chronology only
               INSIDE each account -- and attempts overlap in time, so the
               `ended` column read 16:36, 17:08, 15:39, 20 Oct, 21 Oct, 19
               Oct... which is not an order anybody can follow.

               A stage's own time is when it ENDED, or when it opened if it
               has not: a running stage is the newest thing on the page and
               belongs at the top, not wherever its account id happens to
               put it. */
            const rows = [];
            attempts.forEach(a => (a.stages || []).forEach(s => rows.push([a, s])));
            const stageWhen = (s) => s.closed_at || s.opened_at || '';
            rows.sort((x, y) => (stageWhen(y[1]) < stageWhen(x[1]) ? -1
                                 : stageWhen(y[1]) > stageWhen(x[1]) ? 1
                                 // Same instant: `seq` is the only thing that
                                 // can still order two stages of one attempt.
                                 : (y[1].seq || 0) - (x[1].seq || 0)));
            /* CLICK A STAGE, SEE THE LIFE IT BELONGS TO. The row already
               names the account; what it cannot show in twelve numeric
               columns is the SHAPE -- when the prop climbed and what the
               hedge was doing while it did. `data-journey` carries the
               account, not the stage: a stage is a window onto one lineage's
               life and the chart draws the whole of it, with the boundaries
               marked. */
            document.getElementById('journey-stages').innerHTML = rows.map(([a, s]) => '<tr class="rowlink" data-journey="' + a.account_id + '" data-stage="' + escapeHtml(s.stage) + '" title="open this stage\u2019s chart">'
                + '<td class="num lead">' + a.account_id + '</td>'
                + '<td>' + s.stage + '</td>'
                + '<td>' + jPill(s.outcome) + '</td>'
                + '<td class="num">' + fNum(s.k_per_percent) + '</td>'
                + '<td class="num">' + fNum(s.lots_per_prop_lot, 4) + '</td>'
                + '<td class="num">' + fNum(s.sunk_at_entry, 0) + '</td>'
                + '<td class="num">' + (s.sunk_at_exit === null ? '<span class="unset">—</span>' : fNum(s.sunk_at_exit, 0)) + '</td>'
                + '<td class="num">' + (s.pairs ?? 0) + '</td>'
                + '<td class="num' + (s.refusals ? ' bad' : '') + '">' + (s.refusals ?? 0) + '</td>'
                + '<td class="num">' + fSigned(s.hedge_pnl) + '</td>'
                + '<td class="num">' + fNum(s.exec_cost) + '</td>'
                + '<td class="num">' + (s.avg_basis ? fNum(s.avg_basis, 0) + ' pts' : '<span class="unset">—</span>') + '</td>'
                + '<td class="hint">' + (fmtWhen(s.closed_at) || (s.closed_at ? s.closed_at : 'running')) + '</td>'
                + '</tr>').join('');
            document.getElementById('journey-stages-empty').textContent = rows.length
                ? '' : 'no stage has been recorded yet — the next stage change writes the first row';
            const ssum = k => rows.reduce((x, [, s]) => x + (s[k] || 0), 0);
            document.getElementById('journey-stages-foot').innerHTML = rows.length
                ? '<tr><td colspan="7" class="lead">TOTAL</td>'
                + '<td class="num">' + ssum('pairs') + '</td>'
                + '<td class="num' + (ssum('refusals') ? ' bad' : '') + '">' + ssum('refusals') + '</td>'
                + '<td class="num">' + fSigned(ssum('hedge_pnl')) + '</td>'
                + '<td class="num">' + fNum(ssum('exec_cost')) + '</td>'
                + '<td colspan="2"></td></tr>' : '';

        }

        /* Open/close an attempt, and remember WHICH -- the poll rebuilds this
           list, and a rebuild that forgot would collapse the block someone is
           reading. Same rule the fleet table follows with its action menu. */
        document.getElementById('journey-list').addEventListener('click', (e) => {
            const head = e.target.closest('.jhead');
            if (!head) return;
            const card = head.parentElement;
            card.classList.toggle('open');
            const id = card.dataset.attempt;
            localStorage.setItem('tradesync_journey_open',
                card.classList.contains('open') ? id : '');
        });

        async function renderPreflight() {
            const pf = await getJSON('/factory/preflight');
            if (!pf) return;
            const mark = { ok: '✓', warn: '!', bad: '✗' };
            const box = document.getElementById('factory-preflight');
            /* What needs doing first; what is fine folded under one line. */
            const rank = { bad: 0, warn: 1 };
            const rowsAll = (pf.rows || []).slice().sort((x, y) =>
                (rank[x.state] ?? 2) - (rank[y.state] ?? 2));
            const pfRow = r => `
                <div class="pf-row ${r.state}">
                    <span class="pf-mark">${mark[r.state] || '·'}</span>
                    <span class="pf-label">${r.label}</span>
                    <span class="pf-detail">${r.detail || ''}</span>
                    ${r.fix ? `<span class="pf-fix">${r.fix}</span>` : ''}
                </div>`;
            const need = rowsAll.filter(r => r.state === 'bad' || r.state === 'warn');
            const fine = rowsAll.filter(r => !(r.state === 'bad' || r.state === 'warn'));
            const wasOpen = box.querySelector('details.pf-fine')?.open;
            const html = !rowsAll.length ? '<p class="hint">nothing reporting yet</p>'
                : need.map(pfRow).join('') + (fine.length
                    ? `<details class="pf-fine"${wasOpen ? ' open' : ''}><summary>✓ ${fine.length} ${
                        t(fine.length === 1 ? 'check is fine' : 'checks are fine')}</summary>${fine.map(pfRow).join('')}</details>` : '');
            if (box.dataset.html !== html) { box.innerHTML = html; box.dataset.html = html; }

            const bad = (pf.rows || []).filter(r => r.state === 'bad').length;
            const warn = (pf.rows || []).filter(r => r.state === 'warn').length;
            document.getElementById('factory-preflight-title').textContent =
                (pf.state === 'ok' ? '✅' : pf.state === 'warn' ? '🟡' : '🛑')
                + ' Preflight';
            setLogBadge('preflight', bad || warn, bad > 0);

            document.getElementById('factory-preflight-note').textContent =
                bad ? `${bad} thing${bad > 1 ? 's' : ''} would stop the next trade being hedged`
                    : (pf.state === 'warn'
                       ? 'the next trade would be hedged — with caveats below'
                       : 'the next prop trade would be hedged');
        }

        /* Lifecycle. Every one of these is irreversible and books money, so each
           confirms with the NUMBER it is about to write rather than a generic
           "are you sure" -- the figure is the thing worth checking. */
        const factoryLineage = () => shownLineage() && factoryCache.lineage;
        let editing = null;     // the account the edit dialog was opened on

        document.getElementById('btn-factory-passed').addEventListener('click', async () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }
            /* **A PASS USUALLY COMES WITH A NEW LOGIN.** The firm does not
               hand you the same account at a higher level — it issues a new
               one — so the same four fields as a purchase are offered here,
               and the same wiring phase runs. All optional: a firm that keeps
               the login, or a stage change being recorded after the fact, just
               leaves them blank. */
            const body = { outcome: 'passed', account_id: L.account_id };
            const list = (await loadTerminals()).filter(t => !t.is_master);
            const fields = [
                { name: 'login', label: 'New broker login',
                  hint: 'Books what the hedge actually paid on that stage and '
                        + 'freezes a new K for the next one. Irreversible.<br>'
                        + 'Blank if the firm kept the same login.' },
                { name: 'server', label: 'New server',
                  value: L.broker_server || '',
                  hint: 'exactly as the terminal spells it, spaces and all' },
            ];
            if (list.length) {
                fields.push(
                    { name: 'password', label: 'Password', type: 'password',
                      hint: 'blank keeps the one stored in the terminal' },
                    { name: 'terminal', label: 'Which terminal', type: 'select',
                      hint: 'leave on “do not wire” to only book the pass',
                      options: [['', '— do not wire a terminal now —']].concat(
                          list.map(t => [t.terminal, terminalLabel(t)])) });
            }
            const got = await ask(`Account ${L.account_id} passed ${L.stage}`,
                                  fields, 'Book the pass');
            if (!got) return;                  // cancelled: nothing booked
            ['login', 'server', 'password', 'terminal'].forEach(k => {
                if (got[k]) body[k] = got[k];
            });
            const result = await post('/factory/advance', body);
            if (result) {
                toast(`${result.from} → ${result.to}, K ${result.k_per_percent.toFixed(2)}`, 'good');
                wiringToast(result.wiring);
                renderFactory();
                journeyAt = 0; maybeRenderJourney(true);
            }
        });

        document.getElementById('btn-factory-blown').addEventListener('click', async () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }
            // Show what it will settle at BEFORE it settles. If that is not near
            // zero the hedge did not do its job, and that is worth seeing now
            // rather than in the history table afterwards.
            if (!await yes(`Account ${L.account_id} BLOWN at ${L.stage}.\n\n`
                + `It will settle at about ${L.net_if_it_fails_now.toFixed(2)} `
                + `— the model says ~0.\n\nThis closes the lineage. Irreversible.`)) return;
            const result = await post('/factory/advance',
                { outcome: 'blown', account_id: L.account_id });
            if (result) {
                toast(`lineage closed, net ${result.net_result.toFixed(2)}`,
                      Math.abs(result.net_result) < 50 ? 'good' : 'bad');
                renderFactory();
                journeyAt = 0; maybeRenderJourney(true);
            }
        });

        document.getElementById('btn-factory-graduate').addEventListener('click', async () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }
            if (L.stage !== 'funded') {
                toast(`account is at ${L.stage} — only a funded account pays out`, 'bad');
                return;
            }
            // MONEY, AS A NUMBER FIELD. `Number('abc')` is NaN,
            // `NaN.toFixed(2)` is the STRING "NaN" and `JSON.stringify(NaN)`
            // is `null`, so a typo read "Bank NaN and RETIRE account 15" and
            // then posted a payout of nothing. `ask` rejects a non-number
            // before it ever returns one.
            const paid = await ask('💰 Bank the first payout', [
                { name: 'net', label: 'NET actually received', type: 'number',
                  required: true,
                  hint: 'after the firm’s split and any wire fee — what '
                        + 'landed, not what was requested' },
            ], 'Bank it');
            if (!paid || paid.net === null) return;
            const banked = paid.net;
            /* **I11 ON THE FACE OF THE DIALOG, NOT AS A VETO.** The first
               payout retires the hedge whatever the lineage still owes, and
               most lineages owe something at that moment: K is frozen per
               stage, so a challenge that climbed before it passed bled the
               hedge on the way up and the sunk grew behind the cover. The
               press is still yours -- cash is sometimes needed for reasons
               this ledger knows nothing about -- but it must not be a
               SILENT press. `owed_now` is the server's figure and is the
               same expression the carry sums over, so this line and the
               next lineage's default stake cannot disagree. */
            const owed = Number(L.owed_now || 0);
            const left = Math.round((owed - banked) * 100) / 100;
            const verdict = left > 0.005
                ? `\n\nSTILL SHORT ${fNum(left, 2)} after this payout.\n`
                  + `The lineage sank ${fNum(owed, 2)} the hedge has not `
                  + `returned, and retiring it here does not recover it. It `
                  + `is offered as carried_in on the next lineage - take it, `
                  + `or it is a real loss recorded nowhere.`
                : `\n\nThis squares the lineage: ${fNum(owed, 2)} was `
                  + `outstanding, so the payout clears it by ${fNum(-left, 2)}.`;
            if (!await yes(`Bank ${fNum(banked, 2)} and RETIRE account ${L.account_id}.`
                + verdict
                + `\n\nIt becomes risk-free capital and leaves the factory: `
                + `hedging stops and the mandate is revoked. Seat it on the `
                + `ladder when you are ready.`)) return;
            const result = await post('/factory/graduate',
                { net: banked, account_id: L.account_id });
            if (result) {
                toast((result.unrecovered > 0.005
                       ? `graduated owing ${fNum(result.unrecovered, 2)} \u2014 carry it into the next lineage`
                       : `graduated — lineage net ${result.net_result.toFixed(2)}`),
                      result.unrecovered > 0.005 ? 'warn' : 'good');
                renderFactory();
                journeyAt = 0; maybeRenderJourney(true);
            }
        });

        /* ---- BUYING A CHALLENGE ----------------------------------------

           **The old form asked for a firm and a fee and showed neither the K
           it was about to freeze nor what that K would return.** Its own hint
           said the fee IS the sunk cost K is derived from and that a wrong
           price is a wrong hedge size for the whole lineage -- and then the
           number went into a box and the account existed. You found out what
           it bought from a toast, afterwards.

           Changing the firm changed the target, the fail line and the list
           price, and nothing on the screen moved, because `ask()` renders a
           static list of fields and cannot re-read anything.

           So: its own dialog, and every figure below the fold comes from
           `/factory/lineage/preview`, which is `hedger.quote` -- the same
           arithmetic `start_stage` will freeze. The screen cannot disagree
           with the button. */
        let buyFirms = [];
        let buyPreview = null;
        let buyTimer = null;

        function buyBody() {
            const num = (id) => {
                const v = document.getElementById(id).value.trim();
                if (v === '') return null;
                const n = Number(v);
                return Number.isFinite(n) ? n : null;
            };
            const body = { firm_id: document.getElementById('buy-firm').value,
                           phase: document.getElementById('buy-phase').value };
            const fee = num('buy-fee'), open_ = num('buy-open'),
                  carried = num('buy-carried');
            if (fee !== null) body.fee = fee;
            if (open_ !== null) body.opening_balance = open_;
            /* `carried_in`, never `sunk_cost`: the server adds the fee. See
               `factory._resolve_stake` -- it still takes `sunk_cost` for the
               CLI and anything already posting to the API, but a screen that
               sends a total nobody typed is how the two spellings got
               confused in the first place. */
            if (carried !== null) body.carried_in = carried;
            /* WHICH ACCOUNT IT IS. This was sent only when a VPS terminal was
               picked too, so on any other host a challenge was bought with no
               login and had to be opened again to be given one. */
            const text = id => document.getElementById(id).value.trim();
            if (text('buy-login')) body.broker_login = text('buy-login');
            if (text('buy-server')) body.broker_server = text('buy-server');
            if (text('buy-label')) body.label = text('buy-label');
            return body;
        }

        function buyRow(label, value, why, tone) {
            return `<div class="bp-row"><span>${label}${why ? info(why) : ''}</span><b${
                tone ? ` class="${tone}"` : ''}>${value}</b></div>`;
        }

        async function refreshBuyPreview() {
            const el = document.getElementById('buy-preview');
            const ok = document.getElementById('buy-ok');
            if (!el) return;
            let p = null;
            try {
                p = await post('/factory/lineage/preview', buyBody(),
                               { quiet: true });
            } catch (e) { /* reported below */ }
            buyPreview = p;
            if (!p || !p.ok) {
                el.innerHTML = '<div class="bp-note bad">'
                    + escapeHtml(p && (p.reason || p.error) ? (p.reason || p.error)
                                 : 'the preview could not be read')
                    + '</div>';
                ok.disabled = true;
                return;
            }
            const fail = p.starting_balance * (1 - p.max_loss_pct / 100);
            const target = p.starting_balance * (1 + p.target_pct / 100);
            const lots = p.prop_lots_affordable;
            el.innerHTML =
                `<div class="bp-head">What will be frozen</div>`
                /* **THE SUM, SPELLED OUT.** The form used to take the fee and
                   the TOTAL sunk cost, and nothing said whether the total
                   included the fee. It did. Now it takes the fee and the
                   part that happened elsewhere, and the addition is on the
                   screen so there is nothing left to assume. */
                + buyRow('Total to win back',
                         fNum(p.sunk_cost, 2),
                         [['fee', fNum(p.fee, 2)],
                          ['already lost', fNum(p.carried_in, 2)]])
                + buyRow('Stage', `${escapeHtml(p.stage)} · target +${fNum(p.target_pct, 1)}%`
                         + ` · fails at −${fNum(p.max_loss_pct, 2)}%`)
                + buyRow('Opens at', fNum(p.opening_balance, 2))
                + buyRow('Fall it can cover',
                         `${fNum(p.cover_points, 2)} pts · down to ${fNum(fail, 2)}`)
                + buyRow('Climb to its target',
                         `${fNum(p.climb_points, 2)} pts · up to ${fNum(target, 2)}`)
                + buyRow('K', `${fNum(p.k_per_percent, 2)} per point`,
                         p.hedge_ratio == null ? '' : [
                             ['hedge ratio', fNum(p.hedge_ratio, 2)],
                             ['to win back', fNum(p.sunk_cost, 2)],
                             ['fall it covers', fNum(p.cover_points, 2) + ' pts'],
                             'Ratio × to win back ÷ the fall, plus what the hedge has cost to run.'])
                + (p.hedge_ratio != null && Math.abs(p.hedge_ratio - 1) > 0.005
                    ? buyRow('Hedge ratio',
                             fNum(p.hedge_ratio, 2),
                             `A blow-up returns ${(p.hedge_ratio * 100).toFixed(0)}% `
                             + `of what was spent. 1.00 is full cover.`)
                    : '')
                + buyRow('Hedge per prop lot', fNum(p.lots_per_prop_lot, 4) + ' lots')
                + buyRow('The float can carry',
                         `${fNum(p.capacity_lots, 2)} lots`
                         + (lots ? ` → about ${fNum(lots, 0)} prop lots` : ''))
                + `<div class="bp-head">What it means</div>`
                /* THE TWO LINES THE WHOLE SCREEN IS FOR. The model's claim,
                   stated before you commit rather than discovered after. */
                + buyRow('If it blows',
                         `hedge +${fNum(p.expected_fail_gain, 2)}`,
                         `Against the ${fNum(p.sunk_cost, 2)} at stake.`, 'good')
                + buyRow('If it passes',
                         `hedge \u2212${fNum(p.expected_pass_cost, 2)}`,
                         'The cost of the cover. It is added to what the next stage has to win back.', 'bad')
                + (p.funded ? buyRow('Once funded', p.funded.impossible
                        ? 'cannot break even'
                        : `breaks even at +${fNum(p.funded.break_even_pct, 2)}%`,
                    [['spent by then', fNum(p.funded.sunk, 2)],
                     ['each 1% pays', fNum(p.funded.pays, 2), 'good'],
                     ['its hedge costs', fNum(p.funded.costs, 2), 'bad'],
                     p.funded.impossible
                         ? 'The hedge would cost more than the payout. A wider funded max loss, a higher split or a smaller fee changes it.'
                         : 'What the funded account must climb before a payout leaves you ahead.'],
                    p.funded.impossible ? 'bad' : '') : '')
                + (p.blocked
                    ? `<div class="bp-note bad">${escapeHtml(p.blocked)}</div>` : '')
                /* The sunk cost is the one field on this form that can invert
                   the model's incentive, so the moment it claims more was
                   spent than this purchase costs, it says so. */
                + (p.carried_in > 0.005
                    ? `<div class="bp-note warn">This says the hedge already
                       lost <b>${fNum(p.carried_in, 2)}</b> on this account
                       before today, on top of the ${fNum(p.fee, 2)} fee. That
                       money has to be real and already out of the float. If
                       it is not, the hedge is sized
                       ${fNum(p.sunk_cost / Math.max(p.fee, 1), 1)}× too big, a
                       blow-up returns ${fNum(p.expected_fail_gain, 2)} against
                       ${fNum(p.fee, 2)} really spent, and failing this account
                       becomes the outcome worth having.</div>` : '')
                + (p.bankroll !== null && p.bankroll !== undefined
                    ? buyRow('Bankroll now', fNum(p.bankroll, 2),
                        'The fee comes off this, and it may go negative. Money '
                        + 'lost in earlier phases was taken when it was lost, so '
                        + 'it sizes the hedge and is not charged again.')
                    : '');
            ok.disabled = !!p.blocked;
        }

        function buyPreviewSoon() {
            clearTimeout(buyTimer);
            buyTimer = setTimeout(refreshBuyPreview, 180);
        }

        document.getElementById('btn-factory-open').addEventListener('click', async () => {
            try {
                const f = await getJSON('/control/firms');
                buyFirms = f.firms || [];
            } catch (e) { buyFirms = []; }
            if (!buyFirms.length) {
                // Not a dead end: add the firm here, and the purchase follows.
                afterFirm = () => document.getElementById('btn-factory-open').click();
                openFirm(null);
                toast('First the firm — its rules decide the hedge size', 'good');
                return;
            }
            const sel = document.getElementById('buy-firm');
            sel.innerHTML = buyFirms.map(x => {
                const bits = [x.firm_id];
                if (x.eval_start_balance) bits.push(fNum(x.eval_start_balance, 0));
                if (x.eval_p1_target_pct != null && x.eval_fail_pct != null) {
                    bits.push(`+${fNum(x.eval_p1_target_pct, 1)}%`
                              + ` / −${fNum(x.eval_fail_pct, 2)}%`);
                }
                if (x.eval_fee) bits.push('list ' + fNum(x.eval_fee, 2));
                return `<option value="${escapeHtml(x.firm_id)}">`
                       + escapeHtml(bits.join('  ·  ')) + '</option>';
            }).join('');
            document.getElementById('buy-phase').value = 'eval1';
            ['buy-fee', 'buy-open', 'buy-carried', 'buy-label',
             'buy-login', 'buy-password', 'buy-server']
                .forEach(id => { document.getElementById(id).value = ''; });
            syncBuyFeePlaceholder();
            // Awaited: the dialog must not open with an empty picker and fill
            // itself in under the cursor a moment later.
            await Promise.all([fillTerminalPicker(), fillWaitingLogins()]);
            document.getElementById('buy-more').open = false;
            openModal('dlg-buy');
            await refreshBuyPreview();
            // Money to carry is a decision, so it is not left folded away.
            if (buyPreview && buyPreview.carry_available > 0.005) {
                document.getElementById('buy-more').open = true;
            }
        });

        /* **THE TERMINALS ALREADY RUNNING WITH NO CHALLENGE.** An agent reports
           the login it is on, so there is nothing to copy off another screen:
           one waiting is filled in, several are one click each. */
        async function fillWaitingLogins() {
            const host = document.getElementById('buy-waiting');
            let roles = [];
            try { roles = (await getJSON('/factory/state')).roles || []; }
            catch (e) { /* the box stays typeable */ }
            const free = roles.filter(r => r.role === 'prop' && r.broker_login
                && r.status === 'online' && !r.claimed_by);
            host.innerHTML = free.length
                ? '<span class="hint">Connected, no challenge yet:</span> '
                  + free.map(r => `<button type="button" class="btn ghost"
                        data-login="${escapeHtml(String(r.broker_login))}"
                        data-server="${escapeHtml(r.broker_server || '')}">${
                        escapeHtml(String(r.broker_login))} \u00b7 ${
                        escapeHtml(r.node_id)}</button>`).join(' ')
                : '';
            if (free.length === 1) useLogin(free[0].broker_login,
                                            free[0].broker_server);
        }

        function useLogin(login, server) {
            document.getElementById('buy-login').value = login || '';
            if (server) document.getElementById('buy-server').value = server;
        }

        document.getElementById('buy-waiting').addEventListener('click', (event) => {
            const b = event.target.closest('button[data-login]');
            if (!b) return;
            useLogin(b.dataset.login, b.dataset.server);
            refreshBuyPreview();
        });

        function syncBuyFeePlaceholder() {
            const id = document.getElementById('buy-firm').value;
            const firm = buyFirms.find(x => x.firm_id === id);
            const hint = document.getElementById('buy-fee-hint');
            const box = document.getElementById('buy-fee');
            if (firm && firm.eval_fee) {
                box.placeholder = fNum(firm.eval_fee, 2);
                hint.textContent = 'blank = list price ' + fNum(firm.eval_fee, 2);
            } else {
                box.placeholder = '0.00';
                hint.textContent = 'this firm has no list price on file';
            }
        }

        ['buy-firm', 'buy-phase'].forEach(id =>
            document.getElementById(id).addEventListener('change', () => {
                if (id === 'buy-firm') syncBuyFeePlaceholder();
                refreshBuyPreview();
            }));
        ['buy-fee', 'buy-open', 'buy-carried', 'buy-login'].forEach(id =>
            document.getElementById(id).addEventListener('input', buyPreviewSoon));

        /* ---- the terminals, and the fields that point one at an account ----

           `null` means not asked yet; `[]` means this is not the fleet host,
           which is the normal answer on the PC where this dashboard also runs
           against a copy of the database. */
        let buyTerminals = null;
        let buyServers = [];

        async function loadTerminals() {
            try {
                const r = await getJSON('/factory/terminals');
                buyTerminals = (r && r.fleet_host) ? (r.terminals || []) : [];
                buyServers = (r && r.servers) || [];
            } catch (e) { buyTerminals = []; buyServers = []; }
            return buyTerminals;
        }

        /* What each terminal is HOLDING, not just its name. "MT5-3" means
           nothing to anybody; "MT5-3 — 14175376 · FundedNext-Server 2" is the
           difference between picking a spare terminal and taking over the one
           running an FTMO slave. */
        function terminalLabel(t) {
            const held = t.login
                ? t.login + (t.server ? '  ·  ' + t.server : '')
                : 'nothing stored';
            return `${t.terminal}  —  ${held}`
                   + (t.is_master ? '  ·  THE MASTER — not a destination' : '')
                   + (t.expert ? '  ·  ' + t.expert : '')
                   + (t.has_password ? '' : '  ·  no password stored');
        }

        /* The master is listed and DISABLED rather than hidden. Hiding it
           invites "where is MT5-M, is the box broken?"; showing it greyed out
           with the reason on it answers the question before it is asked. The
           server refuses it too — see `wiring.wire_from_account`. */
        const terminalOptions = (list, blankLabel) =>
            `<option value="">${escapeHtml(blankLabel)}</option>`
            + list.map(t => `<option value="${escapeHtml(t.terminal)}"`
                            + `${t.is_master ? ' disabled' : ''}>`
                            + `${escapeHtml(terminalLabel(t))}</option>`).join('');

        async function fillTerminalPicker() {
            const list = await loadTerminals();
            const wrap = document.getElementById('buy-wiring');
            const sel = document.getElementById('buy-terminal');
            wrap.style.display = list.length ? '' : 'none';
            if (!list.length) return;
            sel.innerHTML = terminalOptions(
                list, '— do not wire a terminal now —');
            document.getElementById('buy-server-names').innerHTML =
                buyServers.map(s => `<option value="${escapeHtml(s)}">`).join('');
        }

        /* **ONLY AT SUBMIT TIME, NEVER IN `buyBody()`.** That function also
           feeds the live preview, which posts on every keystroke — and a
           password must not ride along on a request whose only job is to
           render a number back onto the screen. */
        function buyWiringFields() {
            const val = id => (document.getElementById(id).value || '').trim();
            const out = {};
            const terminal = val('buy-terminal');
            if (!terminal) return out;              // bought, not wired
            out.terminal = terminal;
            const pw = document.getElementById('buy-password').value;
            if (pw) out.password = pw;
            return out;
        }

        /* The wiring phase reports a list of steps, and the only question worth
           answering out loud is "is the terminal on the new account". When it
           is not, the step that failed is named: the purchase is already
           committed and safe, and what is left is a retryable box problem. */
        function wiringToast(w) {
            if (!w) return;
            if (w.ok && w.verified) {
                toast(`${w.terminal} is logged into ${w.login} and the agent `
                      + `sees it`, 'good');
                return;
            }
            const failed = (w.steps || []).filter(s => !s.ok).map(s => s.step);
            const why = w.error || w.why || '';
            toast('the lineage is saved, but the terminal is NOT confirmed'
                  + (failed.length ? ` — ${failed.join(', ')} failed` : '')
                  + (why ? `: ${why}` : '')
                  + '. Use 🔌 to run it again.', 'bad');
        }

        /* Move a live lineage onto a terminal: the retry for a purchase whose
           fee went through but whose restart did not, and the way to change
           terminals later. Reads the login and server off the account row —
           they are not asked for again, because the database is where they
           are allowed to be decided. */
        document.getElementById('btn-factory-wire').addEventListener('click', async () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }
            /* `ask()` renders a plain <select> with no per-option disabling,
               so the master is filtered out here rather than shown greyed the
               way the purchase dialog shows it. */
            const list = (await loadTerminals()).filter(t => !t.is_master);
            if (!list.length) {
                toast('no slave MT5 terminals on this host', 'bad'); return;
            }
            const got = await ask(`Terminal for account ${L.account_id}`, [
                { name: 'terminal', label: 'Which terminal', type: 'select',
                  required: true,
                  hint: `it will be pointed at ${L.broker_login || 'this '
                        + 'account’s login'}, then restarted`,
                  options: list.map(t => [t.terminal, terminalLabel(t)]) },
                { name: 'password', label: 'Password', type: 'password',
                  hint: 'blank keeps the one already stored in that terminal' },
            ], 'Wire it');
            if (!got) return;
            const result = await post('/factory/wire',
                Object.assign({ account_id: L.account_id }, got));
            if (!result) return;
            wiringToast(result);
            renderFactory();
        });

        document.getElementById('form-buy').addEventListener('submit', async (event) => {
            event.preventDefault();
            /* THE PREVIEW IS THE GATE. It is the same body and the same
               arithmetic, so if it says blocked the server would refuse --
               and being told why here beats a red toast. */
            if (buyPreview && buyPreview.blocked) {
                toast(buyPreview.blocked, 'bad');
                return;
            }
            const result = await post('/factory/lineage',
                Object.assign(buyBody(), buyWiringFields()));
            if (!result) return;
            closeModal('dlg-buy');
            toast(`lineage #${result.account_id} open at ${result.stage}, `
                  + `K ${fNum(result.k_per_percent, 2)}`
                  + (document.getElementById('buy-login').value.trim()
                      ? ` \u00b7 ${document.getElementById('buy-login').value.trim()}` : ''),
                  'good');
            // The float check monitors and never refuses a purchase; what
            // it found is said here, beside the purchase it is about.
            if (result.warning) toast(result.warning, 'warn');
            factoryFocus = Number(result.account_id);
            wiringToast(result.wiring);
            renderFactory();
            journeyAt = 0; maybeRenderJourney(true);
            hedgeAt = 0; maybeRenderHedge(true);
        });

        /* Correct, and erase. Deliberately NOT part of the lifecycle row above:
           `passed`, `blown` and `graduate` record what HAPPENED to a challenge
           and are counted in the pass rate, the friction estimate and the net.
           A fee typed wrong, or a lineage opened to rehearse the setup, is not
           an outcome — booking it as one would corrupt exactly the numbers this
           page exists to measure. */
        document.getElementById('btn-factory-edit').addEventListener('click', () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }
            editing = L;
            document.getElementById('fe-which').textContent =
                `account ${L.account_id} · ${L.firm_id} · ${L.stage}`;
            // Pre-filled with what is there, so the dialog shows the current
            // truth rather than asking you to remember it.
            document.getElementById('fe-fee').value = (L.fee_paid ?? 0).toFixed(2);
            document.getElementById('fe-carried').value =
                (L.carried_in ?? 0).toFixed(2);
            document.getElementById('fe-label').value = L.label || '';
            document.getElementById('fe-login').value = L.broker_login || '';
            document.getElementById('fe-server').value = L.broker_server || '';
            document.getElementById('fe-note').value = '';
            openModal('dlg-factory-edit');
        });

        document.getElementById('form-factory-edit').addEventListener('submit', async (event) => {
            event.preventDefault();
            const L = editing;
            if (!L) return;
            const body = { account_id: L.account_id };
            const val = id => document.getElementById(id).value.trim();

            const fee = val('fe-fee');
            // Only send the fee if it actually moved: an unchanged box must not
            // re-freeze K and bump the mandate for nothing.
            if (fee !== '' && Math.abs(Number(fee) - (L.fee_paid ?? 0)) > 0.005) {
                body.fee = Number(fee);
            }
            const carried = val('fe-carried');
            if (carried !== ''
                    && Math.abs(Number(carried) - (L.carried_in ?? 0)) > 0.005) {
                body.carried_in = Number(carried);
            }
            [['fe-label', 'label'], ['fe-login', 'broker_login'],
             ['fe-server', 'broker_server'], ['fe-note', 'note']].forEach(([id, key]) => {
                const v = val(id);
                if (v !== '') body[key] = v;
            });

            if ((body.fee !== undefined || body.carried_in !== undefined)
                && L.stage !== 'eval1'
                && !await yes(`This lineage is at ${L.stage}.\n\n`
                    + `Changing the stake shifts the sunk cost and re-freezes K `
                    + `mid-lineage. Friction already booked by a passed stage is `
                    + `kept — only the price moves.`)) return;

            const result = await post('/factory/lineage/edit', body);
            if (!result) return;                       // post() surfaced the refusal
            toast(result.k_per_percent !== undefined
                    ? `corrected — K now ${result.k_per_percent.toFixed(2)} $/1%`
                    : 'lineage corrected', 'good');
            closeModal('dlg-factory-edit');
            renderFactory();
        });

        document.getElementById('btn-factory-delete').addEventListener('click', async () => {
            const L = factoryLineage();
            if (!L) { toast('nothing on the line', 'bad'); return; }

            // Show what dies BEFORE asking. "Delete the lineage" means one thing
            // to the person clicking and another to eleven tables.
            const pv = await getJSON(`/factory/lineage/delete?account_id=${L.account_id}`);
            if (!pv || pv.ok === false) {
                toast((pv && pv.reason) || 'could not read what this would destroy', 'bad');
                return;
            }
            const rows = (pv.destroys || [])
                .map(r => `  ${r.rows} × ${r.table} — ${r.why}`).join('\n')
                || '  nothing else references it';

            if (!await yes(`DELETE account ${pv.account_id} (${pv.label}).\n\n`
                + `This erases it, not settles it. Use ▼ instead if the challenge `
                + `was really bought and lost — that counts in the pass rate; this `
                + `does not.\n\n`
                + `Destroys:\n${rows}\n\n`
                + `hedge pairs ${pv.hedge_pairs} · net ${pv.net_result.toFixed(2)}\n\n`
                /* WHAT IT LEAVES AT THE BROKER. Deleting a record cannot move
                   a balance at Exness, and an operator who thinks it can will
                   square the account by hand and not record it -- which is
                   how two unexplained movements got onto the float on 22 Oct
                   and cancelled each other so neatly that nothing noticed. */
                + (pv.leaves_behind ? pv.leaves_behind + '\n\n' : '')
                + `Cannot be undone.`)) return;

            /* THE ID TYPED BACK, and the one question only the operator can
               answer. Deleting the account destroys its cash_flow rows, the
               fee among them — so `available` RISES by it. On 16 Oct 2026
               attempt 17 was bought and deleted minutes later and the bankroll
               gained 600 for money that had genuinely left: deleting the
               RECORD of a purchase does not un-pay a prop firm.

               The default keeps the expense, because that is the answer that
               cannot invent money. `No` is a real answer too — a lineage
               opened against the wrong firm, or as a rehearsal, never cost
               anything. */
            const fields = [
                { name: 'confirm', label: `Type ${pv.account_id} to confirm`,
                  required: true,
                  hint: 'the id, typed back — this cannot be undone' },
            ];
            if (pv.fee > 0) fields.push(
                { name: 'keep_fee', label: `Was the ${fNum(pv.fee, 2)} fee actually paid?`,
                  type: 'select', value: 'yes',
                  options: [['yes', 'Yes — keep it as a bankroll expense'],
                            ['no', 'No — remove it too, nothing left my pocket']],
                  hint: 'keeping it erases the attempt and leaves the money '
                        + 'spent. Removing it hands ' + fNum(pv.fee, 2)
                        + ' back to the bankroll.' });

            const answer = await ask(`🗑 Delete account ${pv.account_id}`, fields,
                                     'Delete it');
            if (!answer) return;
            if (String(answer.confirm).trim() !== String(pv.account_id)) {
                toast('that is not the account id — nothing deleted', 'bad');
                return;
            }
            const result = await post('/factory/lineage/delete',
                                      { account_id: pv.account_id,
                                        confirm: String(answer.confirm).trim(),
                                        keep_fee: answer.keep_fee !== 'no' });
            if (result) {
                toast(`account ${result.account_id} deleted (${result.rows_deleted} rows)`
                      + (result.fee_kept
                         ? ` — the ${fNum(result.fee_kept, 2)} fee stays spent` : ''),
                      'good');
                renderFactory();
                journeyAt = 0; maybeRenderJourney(true);
            }
        });

        /* **THE WIN SIDE, IN THE SAME GRID AS THE FAIL SIDE.** Sunk cost,
           recovered if it fails and net if it fails all answer "what does this
           cost and what does it return"; so does this, from the other
           direction. It spent two releases as a full-width band of its own,
           which made a four-line card out of one number.

           `Open pairs` gave up the slot: it is a liveness reading and belongs
           with the pairs table it describes, not among the economics.

           THE HEADLINE IS THE NUMBER TO AIM AT, NOT THE ONE ON FILE. It used
           to read the stored target first and fall back to the firm's figure,
           so an account at eval2 announced "5.000%" while the system had
           already worked out 2.30%. A target fixed by hand wins; otherwise
           the tracked suggestion leads and the firm's number is context. */
        function payoutCard(L) {
            const P = L && L.payout;
            const cons = consSection(L);
            if (!P) return cons ? `<div class="glass-panel metric-card">
                <div class="metric-title">Payout</div>${cons}</div>` : '';
            if (P.impossible) {
                return `<div class="glass-panel metric-card tone-danger">
                    <div class="metric-title">Payout plan
                        ${info([['already spent', fNum(P.sunk_at_funded, 2)],
                                ['cover per 1%', fNum(P.k_at_funded, 2)],
                                ['your split', fNum(P.split_pct, 0) + '%'],
                                P.why])}</div>
                    ${statRow(
                        stat('+' + fNum(P.per_point.to_bank, 2), 'paid per 1%', 'good'),
                        stat('\u2212' + fNum(P.per_point.hedge_cost, 2), 'hedge per 1%', 'bad'))}
                    <div class="card-call bad">cannot break even</div>${cons}</div>`;
            }
            const shown = P.target_is_set ? P.target : (P.suggested || P.target);
            const tag = P.target_is_set ? 'fixed' : (P.tracking ? 'tracking' : '');
            return `<div class="glass-panel metric-card payout-card">
                <div class="metric-title">Payout
                    ${tag ? `<span class="payout-tag">${tag}</span>` : ''}
                    <!-- ALWAYS RENDERED, not only while the target is
                         fixed. Hiding it whenever it was not applicable meant
                         the one state you look at most -- tracking -- never
                         showed that the control exists, so there was nothing
                         to find when you later wanted it. Idempotent: pressing
                         it while it already tracks re-asserts the same thing. -->
                    <span class="card-btns">
                      <button class="card-btn" data-act="payout-auto"
                              title="${P.target_is_set
                                  ? 'Drop your figure and go back to the tracked one, recomputed from the ledger every tick.'
                                  : 'Already tracking the ledger. This re-asserts it.'}"
                              ${P.target_is_set ? '' : 'aria-pressed="true"'}
                        >auto</button><button class="card-btn" data-act="payout-manual"
                              title="Set it by hand. Leaving the field blank does the same as the auto button."
                        >edit</button>
                    </span>
                    ${info([
                        ['to your bank', fNum(shown.to_bank, 2)],
                        ['net after the hedge', fNum(shown.net, 2),
                            shown.net >= 0 ? 'good' : 'bad'],
                        ['break-even', `${fNum(P.break_even.pct, 2)}%`, 'bad'],
                        ["the firm's figure", `${fNum(P.firm_lock_pct, 1)}%`],
                        ['each point banks', `${fNum(P.per_point.to_bank, 2)} at the ${fNum(P.split_pct, 0)}% split`],
                        ['each point costs', `${fNum(P.per_point.hedge_cost, 2)} of float, in full`],
                        ['edge', `${fNum(P.per_point.edge, 2)} a point`, 'good'],
                        ['RR', `target ÷ the next trade's risk (${fRisk(P.risk_pct)})`],
                        (P.projected ? ['projected from', `${P.stage} — exact once funded`] : null),
                        ['mode', P.target_is_set
                            ? 'fixed by hand — press auto to track again'
                            : 'tracking — recomputed from the ledger every tick'],
                        'Below break-even you are paying to play.',
                    ])}
                </div>
                <!-- **AND WHAT IT ASKS OF ONE TRADE.** A percent of the
                     starting balance says nothing about whether that is a
                     morning or a month; against what the next trade risks it
                     is an R multiple, which is the unit a trade is planned
                     in. -->
                <!-- TWO FIGURES, NOT FOUR. The target and what it asks of
                     one trade are the decision; what it banks and what it
                     nets are the consequence, and they were wrapping the row
                     onto a second line to say so. They are in the tooltip. -->
                ${statRow(
                    stat(fNum(shown.pct, 2) + '%', 'target'),
                    shown.rr == null ? '' : stat('1:' + rrText(shown.rr), 'RR needed', 'dim'))}
                ${cons}
              </div>`;
        }

        document.getElementById('panel-factory').addEventListener('click', async (event) => {
            const act = event.target.dataset.act;
            const ticket = Number(event.target.dataset.id);
            const pairAcct = Number(event.target.dataset.acct) || undefined;

            /* ONE CONTROL, BOTH WAYS. A figure fixes the target and stops it
               tracking; a BLANK field hands it back to the tracker. A separate
               "go back to automatic" button would be a second thing to find
               for an action nobody performs twice. */
            /* The same door as a blank field in `edit`, which is what it
               does -- but an operator who fixed a number and wants the tracked
               one back should not have to discover that an empty box means
               "resume". */
            if (act === 'payout-auto') {
                const L = factoryLineage();
                if (!L) { toast('nothing on the line', 'bad'); return; }
                const result = await post(
                    '/control/accounts/' + L.account_id + '/payout-target',
                    { target_pct: null });
                if (!result) return;
                toast('tracking the suggestion again', 'good');
                renderFactory();
                return;
            }

            if (act === 'payout-manual') {
                const L = factoryLineage();
                if (!L) { toast('nothing on the line', 'bad'); return; }
                const P = L.payout || {};
                const got = await ask('Payout target', [
                    { name: 'target_pct', label: 'Take the payout at %',
                      type: 'number',
                      value: P.target_is_set ? P.target_pct : '',
                      hint: 'percent of the STARTING balance the account must '
                            + 'gain. Break-even is '
                            + (P.break_even ? fNum(P.break_even.pct, 3) : '?')
                            + '% \u2014 below it you are paying to play. '
                            + 'LEAVE IT BLANK to let it track the suggestion '
                            + 'again, which is what it does by default.' },
                ], 'Set it');
                if (!got) return;
                const raw = got.target_pct;
                const pct = (raw === null || raw === '') ? null : Number(raw);
                const result = await post(
                    '/control/accounts/' + L.account_id + '/payout-target',
                    { target_pct: pct });
                if (!result) return;
                toast(pct === null
                        ? 'tracking the suggestion again'
                        : 'payout target fixed at ' + fNum(pct, 3) + '%', 'good');
                renderFactory();
                return;
            }

            if (act === 'factory-confirm') {
                const result = await post('/factory/confirm',
                    { prop_ticket: ticket, account_id: pairAcct });
                if (result) { toast('hedge released to the agent', 'good'); renderFactory(); }
                return;
            }
            /* **CLOSING A MIRROR FROM THE PAGE.** The control host holds no
               terminal, so this puts an instruction on the same bus the
               confirmation uses and the agent acts on its next poll. The toast
               says "asked", not "closed", because the state on this table is
               the only thing that can say the broker took it. */
            if (act === 'factory-close') {
                if (!await yes(`Close the hedge on prop ticket ${ticket}?

`
                    + `This asks the hedge agent to close its leg at market now. `
                    + `It does NOT touch the prop trade — the prop side is `
                    + `read-only. To close that one, close it on the MASTER and `
                    + `the copier closes the prop copy with it.`)) return;
                const result = await post('/factory/hedge/close',
                    { prop_ticket: ticket, account_id: pairAcct });
                if (result) {
                    toast(`asked the agent to close hedge ${result.hedge_ticket}`, 'good');
                    renderFactory();
                }
            }
        });

        // ---- factory settings ----------------------------------------------
        /* Everything the factory can be calibrated with, in one place. The
           server APPENDS a version rather than updating in place, so the row you
           supersede stays as the record of what the fleet was actually running.

           Blank means "leave it alone", never "set it to zero" -- several of
           these have a meaningful zero. */
        /* The ticked values of a checklist, in the order they were drawn. */
        const ticked = (id) => Array.from(
            document.getElementById(id).querySelectorAll('input:checked'))
            .map(el => el.value);

        /* **CHECKBOXES BUILT FROM THE CALENDAR ITSELF.** The alternative is a
           text field somebody has to spell "USD + US Indices + XAUUSD + DXY"
           into exactly -- which is how the instrument filter went untouched
           long enough for an ECB speech to shut the window eight times a day.
           Counts are shown because "EUR, 272 events, 4 restricted" is what
           tells you whether ticking it would matter. */
        async function drawNewsChecklists(pol) {
            let opts = { impacts: [], instruments: [] };
            try { opts = await getJSON('/factory/news/options'); } catch (e) {}
            const chosen = (raw, fallback) => {
                try {
                    const v = JSON.parse(raw || 'null');
                    return Array.isArray(v) ? v : fallback;
                } catch (e) { return fallback; }
            };
            const impacts = chosen(pol.hedge_news_impacts, ['high']);
            const insts = chosen(pol.hedge_news_instruments, []);
            const box = (id, rows, on, pick) => {
                document.getElementById(id).innerHTML = rows.map(r => {
                    const v = pick(r);
                    return `<label class="check"><input type="checkbox"`
                        + ` value="${escapeHtml(v)}"`
                        + `${on.includes(v) ? ' checked' : ''}> `
                        + `${escapeHtml(v)} <span class="hint">${r.events} event(s)`
                        + `${r.restricted ? ', ' + r.restricted + ' restricted' : ''}`
                        + `</span></label>`;
                }).join('') || '<span class="hint">the calendar is empty</span>';
            };
            box('fp-newsimpacts', opts.impacts || [], impacts, r => r.impact);
            box('fp-newsinstruments', opts.instruments || [], insts,
                r => r.instrument);
        }

        document.getElementById('btn-factory-settings').addEventListener('click', async () => {
            const pol = (factoryCache && factoryCache.policy)
                        || (await getJSON('/factory/state')).policy;
            const set = (id, v) => { document.getElementById(id).value = v ?? ''; };
            set('fp-ratio', pol.hedge_ratio);
            set('fp-symbols', pol.symbol_map);
            set('fp-basis', pol.basis_alert_points);
            set('fp-ready', pol.basis_ready_points);
            set('fp-maxlineages', pol.max_lineages);
            set('fp-excursion', pol.reservation_excursion);
            set('fp-maxlots', pol.max_hedge_lots);
            set('fp-floattarget', pol.hedge_float_target);
            set('fp-deadmargin', pol.lineage_dead_margin_pct);
            set('fp-capmove', pol.hedge_capacity_excursion);
            set('fp-capshare', pol.hedge_capacity_equity_share);
            set('fp-deadman', pol.deadman_seconds);
            set('fp-alpha', pol.friction_alpha);
            // Routing and the float (v54, v55).
            const orders = (routeCard && routeCard.orders) || [
                { value: 'adaptive', label: 'adaptive: turns, closest when the float is tight' }];
            document.getElementById('fp-routing').innerHTML = orders.map(o =>
                `<option value="${o.value}">${escapeHtml(t(o.label))}</option>`).join('');
            document.getElementById('fp-routing').value = pol.routing || 'adaptive';
            document.getElementById('fp-routemode').value = pol.factory_route_mode || 'on';
            document.getElementById('fp-restrike').value =
                pol.restrike_mode === 'on' ? 'auto' : (pol.restrike_mode || 'auto');
            document.getElementById('fp-admit').value = pol.admit_next_trade ? '1' : '0';
            set('fp-tightat', pol.tight_at);
            set('fp-streak', pol.route_streak);
            set('fp-persymbol', pol.max_open_per_symbol);
            set('fp-floor', pol.float_floor);
            set('fp-gatecost', pol.gate_cost_pct);
            set('fp-gatelev', pol.gate_leverage);
            set('fp-planrr', pol.plan_default_rr);
            set('fp-stale', pol.gate_stale_seconds);
            set('fp-contracts', pol.symbol_contracts);
            set('fp-ttl', pol.mandate_ttl_seconds);
            set('fp-refresh', pol.mandate_refresh_seconds);
            document.getElementById('fp-execute').checked = !!pol.execute;
            document.getElementById('fp-confirm').checked = !!pol.require_confirm;
            document.getElementById('fp-costaware').checked = !!pol.cost_aware_sizing;
            document.getElementById('fp-basislambda').checked = !!pol.include_basis_in_lambda;
            document.getElementById('fp-brackets').checked = !!pol.mirror_brackets;
            document.getElementById('fp-closewith').checked =
                !!pol.hedge_closes_with_prop;
            document.getElementById('fp-bracketbuf').value =
                pol.mirror_bracket_buffer_pct ?? 0.01;
            document.getElementById('fp-bracketspreads').value =
                pol.mirror_bracket_spreads ?? 2;
            document.getElementById('fp-tokenlots').value =
                pol.token_trade_max_lots ?? 0.02;
            await drawNewsChecklists(pol);
            document.getElementById('fp-blowout').value = pol.on_basis_blowout || 'alert';
            document.getElementById('fp-capaction').value =
                pol.hedge_capacity_action || 'warn';
            document.getElementById('fp-version').textContent = 'current: v' + (pol.version ?? '-');
            document.getElementById('fp-note').value = '';
            openModal('dlg-factory-policy');
        });

        document.getElementById('form-factory-policy').addEventListener('submit', async (event) => {
            event.preventDefault();
            const body = {};
            // Blank = unchanged. Zero is a real setting for several of these, so
            // an empty box must not be read as one.
            [['fp-ratio', 'hedge_ratio'], ['fp-basis', 'basis_alert_points'],
             ['fp-ready', 'basis_ready_points'],
             ['fp-maxlineages', 'max_lineages'],
             ['fp-excursion', 'reservation_excursion'],
             ['fp-maxlots', 'max_hedge_lots'], ['fp-deadman', 'deadman_seconds'],
             ['fp-alpha', 'friction_alpha'], ['fp-ttl', 'mandate_ttl_seconds'],
             ['fp-refresh', 'mandate_refresh_seconds'],
             ['fp-capmove', 'hedge_capacity_excursion'],
             ['fp-floattarget', 'hedge_float_target'],
             ['fp-deadmargin', 'lineage_dead_margin_pct'],
             ['fp-capshare', 'hedge_capacity_equity_share'],
             ['fp-tightat', 'tight_at'], ['fp-streak', 'route_streak'],
             ['fp-persymbol', 'max_open_per_symbol'], ['fp-floor', 'float_floor'],
             ['fp-gatecost', 'gate_cost_pct'], ['fp-gatelev', 'gate_leverage'],
             ['fp-planrr', 'plan_default_rr'],
             ['fp-stale', 'gate_stale_seconds']].forEach(([id, key]) => {
                const v = document.getElementById(id).value;
                if (v !== '') body[key] = Number(v);
            });
            body.symbol_map = document.getElementById('fp-symbols').value.trim();
            body.routing = document.getElementById('fp-routing').value || 'adaptive';
            body.factory_route_mode = document.getElementById('fp-routemode').value;
            body.restrike_mode = document.getElementById('fp-restrike').value;
            body.admit_next_trade = document.getElementById('fp-admit').value === '1';
            body.symbol_contracts = document.getElementById('fp-contracts').value.trim();
            body.execute = document.getElementById('fp-execute').checked;
            body.require_confirm = document.getElementById('fp-confirm').checked;
            body.cost_aware_sizing = document.getElementById('fp-costaware').checked;
            body.include_basis_in_lambda = document.getElementById('fp-basislambda').checked;
            body.mirror_brackets = document.getElementById('fp-brackets').checked;
            body.hedge_closes_with_prop =
                document.getElementById('fp-closewith').checked;
            body.mirror_bracket_buffer_pct =
                Number(document.getElementById('fp-bracketbuf').value || 0);
            body.mirror_bracket_spreads =
                Number(document.getElementById('fp-bracketspreads').value || 0);
            body.token_trade_max_lots =
                Number(document.getElementById('fp-tokenlots').value || 0);
            body.hedge_news_impacts = JSON.stringify(ticked('fp-newsimpacts'));
            body.hedge_news_instruments =
                JSON.stringify(ticked('fp-newsinstruments'));
            body.on_basis_blowout = document.getElementById('fp-blowout').value;
            body.hedge_capacity_action =
                document.getElementById('fp-capaction').value;
            const note = document.getElementById('fp-note').value.trim();
            if (note) body.note = note;

            if (body.execute && !body.require_confirm
                && !await yes('EXECUTE on with NO confirmation.\n\nThe hedge agent will '
                            + 'place real orders without asking. Only do this once shadow '
                            + 'mode has shown you the real basis.')) return;

            const result = await post('/factory/policy', body);
            if (!result) return;                       // post() surfaced the refusal
            toast(`factory policy v${result.version} applied`, 'good');
            closeModal('dlg-factory-policy');
            renderFactory();
        });

        /* The detail is a record, and it was printed as one: a line of raw
           JSON cut off at 160 characters. The sentence in it is shown, and
           the figures are behind the (i). */
        const alertName = a => {
            const s = String(a.kind || '').replace(/_/g, ' ');
            return escapeHtml(s.charAt(0).toUpperCase() + s.slice(1));
        };
        function alertDetail(a) {
            try {
                const d = typeof a.detail === 'string' ? JSON.parse(a.detail) : a.detail;
                return d && typeof d === 'object' ? d : {};
            } catch (e) { return { note: a.detail }; }
        }
        const alertSay = a => {
            const d = alertDetail(a);
            return a.summary || d.why || d.reason || d.note || '';
        };
        function alertInfo(a) {
            const rows = Object.entries(alertDetail(a)).filter(([k, v]) =>
                v !== null && v !== '' && typeof v !== 'object'
                && !['why', 'reason', 'note'].includes(k));
            return info(rows.slice(0, 14).map(([k, v]) => [k.replace(/_/g, ' '),
                typeof v === 'number' ? fNum(v, Number.isInteger(v) ? 0 : 2) : v])
                .concat(alertSay(a) ? [alertSay(a)] : []));
        }

        async function renderSafety() {
            const [alerts, recon] = await Promise.all([
                getJSON('/alerts'), getJSON('/reconciliation?limit=15')]);

            const rows = alerts.alerts || alerts || [];
            // The factory's own conditions, on the factory's own tab. Rendered
            // from the same fetch rather than a second one: it is the same
            // table, asked for once.
            renderFactoryAlerts(rows);
            // A drift alert is the one kind here with an operator answer that is
            // not "go and look at the terminal". Once the trade record has been
            // emptied our expected balance is short by exactly the profit whose
            // rows went with it, and no later sync can close that -- so without
            // a way to say KNOWN it stands forever and teaches you to scroll
            // past the orphan alerts sitting next to it.
            document.getElementById('alerts-list').innerHTML = rows.length
                ? rows.map(a => `<div class="alert-row ${a.severity}">
                        <span class="alert-kind" title="${a.kind}">${alertName(a)}</span>
                        <span>account ${a.account_id ?? '—'}</span>
                        <span class="hint">since ${fmtWhen(a.raised_at) || a.raised_at}${a.seen_count > 1 ? ` ×${a.seen_count}` : ''}</span>
                        <span class="hint alert-say">${escapeHtml(alertSay(a))}</span>${alertInfo(a)}
                        ${a.kind === 'recon_drift' && a.account_id
                            ? `<button class="act" data-act="rebaseline" data-id="${a.account_id}"
                                       title="Accept this gap as known and measure drift from here. Does NOT move the profit target or the fail line">✔ known</button>`
                            : ''}
                        <button class="act" data-act="clear-alert"
                                data-key="${escapeHtml(a.dedupe_key || '')}"
                                title="Dismiss this one. If the condition is still true it raises again on the next check; one-shot alerts, like a signal that was not copied, describe a moment and will not come back">✕</button>
                    </div>`).join('')
                : '<p class="hint">No open alerts.</p>';

            /* Assigned on every render rather than bound once: `onclick`
               replaces, so this cannot stack up duplicate handlers the way
               addEventListener would. */
            const clearAll = document.getElementById('alerts-clear-all');
            clearAll.style.display = rows.length ? '' : 'none';
            clearAll.onclick = async () => {
                const worst = rows.filter(a => a.severity === 'critical').length;
                if (!await yes('Dismiss all ' + rows.length + ' open alert(s)'
                    + (worst ? ', ' + worst + ' of them CRITICAL' : '') + '?\n\n'
                    + 'This clears the list, not the problems. Any condition that '
                    + 'is still true raises itself again on its next check — '
                    + 'usually within seconds. One-shot alerts (a signal that was '
                    + 'not copied, a trade that was sized down) describe a moment '
                    + 'and will not come back.')) return;
                const result = await post('/control/alerts/clear-all', {});
                if (!result) return;
                toast(result.cleared + ' alert(s) dismissed', 'good');
                renderSafety();
            };

            document.getElementById('alerts-list').onclick = async (event) => {
                const dismiss = event.target.closest('button[data-act="clear-alert"]');
                if (dismiss) {
                    const result = await post('/control/alerts/clear',
                                              { dedupe_key: dismiss.dataset.key });
                    if (!result) return;
                    toast('dismissed ' + result.kind, 'good');
                    renderSafety();
                    return;
                }
                const button = event.target.closest('button[data-act="rebaseline"]');
                if (!button) return;
                const id = button.dataset.id;
                if (!await yes(`Accept the current gap on account ${id} as known?\n\n`
                    + 'Use this when the record was emptied — a reset, or an import '
                    + 'that only went back so far — and our number is short by trades '
                    + 'that really happened. Drift is then measured from here, so the '
                    + 'NEXT divergence is visible instead of being buried under this one.'
                    + '\n\nThe profit target and the fail line are NOT affected.')) return;
                const result = await post(`/control/accounts/${id}/rebaseline`, {});
                if (result) toast(`account ${id}: accepted ${signed(result.accepted)} — `
                                  + 'drift is now measured from here', 'good');
            };

            const list = recon.reconciliation || recon || [];
            document.getElementById('recon-tbody').innerHTML = list.map(r => `<tr>
                <td>${r.account_id}</td><td>${when(r.at_ts)}</td>
                <td class="num">${money(r.our_balance, 2)}</td>
                <td class="num">${money(r.broker_balance, 2)}</td>
                <td class="num">${signed(r.balance_delta)}</td>
                <td class="num">${r.broker_open_count}</td>
                <td class="num">${r.orphan_count}</td>
                <td>${r.verdict}</td></tr>`).join('');
        }

        /* ---- the news guard ------------------------------------------------
           NO BACKTICKS IN THE COMMENTS BELOW. Several of these sit inside
           template literals, where a backtick ends the string and empties the
           whole page -- the defect `checks/controlcheck.py` runs node --check
           for, twice now. Identifiers are quoted with plain quotes in here. */

        // A countdown a person reads at a glance, which "4271 seconds" is not.
        function newsCountdown(seconds) {
            const s = Math.max(0, Math.round(seconds));
            if (s >= 86400) return `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h`;
            if (s >= 3600) return `${Math.floor(s / 3600)}h ${String(Math.floor(s % 3600 / 60)).padStart(2, '0')}m`;
            return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
        }

        // Local AND UTC, always both. The record is UTC and the operator is not,
        // and an unlabelled hour is a bug waiting for a boundary -- which is the
        // lesson 'firm.daily_reset_hour_utc' already taught this repo once.
        function newsWhen(utc) {
            return `${fmtMinute(utc) || '—'} <span class="hint">${DISPLAY_TZ_LABEL}`
                 + ` · ${String(utc).slice(11, 16)}Z</span>`;
        }

        // WHOSE FLEET THIS IS.
        //
        // **IT WAS ON `/admin/status` AND THE PAGE NEVER ASKS FOR THAT**, so
        // the one surface an operator actually looks at could not say which
        // fleet it was showing. It rides `/dashboard/data` now -- not because
        // it changes (it is set once with `fleetctl operator --id`) but because
        // that is the payload the page already has, and a second endpoint for
        // one constant string is a second request and a second failure mode.
        //
        // **THE TAB TITLE IS THE HALF THAT MATTERS.** The confusion this
        // exists to prevent is two tabs open on two fleets, and a tab is
        // chosen by its title -- the chip is invisible until you have already
        // picked the wrong one. `BASE_TITLE` is captured at load because
        // nothing else writes `document.title`, and the guard stops the
        // two-second poll reassigning an identical string forever.
        const BASE_TITLE = document.title;

        function renderOperator(who) {
            const chip = document.getElementById('operator-chip');
            const name = (who || '').trim();
            if (!name) {
                // Unset is the normal single-fleet state, not an error, so it
                // says nothing at all. A chip reading "unknown" on every page
                // would be worse than no chip.
                chip.style.display = 'none';
                if (document.title !== BASE_TITLE) document.title = BASE_TITLE;
                return;
            }
            chip.style.display = '';
            chip.textContent = name;
            const whoRow = document.getElementById('pm-who');
            if (whoRow) whoRow.textContent = name;
            const wanted = `[${name}] ${BASE_TITLE}`;
            if (document.title !== wanted) document.title = wanted;
        }

        // The header badge. Drawn only when something is happening: a permanent
        // "all fine" is the fastest way to teach someone to stop reading a
        // status line.
        function renderNewsBadge(state) {
            const badge = document.getElementById('news-badge');
            if (!state || !state.enabled || state.phase === 'clear' || state.phase === 'off') {
                badge.style.display = 'none';
                return;
            }
            const window_ = state.window || {};
            const title = (window_.events || []).map(e => e.title).join(', ') || 'news';
            badge.className = 'news-badge' + (state.phase === 'blackout' ? ' blackout' : '');
            badge.style.display = '';
            badge.textContent = state.phase === 'blackout'
                ? `⛔ NEWS BLACKOUT · ${newsCountdown(window_.seconds_left || 0)} left`
                : `⏸ NEWS · routing stopped`;
            badge.title = title + ' — click the News tab';
        }

        function renderNewsStrip(state) {
            const strip = document.getElementById('news-strip');
            const phaseEl = document.getElementById('news-phase');
            const detail = document.getElementById('news-detail');
            const phase = state.enabled ? state.phase : 'off';
            strip.className = 'news-strip ' + phase;

            if (!state.enabled) {
                phaseEl.textContent = 'GUARD OFF';
                detail.innerHTML = 'Nothing below stops a trade. The calendar is still '
                    + 'pulled and still shown, so you can watch it call the next release '
                    + 'correctly before you let it close anything.';
                return;
            }
            const window_ = state.window;
            if (!window_) {
                phaseEl.textContent = 'CLEAR';
                detail.innerHTML = 'No restricted release is near. Routing is normal.';
                return;
            }
            const titles = (window_.events || []).map(e => e.title).join(' · ');
            phaseEl.textContent = phase === 'blackout' ? 'BLACKOUT' : 'BLOCKING';
            detail.innerHTML =
                `<div><strong>${titles}</strong></div>`
                + `<div>${newsWhen(window_.from)} &rarr; ${newsWhen(window_.to)} `
                + `— <b>${newsCountdown(window_.seconds_left)}</b> left</div>`
                + `<div class="why">${phase === 'blackout'
                    ? 'No new signal is routed, and anything already open has been taken back.'
                    : 'No new signal is routed. Open positions come out at '
                      + (fmtMinute(window_.flatten_at) || '—') + '.'}</div>`;
        }

        function renderNewsNext(state) {
            const box = document.getElementById('news-next');
            const next = state.next;
            if (!next) {
                box.innerHTML = '<p class="hint">Nothing on the calendar. Press ↻ — '
                    + 'and if that keeps failing, the box cannot reach the feed.</p>';
                return;
            }
            const armed = state.enabled ? '' :
                '<div class="hint" style="margin-top:.75rem">The guard is off, so none of '
                + 'these three deadlines will be acted on. They are what it WOULD do.</div>';
            box.innerHTML =
                `<div class="news-next-title">${next.title}</div>`
                + `<div class="hint">${next.instrument} · `
                + `<span class="impact-${next.impact}">${next.impact}</span>`
                + `${next.restriction ? ' · restricted' : ''}</div>`
                + `<div class="news-when" style="margin-top:.75rem">`
                + `${newsCountdown(next.in_seconds)}</div>`
                + `<div class="hint">${newsWhen(next.at_utc)}</div>`
                + `<div class="news-times">`
                + `<b>${fmtMinute(next.block_at) || '—'}</b><span>routing stops</span>`
                + `<b>${fmtMinute(next.flatten_at) || '—'}</b><span>open positions come out</span>`
                + `<b>${fmtMinute(next.clear_at) || '—'}</b><span>back to normal</span>`
                + `</div>${armed}`;
        }

        function renderNewsSettings(state) {
            const s = state.settings || {};
            const box = document.getElementById('news-settings');
            const stale = state.stale
                ? `<div class="danger-box" style="grid-column:1 / -1">The calendar was last
                     refreshed ${fmtMinute(state.last_refresh) || 'never'}. An event added or
                     moved since then is not known here — stored events do not go bad, so this
                     is a warning and not a stop.</div>`
                : '';
            // EVERY FIELD SAYS WHAT IT DOES. These six settings decide when five
            // real evaluations stop trading and when their open positions get
            // closed at market, and a number with only a unit beside it is a
            // number nobody can set with any confidence.
            //
            // The page's own form styling, not a private grid: the first cut
            // rolled its own two-column layout and got raw browser inputs --
            // white boxes on a dark page -- because every input rule in this
            // file is scoped to '.form-grid'.
            const lead = s.news_block_lead_minutes, flat = s.news_flatten_lead_minutes;
            box.innerHTML = `
                <div class="form-grid grouped">
                    <div class="form-section">The switch</div>
                    <div class="check-block">
                        <label class="check"><input type="checkbox" id="news-on"
                            ${s.news_guard_enabled ? 'checked' : ''}>
                            <strong>Stop routing around a release</strong></label>
                        <span class="hint">Off: the calendar is still pulled and still
                            shown, and the three times below are still worked out — but
                            nothing acts on them. Watch it call one release correctly
                            before you turn this on.</span>
                    </div>

                    <div class="form-section">Around a release</div>
                    <label>Stop routing
                        <input type="number" id="news-lead" min="0" max="240"
                               value="${lead}">
                        <span class="hint"><b>minutes before</b> — from here no new
                            signal reaches any terminal. One the master places inside
                            the window is recorded against every account as
                            “news blackout” and copied by nobody.</span></label>
                    <label>Be flat
                        <input type="number" id="news-flatlead" min="0" max="240"
                               value="${flat}">
                        <span class="hint"><b>minutes before</b> — anything already
                            open is taken off the terminals here and closed at market.
                            Keep it under “stop routing”${lead <= flat ? '' : ' (it is)'},
                            or a trade opened seconds before the boundary is shut
                            seconds later for nothing.${lead < flat
                                ? ' <b>It is currently the wider of the two, so the'
                                  + ' window opens at ' + flat + ' minutes to cover it.</b>'
                                : ''}</span></label>
                    <label>Resume
                        <input type="number" id="news-tail" min="0" max="240"
                               value="${s.news_block_tail_minutes}">
                        <span class="hint"><b>minutes after</b> — routing returns.
                            A position closed for news is <b>not</b> re-opened: the
                            master's next signal is how the fleet comes back, so it
                            never buys in at a post-news price on a pre-news
                            stop.</span></label>
                    <div class="check-block">
                        <label class="check"><input type="checkbox" id="news-flat"
                            ${s.news_flatten_enabled ? 'checked' : ''}>
                            Close open positions first</label>
                        <span class="hint">Off: new entries are blocked but anything
                            already open runs straight through the release. That is the
                            half the firms actually check, so leaving this on is what
                            keeps their rule.</span>
                    </div>

                    <div class="form-section">Which events</div>
                    <div class="check-block">
                        <label class="check"><input type="checkbox" id="news-restricted"
                            ${s.news_restricted_only ? 'checked' : ''}>
                            Only ones the firm flags restricted</label>
                        <span class="hint">The feed flags them by <b>time</b>, not
                            importance — a small event sharing a minute with payrolls is
                            flagged too, which is what you want. Off means every event on
                            the calendar, about 600 a month, and the fleet would barely
                            trade.</span>
                    </div>
                    <label class="wide">Instruments
                        <input type="text" id="news-instruments"
                               value="${(s.instruments || []).join(' ; ')}"
                               placeholder="blank = every instrument on the feed">
                        <span class="hint">Only events carrying one of these tags stop
                            the fleet. Separate with “ ; ”. The one that matters for
                            gold is <b>USD + US Indices + XAUUSD + DXY</b> — payrolls,
                            CPI, the FOMC statement and the minutes, about ten events
                            in eight weeks. Blank guards every instrument.</span></label>

                    <div class="form-section">...and a second rule, added to it</div>
                    <label class="wide">Impact
                        <div class="pick-grid">
                        ${["high","medium","low"].map(k => `
                          <label class="check"><input type="checkbox"
                            class="news-impact" value="${k}"
                            ${(s.impacts||[]).includes(k) ? 'checked' : ''}>
                            <span>${t(k)}</span></label>`).join("")}
                        </div>
                        <span class="hint">The flag above is <b>FTMO's</b>.
                            FundedNext restricts <b>high impact USD, AUD and
                            CAD</b> for gold whether or not FTMO flagged that
                            minute. Ticking here blacks those out <i>as
                            well</i> — it only ever adds, never removes one the
                            firm already flagged. Nothing ticked = off, which
                            is how every fleet runs today.</span></label>
                    <label class="wide">...on these currencies
                        <div class="pick-grid">
                        ${(state.options && state.options.currencies || []).map(c => `
                          <label class="check"><input type="checkbox"
                            class="news-ccy" value="${escapeHtml(c.currency)}"
                            ${(s.impact_currencies||[]).includes(c.currency.toLowerCase())
                               ? 'checked' : ''}>
                            <span>${escapeHtml(c.currency)}<em>${c.high} high</em></span>
                          </label>`).join("")
                          || '<span class="hint">No calendar yet — refresh it first.</span>'}
                        </div>
                        <span class="hint">The count is how many <b>high impact</b>
                            events that currency has on the feed right now, so you
                            can see whether ticking it would stop anything. None
                            ticked = every currency.</span></label>

                    ${stale}
                </div>`;
        }

        /* The card's read-only line. The settings live behind the ⚙ now, so the
           tab has to say what they are without being asked -- a guard whose terms
           you can only see by opening a dialog is a guard you stop trusting. */
        function renderNewsSummary(state) {
            const s = state.settings || {};
            const box = document.getElementById('news-summary');
            const on = state.enabled;
            box.innerHTML = `
                <div class="news-summary">
                    <div class="news-summary-head">
                        <span class="state ${on ? 'pass' : 'idle'}">${on ? '✔ ON' : '⏸ OFF'}</span>
                        <span class="hint">${on
                            ? 'the fleet stops trading around a restricted release'
                            : 'the calendar is watched; nothing acts on it'}</span>
                    </div>
                    <div class="news-summary-body">
                        <span><b>${s.news_block_lead_minutes ?? "—"}m</b> before → routing stops</span>
                        <span><b>${s.news_flatten_lead_minutes ?? "—"}m</b> before → ${
                            s.news_flatten_enabled ? 'open positions closed'
                                                   : '<i>not closing anything</i>'}</span>
                        <span><b>${s.news_block_tail_minutes ?? "—"}m</b> after → back to normal</span>
                        <span>${s.news_restricted_only ? 'restricted events' : 'every event'} on
                            <b>${(s.instruments || []).join(', ') || 'every instrument'}</b></span>
                        ${(s.impacts || []).length ? `<span>+ <b>${
                            s.impacts.join('/')}</b> impact on <b>${
                            (s.impact_currencies || []).length
                              ? s.impact_currencies.join(', ').toUpperCase()
                              : 'every currency'}</b></span>` : ''}
                    </div>
                </div>`;
        }

        async function saveNewsSettings(event) {
            if (event) event.preventDefault();
            const text = document.getElementById('news-instruments').value.trim();
            const settings = {
                news_guard_enabled: document.getElementById('news-on').checked ? 1 : 0,
                news_flatten_enabled: document.getElementById('news-flat').checked ? 1 : 0,
                news_restricted_only: document.getElementById('news-restricted').checked ? 1 : 0,
                news_block_lead_minutes: Number(document.getElementById('news-lead').value),
                news_block_tail_minutes: Number(document.getElementById('news-tail').value),
                news_flatten_lead_minutes: Number(document.getElementById('news-flatlead').value),
                news_instruments: text ? text.split(';').map(s => s.trim()).filter(Boolean) : [],
                news_impacts: [...document.querySelectorAll('.news-impact:checked')]
                                .map(e => e.value),
                news_impact_currencies:
                    [...document.querySelectorAll('.news-ccy:checked')].map(e => e.value),
            };
            const result = await post('/control/policy', { settings });
            if (result) {
                closeModal('dlg-news');
                toast(settings.news_guard_enabled
                    ? 'news guard on — policy ' + result.policy_id
                    : 'news guard OFF — nothing stops a trade around a release', 'good');
                renderNews();
            }
        }
        document.getElementById('form-news').addEventListener('submit', saveNewsSettings);
        document.getElementById('btn-news-settings').onclick = () => {
            // Rendered on OPEN, from the state the card is already showing, and
            // never again while it is up -- the four-second poll must not rewrite
            // a form somebody is halfway through typing into.
            renderNewsSettings(newsState);
            openModal('dlg-news');
        };

        /* WHICH SLICE OF THE CALENDAR THE TABLE SHOWS. Plain flags rather than
           stored settings: this is a way of LOOKING, not a decision about what
           the fleet does, and the poller re-renders every four seconds.

           It was one boolean -- restricted, or all 600 events. That is the
           wrong shape now there is a second rule: "show me restricted AND high
           impact this week" is the actual question, and neither end of a
           toggle answers it. `newsFilter` holds the set that is on; empty
           means everything. */
        let newsFilter = new Set(["restricted"]);
        const NEWS_SLICES = [
            {k:"restricted", label:"restricted"},
            {k:"high",       label:"high"},
            {k:"medium",     label:"medium"},
            {k:"low",        label:"low"},
        ];
        function newsRowMatches(e) {
            if (!newsFilter.size) return true;
            if (e.source === 'manual') return true;        // always the operator's
            const imp = String(e.impact || '').toLowerCase();
            for (const k of newsFilter) {
                if (k === 'restricted' && (e.restriction || e.blacks_out)) return true;
                if (k === imp) return true;
            }
            return false;
        }
        function renderNewsFilter() {
            const box = document.getElementById('news-filter');
            if (!box) return;
            box.innerHTML = NEWS_SLICES.map(s =>
                `<button type="button" class="chip${newsFilter.has(s.k) ? ' on' : ''}"
                         data-slice="${s.k}">${t(s.label)}</button>`).join('')
                + `<button type="button" class="chip${newsFilter.size ? '' : ' on'}"
                           data-slice="__all">${t('everything')}</button>`;
            box.querySelectorAll('.chip').forEach(b => b.onclick = () => {
                const k = b.dataset.slice;
                if (k === '__all') newsFilter.clear();
                else if (newsFilter.has(k)) newsFilter.delete(k);
                else newsFilter.add(k);
                renderNews();
            });
        }

        // The last state the tab drew. The settings dialog renders from THIS
        // rather than fetching its own, so the form can never disagree with the
        // summary line the ⚙ sits beside.
        let newsState = { settings: {}, enabled: false };

        async function renderNews() {
            let view;
            try {
                view = await getJSON('/control/news');
            } catch (error) {
                document.getElementById('news-phase').textContent = 'NO POLICY';
                document.getElementById('news-detail').textContent =
                    'Import a fleet policy first — the guard reads its settings from it.';
                return;
            }
            const state = view.state || {};
            newsState = state;
            renderNewsStrip(state);
            renderNewsNext(state);
            renderNewsBadge(state);
            // NOT the settings form. It lives in a dialog now, and redrawing the
            // inside of an open one throws away whatever was half-typed.
            if (!isOpen('dlg-news')) renderNewsSummary(state);

            // RESTRICTED ONLY, BY DEFAULT. The feed carries about 600 events a
            // month and all but a handful are noise here -- a table you scroll
            // past is a table you stop reading, and this one has to be readable
            // on the day it matters. The rest are still stored and one press
            // away: "the calendar showed nothing and the market moved" is a
            // question you can only answer by looking at what was filtered out.
            const all = view.events || [];
            const rows = all.filter(newsRowMatches);
            renderNewsFilter();
            const picked = [...newsFilter];
            document.getElementById('news-scope').textContent = picked.length
                ? `${rows.length} ${picked.join(' + ')} of ${all.length} on the feed`
                : `all ${all.length} events on the feed`;

            document.getElementById('news-tbody').innerHTML = rows.length ? rows.map(e => {
                const mark = e.blacks_out ? '⛔' : (e.ignored ? '🔕' : '');
                const cls = e.ignored ? 'news-row muted' : (e.blacks_out ? 'news-row hot' : 'news-row');
                // An all-day event is on the calendar and never blacks out, so
                // say which it is rather than leaving an unexplained blank cell.
                const kind = e.event_type === 'all-day' ? ' <span class="hint">all-day</span>' : '';
                const button = e.source === 'manual'
                    ? `<button class="act" data-news-clear="${e.news_id}"
                         title="Lift this manual blackout">✕</button>`
                    : `<button class="act" data-news-ignore="${e.news_id}"
                         data-ignored="${e.ignored ? 1 : 0}"
                         title="${e.ignored ? 'Put this event back in force'
                                            : 'Mute this event — it will not stop the fleet'}"
                         >${e.ignored ? '🔔' : '🔕'}</button>`;
                return `<tr class="${cls}">
                    <td>${mark} ${newsWhen(e.at_utc)}</td>
                    <td class="impact-${e.impact}">${e.impact}</td>
                    <td>${e.instrument}</td>
                    <td>${e.title}${kind}</td>
                    <td class="num">${e.forecast || '—'}</td>
                    <td class="num">${e.actual || '—'}</td>
                    <td>${button}</td></tr>`;
            }).join('') : `<tr><td colspan="7" class="unset">${all.length
                ? 'no restricted events in the next fortnight — press “show everything” '
                  + 'to see the ' + all.length + ' the filter is holding back'
                : 'nothing on the calendar — press ↻'}</td></tr>`;

            const withdrawn = view.recent || [];
            document.getElementById('news-withdrawn-tbody').innerHTML = withdrawn.length
                ? withdrawn.map(w => `<tr>
                    <td>${fmtWhen(w.withdrawn_at) || '—'}</td>
                    <td>${w.label || w.account_id}</td>
                    <td>${w.node_id || '—'}</td>
                    <td class="num">${w.master_ticket}</td>
                    <td>${w.symbol || '—'}</td></tr>`).join('')
                : '<tr><td colspan="5" class="unset">nothing has been taken back</td></tr>';
        }

        // Delegated from the SUB-PANEL the news tables live in now. It was
        // `#panel-news`, which stopped existing when the tab merged into
        // Guardrails -- and a null here throws during the page's own eval,
        // taking every renderer below it with it.
        document.getElementById('gsub-news').addEventListener('click', async (event) => {
            const button = event.target.closest('button');
            if (!button) return;
            if (button.dataset.newsIgnore) {
                const id = button.dataset.newsIgnore;
                const ignored = button.dataset.ignored !== '1';
                let note = null;
                if (ignored) {
                    note = await askOne(
                        'Mute this event — it will stop blacking the fleet out.\n\n'
                        + 'Your flag, and a calendar refresh never overwrites it.\n'
                        + 'Why? It goes in the audit log.', 'not relevant to what we trade');
                    if (note === null) return;
                }
                const result = await post(`/control/news/${id}/ignore`, { ignored, note });
                if (result) {
                    toast(result.ignored ? `muted: ${result.title}`
                                         : `back in force: ${result.title}`, 'good');
                    renderNews();
                }
            } else if (button.dataset.newsClear) {
                const id = button.dataset.newsClear;
                if (!await yes('Lift this manual blackout?')) return;
                const result = await post(`/control/news/blackout/${id}/clear`, {});
                if (result) { toast('blackout lifted', 'good'); renderNews(); }
            }
        });

        document.getElementById('btn-news-refresh').onclick = async () => {
            const result = await post('/control/news/refresh', {});
            if (result) {
                toast(`calendar refreshed — ${result.added} new, ${result.updated} updated`,
                      'good');
                renderNews();
            }
        };

        document.getElementById('btn-news-blackout').onclick = async () => {
            const nowText = fmtMinute(new Date()) || '';
            const got = await ask('Manual blackout', [
                { name: 'start', label: 'Start', type: 'datetime-local',
                  required: true, value: nowText.replace(' ', 'T'),
                  hint: 'in the desk’s own time, like every time on this page' },
                { name: 'end', label: 'End', type: 'datetime-local',
                  required: true },
                { name: 'note', label: 'What is it?', value: 'manual blackout',
                  hint: 'the name it carries on the calendar' },
            ], 'Record it');
            if (!got) return;
            const start = got.start, end = got.end;
            // TYPED LOCAL, STORED UTC. It asked for UTC before, on a page where
            // every time printed is local -- so the window you could see on the
            // calendar was not the window you could type.
            const fromUtc = localToUtc(start), toUtc = localToUtc(end);
            if (!fromUtc || !toUtc) {
                toast('could not read that as YYYY-MM-DD HH:MM', 'bad');
                return;
            }
            const note = got.note || 'manual blackout';
            const result = await post('/control/news/blackout',
                                      { from: fromUtc, to: toUtc, note });
            if (result) { toast('blackout recorded', 'good'); renderNews(); }
        };

        // ---- money --------------------------------------------------------
        async function renderMoney() {
            const [book, payouts, ledger] = await Promise.all([
                getJSON('/control/bankroll'), getJSON('/control/payouts'),
                getJSON('/control/cash')]);

            // AVAILABLE leads and is sized to lead: it is the only figure here
            // that changes a decision, and the decision is whether to buy another
            // evaluation. NET sits beside it because the two are constantly
            // confused, and showing them apart is cheaper than explaining it.
            const short = (v) => money(v, 0);
            const roi = book.roi_pct === null || book.roi_pct === undefined
                ? '<span class="unset">—</span>' : book.roi_pct.toFixed(1) + '%';
            const tone = (v) => v > 0 ? 'up' : (v < 0 ? 'down' : '');
            document.getElementById('bankroll-head').innerHTML = `
                <div class="money-card lead ${book.available < 0 ? 'down' : ''}">
                    <div class="money-label">Available</div>
                    <div class="money-value">${money(book.available, 2)}</div>
                    <div class="money-note">what is left to spend — capital in,
                        less what you took back, plus what came home</div>
                </div>
                <div class="money-card ${tone(book.net)}">
                    <div class="money-label">Net result</div>
                    <div class="money-value">${money(book.net, 2)}</div>
                    <div class="money-note">payouts received less fees paid.
                        This is the strategy; the figure beside it is your wallet</div>
                </div>
                <div class="money-card">
                    <div class="money-label">ROI</div>
                    <div class="money-value">${roi}</div>
                    <div class="money-note">the net, over ${short(book.fees_paid)}
                        of fees — ${book.fee_count} evaluation${book.fee_count === 1 ? '' : 's'}</div>
                </div>`;

            // The four components of the number above, in the order they happen
            // to the money: it arrives, it buys evaluations, some comes back,
            // some leaves for good.
            const leg = (label, value, note, cls) => `
                <div class="flow-leg ${cls || ''}">
                    <div class="flow-value">${money(value, 2)}</div>
                    <div class="flow-label">${label}</div>
                    <div class="flow-note">${note}</div>
                </div>`;
            document.getElementById('bankroll-flow').innerHTML =
                leg('Capital in', book.deposited, 'money you funded this with', 'in')
                + leg('Fees paid', -book.fees_paid, 'evaluations bought', 'out')
                + leg('Received', book.received, 'payouts and refunds that landed', 'in')
                + leg('Taken back', -book.withdrawn, 'capital withdrawn to yourself', 'out')
                + (book.adjustments
                    ? leg('Adjustments', book.adjustments, 'corrections', '') : '');

            const rows = payouts.payouts || [];
            document.getElementById('payout-empty').style.display = rows.length ? 'none' : 'block';
            document.getElementById('payout-tbody').innerHTML = rows.map(p => `<tr>
                <td>${p.payout_id}</td><td>${p.label || p.account_id}</td>
                <td class="num">${money(p.requested_amount, 2)}</td>
                <td class="num">${p.received_amount === null ? '<span class="unset">—</span>'
                                                             : money(p.received_amount, 2)}</td>
                <td><span class="pill ${p.status}">${p.status}</span></td>
                <td class="row-actions">${p.status === 'requested'
                    ? `<button class="act" data-pay="${p.payout_id}"
                               title="The money arrived — book it into the bankroll">💰</button>
                       <button class="act warn" data-deny="${p.payout_id}"
                               title="The firm refused it">✕</button>` : ''}</td>
                </tr>`).join('');

            const flows = ledger.flows || [];
            document.getElementById('ledger-empty').style.display = flows.length ? 'none' : 'block';
            document.getElementById('ledger-tbody').innerHTML = flows.map(f => `<tr>
                <td class="hint">${fmtMinute(f.at_ts) || '—'}</td>
                <td><span class="pill kind-${f.kind}">${CASH_LABEL[f.kind] || f.kind}</span></td>
                <td>${f.account_id
                        ? `${f.account_label || ''} <span class="hint">#${f.account_id}</span>`
                        : (f.hedge_account_id
                            ? `${f.hedge_label || 'hedge float'}`
                              + ` <span class="hint">· its own book is on`
                              + ` the Hedge tab</span>`
                            : '<span class="unset">—</span>')}</td>
                <td class="num ${f.amount < 0 ? 'bad' : 'good'}">${money(f.amount, 2)}</td>
                <td class="num">${money(f.running, 2)}</td>
                <td class="hint">${f.reference || f.note || ''}</td>
                </tr>`).join('');
        }

        // The ledger's own vocabulary, in words rather than column names. The
        // kind is also the CSS class, so a new kind shows up unstyled and
        // unlabelled rather than invisible.
        const CASH_LABEL = {
            deposit: 'money in', withdrawal: 'money out', eval_fee: 'evaluation fee',
            fee_refund: 'fee refunded', payout: 'payout', chargeback: 'chargeback',
            adjustment: 'adjustment',
            /* THESE TWO WERE DRAWN AS COLUMN NAMES, and the account column
               was a dash -- so a transfer to the hedge float read as a
               movement with no counterparty. On 4 Nov a funding and two
               pulls of 571.14 within three minutes looked like a
               double-booking; they were the float being topped up and then
               walked back to its 3,000 house level, which the row could not
               say because it never named the float at all. */
            hedge_funding: 'into the float', hedge_withdrawal: 'out of the float',
        };

        document.getElementById('payout-tbody').addEventListener('click', async (event) => {
            const button = event.target.closest('button');
            if (!button) return;
            if (button.dataset.pay) {
                const id = button.dataset.pay;
                // THREE PROMPTS FOR ONE ARRIVAL, two of them money. The
                // last could be cancelled after the first two were answered,
                // and `Number('')` is 0 rather than null -- so a blank fee
                // booked a zero where "not stated" was meant.
                const got = await ask('💰 Payout received', [
                    { name: 'amount', label: 'Amount that actually arrived',
                      type: 'number',
                      hint: 'blank books the full request' },
                    { name: 'fee', label: 'Firm or wire fee, if any',
                      type: 'number', hint: 'blank means none was charged' },
                    { name: 'reference', label: 'Reference',
                      hint: 'the wire id, so the bank statement and this agree' },
                ], 'Book it');
                if (!got) return;
                const reference = got.reference || null;
                const result = await post(`/control/payouts/${id}/receive`, {
                    amount: got.amount, fee: got.fee, reference });
                if (result) { toast(`payout ${id} ${result.status} — it is in the bankroll now`, 'good'); renderMoney(); }
            } else if (button.dataset.deny) {
                const id = button.dataset.deny;
                const reason = await askOne('Why was it refused?', 'denied');
                if (!reason) return;
                const result = await post(`/control/payouts/${id}/deny`, { reason });
                if (result) { toast(`payout ${id} denied`, 'good'); renderMoney(); }
            }
        });

        document.getElementById('btn-request-payout').onclick = async () => {
            await renderFleet();
            openModal('dlg-payout');
        };

        document.getElementById('form-payout').addEventListener('submit', async (event) => {
            event.preventDefault();
            const form = new FormData(event.target);
            const result = await post('/control/payouts', {
                account_id: Number(form.get('account_id')),
                amount: Number(form.get('amount')),
                note: form.get('note') || null });
            if (result) {
                toast(`payout ${result.payout_id} requested — not in the bankroll until it arrives`, 'good');
                event.target.reset(); closeModal('dlg-payout'); renderMoney();
            }
        });

        // ---- cash in and out ----------------------------------------------
        // What the sign line says. Kept next to the amount because the system
        // enforces the sign and the field does not: type 2000 for a withdrawal
        // and -2000 is what gets booked, which is right and worth saying.
        const CASH_SIGN = {
            deposit: 'adds to your available budget',
            withdrawal: 'comes out of your available budget',
            eval_fee: 'comes out of your budget, and is the ROI denominator',
            fee_refund: 'goes back into your budget, and does not count as profit',
            payout: 'goes into your budget as strategy profit',
            chargeback: 'comes out of your budget — money taken back off you',
            adjustment: 'either direction — type a minus sign for a reduction',
        };

        function cashSign() {
            const kind = document.getElementById('cash-kind').value;
            document.getElementById('cash-sign').textContent = CASH_SIGN[kind] || '';
        }
        document.getElementById('cash-kind').addEventListener('change', cashSign);

        document.getElementById('btn-add-cash').onclick = async () => {
            await renderFleet();
            cashSign();
            openModal('dlg-cash');
        };

        document.getElementById('form-cash').addEventListener('submit', async (event) => {
            event.preventDefault();
            const form = new FormData(event.target);
            const result = await post('/control/cash', {
                kind: form.get('kind'), amount: Number(form.get('amount')),
                account_id: form.get('account_id') ? Number(form.get('account_id')) : null,
                reference: form.get('reference') || null,
                note: form.get('note') || null });
            if (result) {
                toast(`${CASH_LABEL[result.kind] || result.kind} `
                      + `${money(result.amount, 2)} recorded`, 'good');
                event.target.reset(); closeModal('dlg-cash'); renderMoney();
            }
        });

        // ---- the version-driven loop ---------------------------------------
        // ==================== THE CHANNEL ====================
        //
        // The Telegram feed's own page. Three things it must answer without
        // anyone opening a terminal: is the transport configured, what are the
        // terms, and what has actually gone out.

        let chanState = null;

        // It used to slice the stored string, which is naive UTC -- exactly
        // the "three more call sites grew that did neither" the TIME section
        // above warns about, and this was one of them.
        function chanWhen(stamp) {
            if (!stamp) return '—';
            return fmtWhen(stamp) || String(stamp).slice(0, 19).replace('T', ' ');
        }

        function renderChanStrip(view) {
            const strip = document.getElementById('chan-strip');
            const health = view.health || {};
            const transport = view.transport || {};
            let phase = 'RUNNING', tone = 'clear', detail;
            if (!transport.configured) {
                phase = 'NOT CONFIGURED';
                tone = 'off';
                detail = 'No bot token or chat id on this box. Messages are '
                       + 'still written to the outbox and marked dropped, so you '
                       + 'can read what would have gone out before turning it on. '
                       + 'Set TRADESYNC_TELEGRAM_BOT_TOKEN and TRADESYNC_TELEGRAM_CHAT_ID in '
                       + 'tradesync.env.';
            } else if (health.failed) {
                phase = 'DEGRADED';
                tone = 'blackout';
                detail = health.failed + ' message(s) gave up. The fleet is '
                       + 'unaffected — it keeps trading and the announcements '
                       + 'stop, which is the failure worth naming.';
            } else if (health.queued) {
                phase = 'SENDING';
                tone = 'blocking';
                detail = health.queued + ' message(s) in the queue.';
            } else {
                detail = 'Everything written has been delivered.';
            }
            strip.className = 'news-strip ' + tone;
            document.getElementById('chan-phase').textContent = phase;
            document.getElementById('chan-detail').textContent = detail;
        }

        function chanLine(key, value, hint) {
            return '<div class="chan-line"><span class="k">' + escapeHtml(key)
                 + '</span><span class="v">' + value
                 + (hint ? ' <span class="hint">' + escapeHtml(hint) + '</span>' : '')
                 + '</span></div>';
        }

        function chanMark(ok, yes, no) {
            return ok ? '<span class="num good">' + yes + '</span>'
                      : '<span class="unset">' + no + '</span>';
        }

        function renderChanTransport(view) {
            const t = view.transport || {}, h = view.health || {};
            // WHAT IS SET, NEVER WHAT IT IS. The bot token and the chat id are
            // secrets on the box that holds the trading keys; the question this
            // page has to answer is whether they are there.
            document.getElementById('chan-transport').innerHTML = [
                chanLine('bot + chat id', chanMark(t.configured, 'set', 'NOT SET'),
                         'tradesync.env'),
                chanLine('alerts topic',
                         chanMark(t.alert_topic, 'set', 'general thread'),
                         'TRADESYNC_TELEGRAM_ALERT_THREAD'),
                chanLine('activity topic',
                         chanMark(t.activity_topic, 'set', 'general thread'),
                         'TRADESYNC_TELEGRAM_ACTIVITY_THREAD'),
                chanLine('dashboard link',
                         chanMark(t.dashboard_url, 'set', 'omitted'),
                         'TRADESYNC_DASHBOARD_URL — plain domain, never a key'),
                chanLine('queued', h.queued || 0),
                chanLine('failed', h.failed
                    ? '<span class="num bad">' + h.failed + '</span>' : 0),
                chanLine('daily report',
                         String(view.effective_digest_hour).padStart(2, '0') + ':00 UTC',
                         (view.settings || {}).notify_digest_hour_utc < 0
                            ? "the firm's own reset hour" : ''),
            ].join('');
        }

        function renderChanSettings(view) {
            const s = view.settings || {};
            document.getElementById('chan-activity').checked =
                !!Number(s.notify_activity_enabled);
            document.getElementById('chan-severity').value = s.notify_min_severity;
            document.getElementById('chan-coalesce').value = s.notify_coalesce_seconds;
            document.getElementById('chan-rate').value = s.notify_rate_per_minute;
            document.getElementById('chan-escalate').value =
                (view.escalate_minutes || []).join(', ');
            document.getElementById('chan-digest').value = s.notify_digest_hour_utc;
        }

        async function saveChanSettings() {
            const raw = document.getElementById('chan-escalate').value.trim();
            const escalate = raw
                ? raw.split(/[,\s]+/).map(Number).filter(n => n > 0)
                : [];
            const body = {
                notify_activity_enabled:
                    document.getElementById('chan-activity').checked ? 1 : 0,
                notify_min_severity: document.getElementById('chan-severity').value,
                notify_coalesce_seconds:
                    Number(document.getElementById('chan-coalesce').value),
                notify_rate_per_minute:
                    Number(document.getElementById('chan-rate').value),
                notify_escalate_minutes: escalate,
                notify_digest_hour_utc:
                    Number(document.getElementById('chan-digest').value),
            };
            if (await post('/control/notify/settings', body)) {
                toast('Channel settings saved');
            }
            await renderChannel();
        }

        async function renderChannel() {
            let view;
            try {
                view = await getJSON('/control/notify');
            } catch (error) {
                document.getElementById('chan-phase').textContent = 'UNREACHABLE';
                document.getElementById('chan-detail').textContent = String(error);
                return;
            }
            chanState = view;
            renderChanStrip(view);
            renderChanTransport(view);
            // DO NOT REDRAW A FORM SOMEONE IS TYPING IN. The same rule the
            // fleet table's action menu and the news dialog already follow —
            // a four-second poll that overwrites a half-typed number is worse
            // than a stale one.
            if (!document.getElementById('gsub-channel')
                    .contains(document.activeElement)) {
                renderChanSettings(view);
            }

            const rows = view.recent || [];
            document.getElementById('chan-scope').textContent = rows.length
                ? 'last ' + rows.length + ' messages, newest first' : '';
            document.getElementById('chan-tbody').innerHTML = rows.length
                ? rows.map(r => {
                    const when = chanWhen(r.edited_at || r.sent_at || r.created_at);
                    const esc = r.escalate_at
                        ? ' <span class="hint">re-pushes '
                          + chanWhen(r.escalate_at) + '</span>' : '';
                    return '<tr><td>' + when + '</td>'
                        + '<td><span class="chan-state ' + r.state + '">'
                        + r.state + '</span></td>'
                        + '<td>' + r.topic + '</td>'
                        + '<td>' + r.severity + '</td>'
                        + '<td><span class="chan-key">' + escapeHtml(r.dedupe_key)
                        + '</span>' + esc
                        + (r.error ? '<div class="hint">' + escapeHtml(r.error)
                                     + '</div>' : '')
                        + '</td>'
                        + '<td class="num">' + r.attempts + '</td></tr>';
                }).join('')
                : '<tr><td colspan="6" class="unset">nothing has been written to '
                  + 'the outbox yet</td></tr>';
        }

        document.getElementById('btn-chan-save')
            .addEventListener('click', saveChanSettings);

        document.getElementById('btn-chan-test').addEventListener('click', async () => {
            const result = await post('/control/notify/test', {});
            if (result) {
                toast('Test message ' + result.state + ' (#' + result.message_id + ')');
            }
            await renderChannel();
        });

        document.getElementById('btn-chan-retry').addEventListener('click', async () => {
            const result = await post('/control/notify/retry', {});
            if (result) {
                toast(result.requeued + ' requeued, '
                      + result.delivered + ' delivered');
            }
            await renderChannel();
        });

        function invalidate() { calendarVersion = null; }

        async function refreshFleet(force) {
            try {
                // THE BADGE FIRST, because the two early returns below skip
                // the version fetch and the badge has to be right on EVERY
                // tab -- that is the entire reason it exists. One scalar on an
                // endpoint already polled every 4 seconds; a second fetch for
                // it would be a second fetch on every tick of every tab.
                let version = null;
                try {
                    version = await getJSON('/live/version');
                    const sev = version.alerts_critical ? 'bad' : 'warn';
                    setBadge('badge-guardrails', version.alerts || 0, sev);
                    setBadge('badge-alerts', version.alerts || 0, sev);
                } catch (error) { /* reported by the catch below */ }

                // GUARDRAILS IS NOT VERSION-GATED, and News is the reason it
                // cannot be. Those counters move on signals, executions,
                // closes and alerts — none of which happen as a release
                // approaches. Cached against them the countdown would freeze
                // at exactly the moment you are staring at it, and the strip
                // would still say CLEAR while routing had already stopped.
                // Same reasoning as 'views._forecast_key' folding the verdicts
                // into its own key.
                // Only the VISIBLE sub renders: three renderers on one tick
                // would make the poll the slowest thing on the page, and two
                // of them would be invisible.
                if (activeTab === 'guardrails') {
                    if (guardSub === 'news') await renderNews();
                    else if (guardSub === 'channel') await renderChannel();
                    else await renderSafety();
                    return;
                }
                // Same exemption, same reason: the factory's numbers move when a
                // hedge agent reports or a lineage advances, and neither of those
                // bumps the signal/execution stamp below. Cached against it, the
                // panel would sit empty on an idle fleet -- which is exactly how
                // it shipped.
                if (activeTab === 'factory') { await renderFactory(); return; }

                if (version === null) version = await getJSON('/live/version');
                const stamp = `${version.signals}:${version.execution}:${version.closes}:${version.alerts}`;
                if (!force && stamp === calendarVersion) return;
                calendarVersion = stamp;

                // Only the visible panel is rendered. Four tabs' worth of
                // fetches on every tick would make the poll the slowest thing
                // on the page, and three of them would be invisible.
                if (activeTab === 'fleet') { await renderFleet(); await renderPickers(); }
                else if (activeTab === 'pipeline') { await renderPipeline(force); await renderOverlap(); }
                else if (activeTab === 'history') await renderHistory();
                else if (activeTab === 'money') await renderMoney();
                syncStatus('control', true);
            } catch (error) {
                // NOT console-only. This is the loop that draws the factory,
                // the fleet, the money and the alerts.
                console.error('control refresh failed:', error);
                syncStatus('control', false, 'the control poll: ' + error.message);
            }
        }

        async function pollControl() {
            await refreshFleet(false);
            if (lang === 'ar') translateTree(document.body);
            setTimeout(pollControl, pollEvery(POLL_SLOW_MS));
        }

        /* **ON A PHONE A TABLE IS A STACK OF CARDS.** Every table is written
           once, for a desk; below 640px the CSS turns each row into a card and
           each cell into "column name ... value". The name comes from the
           header, so every cell is labelled here from its own table's last
           header row (colspans counted, a header's ⓘ text left out). A cell a
           renderer labelled itself keeps its own label. Runs after every
           change to the page, batched to one pass per frame. */
        const CARD_TABLES = 'table.data-table:not(.ft-table):not(.lab-rules), table.trades-container, table.inner-table';
        function headerWords(th) {
            const own = [...th.childNodes].filter(n => n.nodeType === 3 || (n.nodeType === 1
                && !n.matches('.card-info, .card-tip, .badge, button, [hidden]')))
                .map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
            return own;
        }
        function labelTable(table) {
            const head = table.tHead && table.tHead.rows[table.tHead.rows.length - 1];
            if (!head) return;
            const names = [];
            for (const th of head.cells) {
                const word = headerWords(th);
                for (let k = 0; k < (th.colSpan || 1); k++) names.push(word);
            }
            for (const body of table.tBodies) {
                for (const tr of body.rows) {
                    let col = 0;
                    for (const td of tr.cells) {
                        if (td.colSpan === 1 && !td.hasAttribute('data-label') && names[col]) {
                            td.setAttribute('data-label', names[col]);
                        }
                        col += td.colSpan || 1;
                    }
                }
            }
        }
        let cardPass = 0;
        new MutationObserver(() => {
            if (cardPass) return;
            cardPass = requestAnimationFrame(() => {
                cardPass = 0;
                document.querySelectorAll(CARD_TABLES).forEach(labelTable);
            });
        }).observe(document.body, { childList: true, subtree: true });
        document.querySelectorAll(CARD_TABLES).forEach(labelTable);

        showTab(activeTab);
        applyLang();
        // Fire and forget: `applyLang` above has already set `dir` and `lang`
        // so the layout is right from the first paint, and this fills in the
        // words as soon as the file lands. English needs no file at all.
        loadDictionary();
        pollControl();

/* **A STEP IS A SPINNER INCREMENT, NOT A RULE ON WHAT MAY BE TYPED.** The
   browser validates `value` against `min + n x step`, so a field with min 5
   and step 10 refused 65 ("nearest valid values are 55 and 65"-style), and
   alpha with min 0.01 step 0.05 refused 0.21. Every number field's step is
   brought down to the finest decimal its step and min use, so anything typed
   to that precision saves; min and max still apply, and the server checks
   ranges anyway. Run once at load and again for fields added later. */
(function relaxNumberSteps() {
    const dec = v => { const s = String(v); const i = s.indexOf('.'); return i < 0 ? 0 : s.length - i - 1; };
    const fix = el => {
        const st = el.getAttribute('step');
        if (!st || st === 'any' || el.dataset.stepFixed) return;
        const d = Math.max(dec(st), dec(el.getAttribute('min') || '0'));
        el.setAttribute('step', d ? (1 / 10 ** d).toFixed(d) : '1');
        el.dataset.stepFixed = '1';
    };
    const sweep = root => (root.querySelectorAll ? root.querySelectorAll('input[type=number][step]') : []).forEach(fix);
    sweep(document);
    new MutationObserver(ms => ms.forEach(m => m.addedNodes.forEach(n => {
        if (n.nodeType !== 1) return;
        if (n.matches && n.matches('input[type=number][step]')) fix(n); else sweep(n);
    }))).observe(document.body, { childList: true, subtree: true });
})();

