/* Run by test_hedge_engine.py. Prints {name: null | "why it failed"}. Each case
   names the audit finding it holds shut (docs/audits/hedge_simulator_audit_*). */
const path = require("path");
const E = require(path.join(__dirname, "../../docs/plans/research/hedge_engine.js"));
const T = (x) => Object.assign({}, E.TRADE, x);
const CLEAN = { cost: 0, allowance: 0, cushion: 0 };
const F = (x) => Object.assign({}, E.FLEET, x);
const out = {};
const near = (a, b, tol, what) => {
  if (!(Math.abs(a - b) <= tol)) throw new Error(`${what || "value"}: ${a}, want ${b} ±${tol}`);
};
const ok = (v, what) => { if (!v) throw new Error(what); };
function test(name, fn) {
  try { fn(); out[name] = null; } catch (e) { out[name] = String(e.message || e); }
}
const ps = Object.entries(E.PRESETS);
const one = (phase, funded, top) => E.firm(Object.assign({ name: "x" }, top),
  [].concat(phase).map((x) => Object.assign({ risk: 2, rr: 2 }, x)), funded || {});
const three = (p, t) => [{ p, t }, { p, t }, { p, t }];

// ---- the random numbers -------------------------------------------------
test("A1 neighbouring seeds give unrelated first draws", () => {
  for (const f of [(i) => [i, 0, 1], (i) => [i, 1, 1], (i) => [7, i, 1], (i) => [i * 104729, 2, 1]]) {
    let m = 0, low = 0;
    const n = 4000;
    for (let i = 0; i < n; i++) { const u = E.rng(...f(i))(); m += u; if (u < 0.1) low++; }
    near(m / n, 0.5, 0.02, "mean"); near(low / n, 0.1, 0.02, "P(u<.1)");
  }
});
test("A1 accounts of one fleet are not correlated", () => {
  for (const d of [1, 2, 3]) {
    const a = [], b = [];
    for (let s = 0; s < 4000; s++) {
      const r = E.rng(s, 0, 1), q = E.rng(s, 1, 1);
      for (let k = 1; k < d; k++) { r(); q(); }
      a.push(r() - 0.5); b.push(q() - 0.5);
    }
    let c = 0;
    a.forEach((v, i) => { c += v * b[i]; });
    near(c / a.length * 12, 0, 0.06, "corr draw " + d);
  }
});
test("A2 changing the seed changes every account", () => {
  const t = T(), p = E.PRESETS.fn1;
  const r = E.runFleet(three(p, t), F({ seed: 1 }), true), q = E.runFleet(three(p, t), F({ seed: 2 }), true);
  r.accts.forEach((A, i) => ok(JSON.stringify(A.ev.map((e) => e.prop)) !== JSON.stringify(q.accts[i].ev.map((e) => e.prop)), "account " + i));
});
test("the same seed answers the same twice", () => {
  const z = () => JSON.stringify(E.runFleet(three(E.PRESETS.ftmo, T({ kpol: "dynamic" })), F({ seed: 5, corr: 0.5 })).net);
  ok(z() === z(), "differs");
});

// ---- the hedge ----------------------------------------------------------
test("the workbook: 60, 108, 162 and +294", () => {
  const p = one([{ target: 8 }, { target: 5 }], { minPay: 3 });
  const pl = E.plan(p, T(CLEAN));
  near(pl.rows[0].k, 60, 1e-9); near(pl.rows[1].k, 108, 1e-9);
  near(pl.owed, 1620, 1e-9); near(pl.net, 294, 1e-9);
});
test("no friction: every chain of every product nets exactly nothing", () => {
  for (const [k, p] of ps) {
    const m = E.mcChains(p, T(Object.assign({ kpol: "dynamic" }, CLEAN)), 300, 3);
    near(m.net.mean, 0, k === "ftmo" ? 12 : 1e-6, k + " net");
    near(m.hole.p95, 0, 1e-6, k + " not returned");
    near(m.net.p05, 0, k === "ftmo" ? 1 : 1e-6, k + " worst");
  }
});
test("no friction, frozen K, static: a death returns everything", () => {
  const m = E.mcChains(one({ target: 8 }), T(CLEAN), 800, 4);
  near(m.hole.p95, 0, 1e-6); near(m.float.p99, E.plan(one({ target: 8 }), T(CLEAN)).float, 1e-6);
});
test("the hedge has no edge of its own: net is payouts less fees", () => {
  for (const [k, p] of ps) {
    const t = T({ cost: 0 });
    const m = E.mcChains(p, t, 2500, 5);
    near(m.net.mean, m.paid - m.fees, 130, k);
  }
});
test("pass rates are the barrier law", () => {
  for (const k of ["fn1", "fn2", "fp2"]) {
    const p = E.PRESETS[k], m = E.mcChains(p, T(CLEAN), 2500, 6);
    p.phases.forEach((x, i) => near(m.passes[i] / m.tries[i], x.mll / (x.mll + x.target), 0.02, k + " phase " + (i + 1)));
  }
});
test("A14 reached funded is counted per challenge", () => {
  const p = E.PRESETS.fn1, m = E.mcChains(p, T(CLEAN), 2000, 7);
  near(m.tries[1] / m.bought, 0.375, 0.02);
});
test("A9 friction is a share of the stop, won or lost", () => {
  const p = one({ target: 4, mll: 4, risk: 2, rr: 2 });
  for (const s of [1, 2, 3, 4, 5, 6]) {
    const r = E.runChain(p, T({ cost: 10, allowance: 0 }), s, true);
    for (let i = 1; i < r.ev.length; i++) {
      const a = r.ev[i - 1], b = r.ev[i];
      if (!["win", "loss"].includes(b.kind) || a.kind === "dead") continue;
      const stake = Math.min(2, a.room), d = b.prop - a.prop;
      near(b.drawn - a.drawn, -a.k * (d + 0.1 * (b.funded ? Math.min(1, a.room) : stake)), 1e-6, "seed " + s);
    }
  }
});
test("A10 the shipped cost reproduces the measured 4.24% on 2-step stages", () => {
  near(E.mcChains(E.PRESETS.fn2, T(), 1500, 8).shortfall, 0.0424, 0.006);
});
test("A11 break-even breaks even", () => {
  for (const [k, p] of ps) for (const kpol of ["stage", "dynamic"]) {
    const t = T({ cushion: 0, kpol }), pl = E.plan(p, t);
    near(pl.net, 0, p.funded.dd === "static" || kpol === "stage" ? 1e-6 : 20, k);
  }
});
test("A12 a frozen K is priced as frozen", () => {
  const p = E.PRESETS.ftmo;
  ok(E.plan(p, T({ kpol: "stage" })).owed < E.plan(p, T({ kpol: "dynamic" })).owed, "not cheaper");
});
test("A13 the payout is the profit that was made", () => {
  const p = one({ target: 8, risk: 3, rr: 3 }, { cons: 20, dayCap: 100, risk: 4, rr: 3 });
  let over = 0;
  for (let s = 1; s < 200; s++) {
    const r = E.runChain(p, T(), s, true), i = r.ev.findIndex((e) => e.kind === "payout");
    if (i < 1) continue;
    const prop = r.ev[i].prop;
    near(r.paid, prop * 800, 1e-6);
    if (prop > r.ev[i].target + 0.5) over++;
  }
  ok(over > 10, "never forced past the target");
});
test("A15 cover does not depend on the float", () => {
  const c = (f) => Math.min(...E.runFleet([{ p: E.PRESETS.fn1, t: T() }], F({ float: f, seed: 3 }), true)
    .accts[0].ev.filter((e) => e.cover != null && e.kind !== "dead").map((e) => e.cover));
  near(c(1e6), c(5e7), 1e-12);
});
test("A8 a payout comes back, and refills only what was drawn", () => {
  const r = E.runFleet([{ p: E.PRESETS.fn2, t: T() }], F({ float: 1e6, seed: 4 }));
  near(r.F.banks[0].bal, 1e6, 1e-6); near(r.accts[0].lbal, 0, 1e-6);
});

// ---- the line -----------------------------------------------------------
test("A16 end of day moves the line once a day, at the close", () => {
  const p = one({ target: 30, mll: 10, dd: "eod", lock: 0, risk: 1, rr: 2 });
  for (let s = 1; s < 30; s++) {
    const ev = E.runChain(p, T({ kpol: "dynamic", tpd: 3, maxAttempts: 2 }), s, true).ev;
    for (let i = 1; i < ev.length; i++) {
      if (ev[i].kind === "win" || ev[i].kind === "loss") near(ev[i].line, ev[i - 1].line, 1e-9, "moved inside a day");
      if (ev[i].kind === "line") near(ev[i].line, ev[i].prop - 10, 1e-9);
    }
  }
});
test("A16 a line that stops at the start never passes it", () => {
  for (const dd of ["eod", "intraday"]) {
    const p = one({ target: 25, mll: 6, dd, lock: 1, risk: 2 }, { mll: 6, dd, lock: 1 });
    for (let s = 1; s < 60; s++) E.runChain(p, T({ kpol: "dynamic" }), s, true).ev.forEach((e) => ok(e.line <= 1e-9, dd + " line " + e.line));
  }
});
test("A16 the intraday law is a fair game", () => {
  for (const [prop, lock, stake, take] of [[0, 0, 2, 10], [0, 0, 8, 12], [3, 1, 4, 9], [0, 1, 8, 12], [-4, 0, 6, 9], [9, 1, 10, 6]]) {
    const r = E.rng(9, prop + 50, take), x = { mll: 10, dd: "intraday", lock };
    let s = 0, v = 0;
    const n = 250000;
    for (let i = 0; i < n; i++) { const m = E.walk(r, x, prop, -10, prop, stake, take, 1).moved; s += m; v += m * m; }
    near(s / n, 0, 4 * Math.sqrt(v / n / n), [prop, lock, stake, take].join());
  }
});
test("A6 how far a loser ran follows the exact law", () => {
  const r = E.rng(3, 3, 3), x = { mll: 99, dd: "static", lock: 0 };
  let n = 0, past = 0;
  for (let i = 0; i < 300000; i++) {
    const w = E.walk(r, x, 0, -99, 0, 1, 2, 1);
    if (!w.win) { n++; if (w.ran >= 1) past++; }
  }
  near(n / 300000, 2 / 3, 0.005); near(past / n, (2 - 1) / (2 * 2), 0.005);   // (R-m)/(R(1+m))
});
test("the dynamic K covers the line after every strike", () => {
  const p = E.PRESETS.ftmo, t = T(Object.assign({ kpol: "dynamic" }, CLEAN));
  for (let s = 1; s < 80; s++) E.runChain(p, t, s, true).ev.forEach((e) => {
    if (e.cover != null && e.k > 0 && e.kind !== "dead" && e.room > 1e-6) near(e.cover, 1, 1e-6, e.kind);
  });
});
test("a frozen K on a moving line leaves money behind", () => {
  const p = E.PRESETS.ftmo;
  const a = E.mcChains(p, T({ kpol: "stage" }), 1000, 3), b = E.mcChains(p, T({ kpol: "dynamic" }), 1000, 3);
  ok(a.hole.p95 > b.hole.p95 + 200, a.hole.p95 + " " + b.hole.p95);
});

// ---- rules --------------------------------------------------------------
test("D daily limit, risk limit and target are never broken", () => {
  for (const [k, p] of ps) for (let s = 1; s < 25; s++) {
    let day = 0, pnl = 0;
    const ev = E.runChain(p, T(), s, true).ev;
    for (let i = 1; i < ev.length; i++) {
      const e = ev[i], a = ev[i - 1];
      if (e.kind !== "win" && e.kind !== "loss") { if (e.kind !== "line") pnl = 0; continue; }
      if (e.day !== day) { day = e.day; pnl = 0; }
      const x = e.funded ? p.funded : p.phases[e.pi];
      pnl += e.prop - a.prop;
      ok(pnl > -x.dll, k + " day " + pnl);
      ok(a.prop - e.prop <= x.risk + 1e-9, k + " risk");
    }
  }
});
test("D minimum days are waited out", () => {
  const p = one({ target: 2, minDays: 5, risk: 2, rr: 2 }, { cycle: 10 });
  for (let s = 1; s < 60; s++) {
    const ev = E.runChain(p, T(), s, true).ev;
    let opened = 1;
    for (const e of ev) {
      if (e.kind === "open" || e.kind === "rebuy") opened = e.day;
      if (e.kind === "pass") { ok(e.day - opened + 1 >= 5, "passed after " + (e.day - opened + 1)); opened = e.day; }
      if (e.kind === "payout") ok(e.day - opened >= 9, "paid after " + (e.day - opened));
    }
  }
});
test("A21 a day is counted once", () => {
  const p = one({ target: 4, risk: 2, rr: 2 }, { risk: 2, rr: 2 });
  for (let s = 1; s < 80; s++) {
    const r = E.runChain(p, T({ tpd: 2 }), s, true, 0);
    ok(r.trades <= r.days * 2, "more than two trades a day");
    const per = {};
    r.ev.forEach((e) => { if (e.kind === "win" || e.kind === "loss") per[e.day] = (per[e.day] || 0) + 1; });
    ok(Math.max(...Object.values(per)) <= 2, "three in a day");
  }
});
test("D a time limit fails it and the hedge is not paid for that", () => {
  const m = E.mcChains(one({ target: 10, maxDays: 2, risk: 1 }), T(CLEAN), 300, 2);
  ok(m.hole.p95 > 0, "nothing lost");
});
test("D refund, activation, monthly, cap and buffer are paid", () => {
  const b = E.plan(one({ target: 8 }), T(CLEAN));
  ok(E.plan(one({ target: 8 }, { refund: 100 }), T(CLEAN)).climb < b.climb, "refund");
  near(E.plan(one({ target: 8 }, {}, { activation: 150 }), T(CLEAN)).owed, b.owed + 150, 1e-9);
  ok(E.plan(one({ target: 8 }, { buffer: 2 }), T(CLEAN)).climb > b.climb + 2, "buffer");
  ok(E.plan(one({ target: 8 }, { maxPay: 0.5 }), T(CLEAN)).climb === null, "cap");
});
test("D the live rule stops at the first payout, owing what is left", () => {
  const p = one({ target: 8 }), t = { targetMode: "fixed", wd: 0.5 };
  const a = E.mcChains(p, T(Object.assign({ grad: "first" }, t)), 300, 2);
  const b = E.mcChains(p, T(Object.assign({ grad: "clear" }, t)), 300, 2);
  ok(a.owing > 100, "owes nothing"); near(b.owing, 0, 1); ok(b.payouts > a.payouts, "one payout each");
});
test("D lots round to the step and carry the rest", () => {
  const p = E.PRESETS.fn2;
  const exact = E.mcChains(p, T(), 1200, 9).net.mean, step = E.mcChains(p, T({ lots: 1 }), 1200, 9).net.mean;
  near(step, exact, 60);
});
test("D refused hedges and gaps cost money", () => {
  const p = E.PRESETS.fn2, base = E.mcChains(p, T(), 1200, 9);
  ok(E.mcChains(p, T({ refuse: 20 }), 1200, 9).hole.p95 > base.hole.p95, "refused");
  ok(E.mcChains(p, T({ gapChance: 10 }), 1200, 9).net.mean < base.net.mean, "gaps");
});
test("an edge helps and no edge is the default", () => {
  ok(E.TRADE.winRate === 0, "default");
  ok(E.mcChains(E.PRESETS.fn2, T({ winRate: 45 }), 600, 1).attempts < E.mcChains(E.PRESETS.fn2, T(), 600, 1).attempts, "no help");
});

// ---- the fleet ----------------------------------------------------------
test("A3 A4 blocking means the float is never spent past its floor", () => {
  for (const [, p] of ps) for (const floor of [0, 500]) for (let s = 1; s < 120; s++) {
    const r = E.runFleet(three(p, T({ kpol: "dynamic", cost: 4 })), F({ float: 3500, floor, seed: s }));
    ok(r.liquidated === 0, "liquidated"); ok(r.low >= floor - 1e-6, "low " + r.low);
  }
});
test("A7 copied trades are checked together", () => {
  for (let s = 1; s < 120; s++) {
    const r = E.runFleet(three(E.PRESETS.fn1, T({ cost: 4 })), F({ float: 4000, corr: 1, seed: s }));
    ok(r.low >= -1e-6, "low " + r.low); ok(r.liquidated === 0, "liquidated");
  }
});
test("A7 copied trades go the same way", () => {
  const r = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e6, corr: 1, seed: 2 }), true);
  const first = r.accts.map((A) => A.ev.find((e) => e.kind === "win" || e.kind === "loss").kind);
  ok(new Set(first).size === 1, first.join());
});
test("A17 the day always moves on", () => {
  for (let s = 1; s < 60; s++) {
    const f = E.newFleet(three(E.PRESETS.fn1, T({ gapChance: 20, gapSize: 300 })), F({ float: 5000, shared: false, seed: s }));
    let g = 0;
    while (!f.done && g++ < 3000) { const d = f.day; E.stepDay(f); ok(f.day === d + 1, "replayed day " + d); }
  }
});
test("A17 a separate float dies alone", () => {
  let seen = 0;
  for (let s = 1; s < 300 && seen < 3; s++) {
    const r = E.runFleet(three(E.PRESETS.fn1, T({ gapChance: 15, gapSize: 400 })), F({ float: 15000, shared: false, seed: s }));
    const n = r.accts.filter((A) => A.outcome === "liquidated").length;
    if (n === 1) { seen++; ok(r.accts.some((A) => A.outcome !== "liquidated"), "all"); }
  }
  ok(seen > 0, "never happened");
});
test("A18 graduated is graduated", () => {
  for (let s = 1; s < 400; s++) {
    const r = E.runFleet(three(E.PRESETS.fn1, T({ gapChance: 10 })), F({ float: 5000, seed: s }));
    ok(r.graduated === r.accts.filter((A) => A.payouts > 0).length, "seed " + s);
  }
});
test("a fleet of one is the chain", () => {
  for (const [k, p] of ps) for (let s = 1; s < 40; s++) {
    const t = T({ kpol: "dynamic" }), a = E.runChain(p, t, s);
    const b = E.runFleet([{ p, t }], F({ float: 1e8, seed: s, tpd: t.tpd, maxDays: 20000 }));
    near(b.net, a.net, 1e-3, k); ok(b.days === a.days, k + " days");
  }
});
test("money is conserved", () => {
  for (let s = 1; s < 150; s++) {
    const t = T({ cost: 0, allowance: 0 }), r = E.runFleet(three(E.PRESETS.fn2, t), F({ float: 9000, seed: s, corr: 0.3 }), true);
    let hedge = 0, fees = 0, paid = 0;
    r.accts.forEach((A) => { fees += A.attempt * 600; paid += A.paid; });
    r.accts.forEach((A) => A.ev.forEach((e, i) => {
      if ((e.kind === "win" || e.kind === "loss") && i) hedge -= A.ev[i - 1].k * (e.prop - A.ev[i - 1].prop);
    }));
    near(r.net, hedge + paid - fees, 1e-3, "seed " + s);
  }
});
test("more float never graduates fewer, within noise", () => {
  let last = 0;
  for (const f of [4000, 8000, 16000, 64000]) {
    const g = E.mcFleets(three(E.PRESETS.fn1, T()), F({ float: f }), 250, 3).grad;
    ok(g > last - 0.1, f + ": " + g + " after " + last); last = g;
  }
  ok(last > 2.9, "ample float " + last);
});
test("D a fleet may mix firms", () => {
  const r = E.runFleet([{ p: E.PRESETS.ftmo, t: T({ kpol: "dynamic" }) }, { p: E.PRESETS.fn2, t: T() }], F({ float: 1e6 }));
  ok(r.graduated === 2, r.ending);
});
test("B6 an ending says what happened", () => {
  const r = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 300 }));
  ok(r.deadlocked, r.ending); r.accts.forEach((A) => ok(A.outcome === "deadlocked", A.outcome));
});

// ---- input --------------------------------------------------------------
test("C6 nonsense is refused and named", () => {
  const p = E.PRESETS.fn1;
  ok(E.check(p, T(), F()).length === 0, "good one refused");
  for (const x of [{ size: 0 }, { fee: -1 }, { fee: NaN }, { phases: [1, 2, 3, 4].map(() => E.part({})) },
    { phases: [E.part({ mll: 0 })] }, { phases: [E.part({ dd: "odd" })] }, { funded: Object.assign({}, E.FUNDED, { split: 0 }) }]) {
    ok(E.check(Object.assign({}, p, x), T(), F()).length > 0, JSON.stringify(x));
  }
  ok(E.check(p, T({ ratio: 0 }), F()).length > 0, "ratio");
  ok(E.check(p, T(), F({ lag: 0 })).length === 0, "a lag of 0 is a real answer");
});
test("C5 a payout lag of nothing lands the same day", () => {
  const withLag = (payLag) => Object.assign({}, E.PRESETS.fn1, { funded: Object.assign({}, E.PRESETS.fn1.funded, { payLag }) });
  const run = (payLag) => E.runFleet([{ p: withLag(payLag), t: T() }], F({ float: 1e6, seed: 3 }), true);
  const at = (r) => ({ paid: r.accts[0].ev.find((e) => e.kind === "payout").day, landed: r.F.ev.find((e) => e.kind === "landed").day });
  const a = at(run(0)), b = at(run(5)), c = at(run(1));
  ok(a.landed === a.paid, "on demand landed on day " + a.landed + ", paid on " + a.paid);
  ok(b.landed === b.paid + 5, "5 days landed on day " + b.landed + ", paid on " + b.paid);
  ok(c.landed === c.paid + 1, "1 day landed on day " + c.landed + ", paid on " + c.paid);
});
test("the payout lag is the product's: two firms in one fleet land on their own days", () => {
  const firm = (payLag) => Object.assign({}, E.PRESETS.fn1, { funded: Object.assign({}, E.PRESETS.fn1.funded, { payLag }) });
  const r = E.runFleet([{ p: firm(0), t: T() }, { p: firm(7), t: T() }], F({ float: 1e6, seed: 4 }), true);
  const paid = r.accts.map((A) => (A.ev.find((e) => e.kind === "payout") || {}).day);
  const landed = r.F.ev.filter((e) => e.kind === "landed").map((e) => e.day).sort((x, y) => x - y);
  ok(paid.every((d) => d != null), "both should graduate");
  ok(JSON.stringify(landed) === JSON.stringify([paid[0], paid[1] + 7].sort((x, y) => x - y)), "landed " + landed + " paid " + paid);
});
test("C15 percentiles are nearest rank", () => {
  const a = Array.from({ length: 100 }, (_, i) => i + 1);
  near(E.pct(a, 0.99), 99, 0); near(E.pct(a, 0.5), 50, 0); near(E.pct(a, 1), 100, 0);
});
test("the engine rebuilds itself from its own source, for a worker", () => {
  const G = eval(E.source)();
  near(G.runChain(G.PRESETS.fn1, T(), 5).net, E.runChain(E.PRESETS.fn1, T(), 5).net, 1e-9);
});

test("B1 a graduated account owes nothing and its hedge is off", () => {
  for (const [, p] of ps) for (let s = 1; s < 30; s++) {
    const r = E.runChain(p, T({ kpol: "dynamic" }), s, true), e = r.ev[r.ev.length - 1];
    if (!r.graduated) continue;
    near(e.owed, r.owing, 1e-6, "owed"); near(e.k, 0, 0, "K"); ok(e.cover === null || r.owing > 0.5, "cover");
  }
});

// ---- trailing on each close --------------------------------------------
const closeP = () => one({ target: 8, mll: 10, dd: "close", lock: 1, risk: 3 },
  { mll: 10, dd: "close", lock: 1, risk: 2 });
test("close: the line moves when a trade closes at a new best, and only then", () => {
  const p = one({ target: 30, mll: 10, dd: "close", lock: 0, risk: 1, rr: 2 });
  let moved = 0;
  for (let s = 1; s < 30; s++) {
    const ev = E.runChain(p, T({ kpol: "dynamic", tpd: 3, maxAttempts: 2 }), s, true).ev;
    for (let i = 1; i < ev.length; i++) {
      const e = ev[i], b = ev[i - 1];
      if (b.kind === "dead") continue;
      if (e.kind === "loss") near(e.line, b.line, 1e-9, "moved on a loss");
      if (e.kind === "win") {
        near(e.line, Math.max(b.line, e.prop - 10), 1e-9, "win");
        if (e.line > b.line + 1e-9) moved++;
      }
    }
  }
  ok(moved > 20, "never moved");
});
test("close: no friction, the dynamic K returns everything", () => {
  const m = E.mcChains(closeP(), T(Object.assign({ kpol: "dynamic" }, CLEAN)), 400, 3);
  // Like FTMO: the last trade to the payout is cut short, so a few dollars
  // of the climb are owed after it. Nothing is lost to a death.
  near(m.net.mean, 0, 12, "net"); near(m.hole.p95, 0, 1e-6, "not returned");
  ok(m.outcomes.graduated === 400, JSON.stringify(m.outcomes));
  for (let s = 1; s < 60; s++) E.runChain(closeP(), T(Object.assign({ kpol: "dynamic" }, CLEAN)), s, true).ev.forEach((e) => {
    if (e.cover != null && e.k > 0 && e.kind !== "dead" && e.room > 1e-6) near(e.cover, 1, 1e-6, e.kind);
  });
});
test("close: small trades re-strike often and can price a product out", () => {
  const p = one({ target: 10, mll: 6, dd: "close", lock: 1, risk: 2 }, { mll: 6, dd: "close", lock: 1, risk: 1 });
  const t = T(Object.assign({ kpol: "dynamic" }, CLEAN));
  ok(E.plan(p, t).climb == null, "a climb was found");
  const q = one({ target: 10, mll: 6, dd: "eod", lock: 1, risk: 2 }, { mll: 6, dd: "eod", lock: 1, risk: 1 });
  ok(E.plan(q, t).climb != null, "end of day has no climb either");
});
test("close: a frozen K leaves money behind", () => {
  const a = E.mcChains(closeP(), T({ kpol: "stage" }), 1000, 3), b = E.mcChains(closeP(), T({ kpol: "dynamic" }), 1000, 3);
  ok(a.hole.p95 > b.hole.p95 + 100, a.hole.p95 + " " + b.hole.p95);
});

// ---- routing ------------------------------------------------------------
test("routing: closest first, spread last, capped after a streak", () => {
  const f = E.newFleet(three(E.PRESETS.fn1, T()), F({ float: 1e6, order: "closest" }));
  f.accts[1].prop = 9;
  ok(E.rank(f)[0] === f.accts[1], "closest");
  f.C.order = "spread"; ok(E.rank(f)[2] === f.accts[1], "spread");
  f.C.order = "capped"; f.last = f.accts[1]; f.run = 3; ok(E.rank(f)[2] === f.accts[1], "capped");
  f.run = 2; ok(E.rank(f)[0] === f.accts[1], "capped too soon");
  f.C.order = "least-need"; ok(E.rank(f)[0] === f.accts[1], "least need");
});
test("routing: every rule keeps the float off its floor", () => {
  for (const order of E.ORDERS) for (const x of [{}, { admit: 1 }, { fit: "shrink" }, { fanout: 2 }]) {
    for (let s = 1; s < 25; s++) {
      const r = E.runFleet(three(E.PRESETS.fn1, T({ cost: 4 })), F(Object.assign({ float: 3500, floor: 300, seed: s, order }, x)));
      ok(r.liquidated === 0, order + " liquidated"); ok(r.low >= 300 - 1e-6, order + " low " + r.low);
    }
  }
});
test("routing: copies open together and go the same way", () => {
  const r = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e6, fanout: 3, order: "closest", seed: 2 }), true);
  const first = r.accts.map((A) => A.ev.find((e) => e.kind === "win" || e.kind === "loss").kind);
  ok(new Set(first).size === 1, first.join());
});
test("routing: a fleet of one is the same under every rule", () => {
  const p = E.PRESETS.fn2, t = T(), a = E.runFleet([{ p, t }], F({ float: 1e6, seed: 5 })).net;
  for (const order of E.ORDERS) near(E.runFleet([{ p, t }], F({ float: 1e6, seed: 5, order })).net, a, 1e-9, order);
});
test("routing: a held purchase is not a deadlock in disguise", () => {
  for (let s = 1; s < 40; s++) {
    const r = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 2500, admit: 1, order: "closest", seed: s, maxDays: 3000 }));
    ok(r.ending !== "out of calendar", "seed " + s + " ran out the calendar");
  }
});
test("routing: adaptive is turns when the float is never tight", () => {
  for (let s = 1; s < 6; s++) {
    const a = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e7, seed: s })), b = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e7, seed: s, order: "adaptive" }));
    near(b.net, a.net, 1e-9, "seed " + s);
  }
});
test("routing: adaptive deadlocks less than turns on a tight float", () => {
  const list = [1, 2, 3, 4, 5].map(() => ({ p: E.PRESETS.fn1, t: T() }));
  const a = E.mcFleets(list, F({ float: 3000, n: 5 }), 200, 3), b = E.mcFleets(list, F({ float: 3000, n: 5, order: "adaptive" }), 200, 3);
  ok(b.deadlock < a.deadlock, "adaptive " + b.deadlock + " against turns " + a.deadlock);
});
test("the record: a pass and a payout touch the target, a death touches the line", () => {
  const dd = (p, d) => Object.assign({}, p, { phases: p.phases.map((x) => Object.assign({}, x, { dd: d })), funded: Object.assign({}, p.funded, { dd: d }) });
  const prods = Object.values(E.PRESETS).concat([dd(E.PRESETS.fn2, "close"), dd(E.PRESETS.fn2, "intraday")]);
  let passes = 0, deaths = 0;
  for (const p of prods) for (const order of ["turns", "adaptive"]) for (let seed = 1; seed <= 4; seed++) {
    const r = E.runFleet(three(p, T({ kpol: "dynamic" })), F({ float: 6000, order, seed }), true);
    for (const A of r.accts) {
      let last = null, key = null, line = null;
      for (const e of A.ev) {
        const k = e.attempt + "|" + e.pi + "|" + e.funded;
        if (k !== key) { key = k; line = e.line; }
        ok(e.line >= line - 1e-9, "the fail line moved down inside a stage");
        line = e.line;
        if (e.kind === "win" || e.kind === "loss") {
          last = e;
          if (!e.unhedged && e.kUsed > 0) ok(e.kind === "win" ? e.hedge <= 1e-9 : e.hedge >= -1e-9, "the hedge moved with the prop");
        }
        if (e.kind === "pass" || e.kind === "payout") { passes++; ok(last && last.kind === "win" && last.prop >= last.target - 1e-6, e.kind + " without touching the target"); }
        if (e.kind === "dead" && !/out of time/.test(e.label)) { deaths++; ok(last && last.prop <= last.line + 1e-6, "a death above the line"); }
      }
    }
    ok(r.hist.every((h) => h.dayLow <= h.bal + 1e-9), "the day's low above its close");
  }
  ok(passes > 50 && deaths > 50, "too little to look at: " + passes + " passes, " + deaths + " deaths");
});
test("overlap: trades open together never take the float under its floor", () => {
  for (let seed = 1; seed < 30; seed++) {
    const r = E.runFleet([1, 2, 3, 4].map(() => ({ p: E.PRESETS.fn1, t: T() })), F({ float: 3000, overlap: 1, tpd: 3, order: "adaptive", seed }));
    ok(r.liquidated === 0 && r.low >= -1e-6, "seed " + seed + " low " + r.low);
  }
});
test("overlap: one account cannot take a second signal while its trade is open", () => {
  const one = E.runFleet([{ p: E.PRESETS.fn1, t: T() }], F({ float: 1e6, overlap: 1, seed: 3 }));
  ok(one.missed > 0, "a lone account took overlapping signals");
  const skip = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e6, overlap: 1, whileOpen: "skip", seed: 3 }));
  const other = E.runFleet(three(E.PRESETS.fn1, T()), F({ float: 1e6, overlap: 1, seed: 3 }));
  ok(skip.missed > other.missed, "skipping should miss more than passing it on");
});
test("sessions: k trades open together, on k different accounts, never under the floor", () => {
  for (let seed = 1; seed < 15; seed++) {
    const r = E.runFleet([1, 2, 3, 4, 5, 6].map(() => ({ p: E.PRESETS.fn1, t: T() })), F({ float: 5000, tpd: 6, session: 3, order: "adaptive", seed }), true);
    ok(r.liquidated === 0 && r.low >= -1e-6, "seed " + seed + " low " + r.low);
    const perDay = new Map();
    for (const A of r.accts) for (const e of A.ev) if (e.kind === "win" || e.kind === "loss") {
      const k = A.i + "|" + e.day; perDay.set(k, (perDay.get(k) || 0) + 1);
    }
    ok([...perDay.values()].every((c) => c <= 2), "an account took more than one trade in a session");
  }
});
test("sessions a day x trades a session: 2 x 3 on 3 accounts is two trades each, one a session", () => {
  for (let seed = 1; seed < 10; seed++) {
    const list = (tpd) => [1, 2, 3].map(() => ({ p: E.PRESETS.fn1, t: T({ tpd }) }));
    const a = E.runFleet(list(5), F({ float: 1e6, sessions: 2, perSession: 3, seed }), true);
    const b = E.runFleet(list(2), F({ float: 1e6, tpd: 6, session: 3, seed }), true);
    ok(a.days === b.days && Math.abs(a.net - b.net) < 1e-6, "sessions is not tpd 6, session 3 with one account's trades a day = 2");
    const perDay = new Map();
    for (const A of a.accts) for (const e of A.ev) if (e.kind === "win" || e.kind === "loss") {
      const k = A.i + "|" + e.day; perDay.set(k, (perDay.get(k) || 0) + 1);
    }
    ok([...perDay.values()].every((c) => c <= 2), "an account took more than one trade a session");
    ok([...perDay.values()].filter((c) => c === 2).length > perDay.size / 2, "accounts mostly trade both sessions");
  }
  ok(E.check(E.PRESETS.fn1, T(), F({ sessions: 2, perSession: 0 })).length > 0, "0 trades a session refused");
});
test("compare: same seeds give the same answer, and the float it finds keeps deadlock under 1 in 100", () => {
  const sc = { prods: [{ p: E.PRESETS.fn1, t: T() }], mix: [], main: 0,
    f: F({ n: 3, float: 3000, sessions: 2, perSession: 2, order: "adaptive" }) };
  const o = { chains: 200, fleets: 120, search: 120 };
  const a = E.compare(sc, o), b = E.compare(JSON.parse(JSON.stringify(sc)), o);
  ok(JSON.stringify(a) === JSON.stringify(b), "two runs of one scenario differ");
  ok(a.need.n1 != null && a.need.at.bad <= 0.01 + 1e-9, "at the float found, deadlock is " + (a.need.at && a.need.at.bad));
  ok(a.need.n5 == null || a.need.n5 <= a.need.n1, "1 in 20 needs more float than 1 in 100");
  // the float a step below what it found deadlocks more often than 1 in 100
  const below = E.mcFleets(E.scenario(sc).list, Object.assign({}, E.scenario(sc).f, { float: a.need.n1 - Math.max(50, Math.round(a.need.n1 / 200 / 50) * 50) }), o.search, 7);
  ok(below.deadlock + below.liq > 0.01 || a.need.n1 <= 50, "a smaller float would have done");
  ok(a.curve.length >= 8 && a.curve.every((q, i) => !i || q[0] > a.curve[i - 1][0]), "the curve is not sorted by float");
  ok(a.N === 3 && a.tpd === 4, "sessions 2 x 2 is 4 trades a day on 3 accounts");
});
test("compare: a mixed fleet trades what its mix says, and a bad scenario is refused", () => {
  const sc = { prods: [{ p: E.PRESETS.fn1, t: T({ tpd: 9 }) }, { p: E.PRESETS.ftmo, t: T() }], mix: [0, 1, 1], main: 0,
    f: F({ n: 4, sessions: 3, perSession: 1 }) };
  const v = E.scenario(sc);
  ok(v.list.map((z) => z.p.name).join() === [E.PRESETS.fn1.name, E.PRESETS.ftmo.name, E.PRESETS.ftmo.name, E.PRESETS.fn1.name].join(), "mix");
  ok(v.list.every((z) => z.t.tpd === 3), "one account's trades a day is the sessions");
  ok(E.checkScenario(sc).length === 0, "a good scenario refused");
  ok(E.checkScenario(Object.assign({}, sc, { f: F({ sessions: 2, perSession: 0 }) })).length > 0, "0 trades a session passed");
  ok(E.checkScenario({ prods: [] }).length > 0, "an empty scenario passed");
});
test("detail: keeping the paths changes no figure, and the paths add up", () => {
  const list = [1, 2, 3].map(() => ({ p: E.PRESETS.fn2, t: T() }));
  const C = F({ n: 3, float: 4000, sessions: 2, perSession: 3, order: "adaptive" });
  const a = E.mcFleets(list, C, 60, 7), b = E.mcFleets(list, C, 60, 7, null, true), d = b.detail;
  delete b.detail;
  ok(JSON.stringify(a) === JSON.stringify(b), "the detail run is not the same run");
  ok(d.grid.every((x, k) => !k || x > d.grid[k - 1]), "days not in order");
  for (const s of [d.bal, d.wealth, d.grads]) for (const q of s) if (q) ok(q[0] <= q[1] && q[1] <= q[2] && q[2] <= q[3] && q[3] <= q[4], "bands out of order");
  ok(Object.values(d.outcomes).reduce((x, y) => x + y, 0) === 3 * 60, "outcomes do not add up to the accounts");
  ok(d.attempts.reduce((x, y) => x + y, 0) === 3 * 60, "challenges bought do not add up");
  ok(d.stages.every((st) => st.passes <= st.tries), "more passes than tries");
  ok(Math.abs(d.lost + (1 - d.lost) - 1) < 1e-12 && d.backShare <= 1 - d.lost + 1e-12, "a fleet that lost money got back to even");
  ok(d.net.q.every((v, k) => !k || v >= d.net.q[k - 1]), "the spread is not in order");
  ok(Math.abs(d.net.mean - a.net) < 1e-6, "the spread's mean is not the result");
  ok(d.hole.q[0] >= 0, "a cash hole below zero");
});
test("detail: the gate never holds more than the float has free, and the sizing keeps a day under its limit", () => {
  for (let seed = 1; seed < 12; seed++) {
    const r = E.runFleet([1, 2, 3, 4].map(() => ({ p: E.PRESETS.fn2, t: T() })), F({ n: 4, float: 3000, floor: 500, sessions: 2, perSession: 3, seed }));
    ok(r.peakHeld <= 3000 - 500 + 1e-6, "held " + r.peakHeld + " of 2500 free, seed " + seed);
    ok(r.dllUsed <= 1 + 1e-9, "a day used " + r.dllUsed + " of its limit, seed " + seed);
  }
});
test("compare: the range holds the float it found, and the live side adds up", () => {
  const sc = { prods: [{ p: E.PRESETS.fn1, t: T({ lots: 1 }) }], mix: [], main: 0, f: F({ n: 4, float: 3000, sessions: 2, perSession: 3, order: "adaptive" }) };
  const r = E.compare(sc, { chains: 150, fleets: 80, search: 80 });
  ok(r.need.n1 == null || (r.need.n1lo <= r.need.n1 + 1e-9 && r.need.n1 <= r.need.n1hi + 1e-9), "range " + r.need.n1lo + " " + r.need.n1 + " " + r.need.n1hi);
  // the range is where the deadlock curve crosses 1 in 100 give or take its sampling error
  const e1 = 1.96 * Math.sqrt(0.01 * 0.99 / 80), c = r.curve;
  const cross = (lv) => { for (let i = c.length - 1; i >= 0; i--) if (c[i][1] > lv + 1e-12) return i === c.length - 1 ? null : c[i][0] + (c[i][1] - lv) / (c[i][1] - c[i + 1][1]) * (c[i + 1][0] - c[i][0]); return c[0][0]; };
  if (r.need.n1 != null) {
    near(r.need.n1lo, Math.min(r.need.n1, cross(0.01 + e1) ?? r.need.n1), 1e-6, "low end of the range");
    near(r.need.n1hi, Math.max(r.need.n1, cross(Math.max(0, 0.01 - e1)) ?? r.need.n1), 1e-6, "high end of the range");
    ok(r.need.n1lo < r.need.n1hi, "a range of nothing");
  }
  near(r.live.peakLots, r.live.lots * r.live.together, 1e-9, "peak lots");
  ok(r.live.together === 3, "three trades a session on four accounts is three open together");
  near(r.live.margin, r.live.peakLots * 100 * 4000 / 2000, 1e-6, "margin");
  ok(r.fleet.value == null || Math.abs(r.fleet.value - r.fleet.net / 3 / (r.fleet.days / 30)) < 1e-6, "result per $1,000 a month");
  ok(r.detail && r.detail.grid.length > 1, "no paths");
});
test("routing: unknown rules are refused", () => {
  ok(E.check(E.PRESETS.fn1, T(), F({ order: "best" })).some((b) => b.field === "routing"), "order");
  ok(E.check(E.PRESETS.fn1, T(), F({ fanout: 0 })).some((b) => b.field === "copies"), "fanout");
});

// ---- for the comparison with Firm Lab ----------------------------------
const cmp = {};
for (const [k, p] of ps) {
  const t = T({ kpol: "dynamic", allowance: 3, cost: 3, dllUse: 98, maxAttempts: 25 });
  const m = E.mcChains(p, t, 3000, 21), pl = E.plan(p, t);
  cmp[k] = { product: p, trade: t, attempts: m.attempts, p50: m.float.p50, p95: m.float.p95,
    net: m.net.mean, hole: m.hole.p95, owed: pl.owed, climb: pl.climb, float: pl.float, score: pl.score };
}
console.log(JSON.stringify({ out, cmp }));
