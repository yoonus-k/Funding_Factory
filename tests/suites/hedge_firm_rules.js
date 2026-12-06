// Each firm rule, checked against what the engine actually did.
const E = require(process.argv[2]);
const EPS = 1e-6, bad = [];
const prod = (funded, phase) => {
  const q = E.PRESETS.fn2;
  return Object.assign({}, q, { phases: q.phases.map((x) => Object.assign({}, x, phase || {})), funded: Object.assign({}, q.funded, funded || {}) });
};
const runs = (p, f, n) => Array.from({ length: n || 25 }, (_, s) =>
  E.runFleet([1, 2, 3].map(() => ({ p, t: Object.assign({}, E.TRADE) })), Object.assign({}, E.FLEET, { n: 3, float: 1e6, order: "adaptive", seed: s + 1 }, f || {}), true));
const trades = (A) => A.ev.filter((e) => e.kind === "win" || e.kind === "loss");

// cycle: no payout before `cycle` days in the funded stage
for (const cycle of [0, 10, 30]) {
  let n = 0;
  for (const r of runs(prod({ cycle }))) for (const A of r.accts) {
    let start = null;
    for (const e of A.ev) {
      if (e.kind === "pass" && e.funded) start = e.day;
      if (e.kind === "payout") { n++; if (start != null && e.day - start < cycle - 1) bad.push(`cycle ${cycle}: payout ${e.day - start} days after funded`); }
    }
  }
  if (!n) bad.push(`cycle ${cycle}: no payouts to check`);
}
// dayCap and consistency: a day's gain in a stage stays under its share of the target
for (const [k, v] of [["dayCap", 25], ["cons", 30]]) {
  let n = 0;
  for (const r of runs(prod({ [k]: v }, { [k]: v }))) for (const A of r.accts) {
    const day = new Map();
    for (const e of trades(A)) {
      const key = e.day + "|" + e.attempt + "|" + e.pi + "|" + e.funded;
      day.set(key, (day.get(key) || 0) + e.pnl);
      if (e.target != null && k === "dayCap" && day.get(key) > e.target * v / 100 + 1e-3) bad.push(`dayCap: ${day.get(key).toFixed(3)} > ${(e.target * v / 100).toFixed(3)}`);
      n++;
    }
    if (k === "cons") {
      // at a pass or payout the best day is within cons% of the profit made
      let best = 0, key0 = null; const days = new Map();
      for (const e of A.ev) {
        const key = e.attempt + "|" + e.pi + "|" + e.funded;
        if (key !== key0) { key0 = key; days.clear(); best = 0; }
        if (e.kind === "win" || e.kind === "loss") { days.set(e.day, (days.get(e.day) || 0) + e.pnl); best = Math.max(best, days.get(e.day)); }
        if ((e.kind === "win") && A.ev[A.ev.indexOf(e) + 1] && ["pass", "payout", "hold"].includes(A.ev[A.ev.indexOf(e) + 1].kind)) {
          if (best > e.prop * v / 100 + 1e-3) bad.push(`cons: best day ${best.toFixed(2)} > ${v}% of ${e.prop.toFixed(2)}`);
        }
      }
    }
  }
  if (!n) bad.push(k + ": nothing traded");
}
// minPay: no payout under the minimum
{
  let n = 0;
  for (const r of runs(prod({ minPay: 3 }))) for (const A of r.accts) for (const e of A.ev) if (e.kind === "payout") {
    n++; const pct = +e.label.replace(/\D+/g, " ").trim().split(" ")[0] / (A.p.size / 100) / (A.p.funded.split / 100);
    if (pct < 3 - 1e-3) bad.push(`minPay: paid ${pct.toFixed(2)}%`);
  }
  if (!n) bad.push("minPay: no payouts");
}
// trades a day: no account trades more than the fleet allows, and the fleet no more than tpd
for (const tpd of [1, 2, 4]) {
  for (const r of runs(prod(), { tpd }, 10)) {
    const perDay = new Map();
    for (const A of r.accts) {
      const mine = new Map();
      for (const e of trades(A)) { mine.set(e.day, (mine.get(e.day) || 0) + 1); perDay.set(e.day, (perDay.get(e.day) || 0) + 1); }
      for (const [d, c] of mine) if (c > tpd) bad.push(`tpd ${tpd}: A${A.i + 1} took ${c} on day ${d}`);
    }
    for (const [d, c] of perDay) if (c > tpd) bad.push(`tpd ${tpd}: fleet took ${c} on day ${d}`);
  }
}
// floor: with blocking, the float never goes under the floor, intraday included
for (const s of [1, 2, 3, 4, 5, 6, 7, 8]) {
  const r = E.runFleet([1, 2, 3, 4].map(() => ({ p: prod(), t: Object.assign({}, E.TRADE) })), Object.assign({}, E.FLEET, { n: 4, float: 4000, floor: 1500, seed: s, overlap: 0.5 }), true);
  if (r.F.banks.some((b) => b.low < 1500 - 1e-6)) bad.push(`floor: low ${Math.min(...r.F.banks.map((b) => b.low)).toFixed(0)} under 1500, seed ${s}`);
  if (r.hist.some((h) => h.dayLow < 1500 - 1e-6)) bad.push(`floor: a day's low under 1500, seed ${s}`);
}
// graduation: with a capped payout, "first" cannot clear the sunk cost and "clear" keeps paying until it does
{
  const p = prod({ maxPay: 2 });
  const first = E.mcChains(p, Object.assign({}, E.TRADE, { grad: "first" }), 120, 9);
  const clear = E.mcChains(p, Object.assign({}, E.TRADE, { grad: "clear" }), 120, 9);
  if (!(clear.graduated > 0.9 && clear.owing < 1)) bad.push("grad clear: graduated " + clear.graduated + ", owing " + clear.owing);
  if (!(first.graduated < clear.graduated)) bad.push("grad first should graduate less than clear when payouts are capped");
}
console.log(bad.length ? bad.slice(0, 15).join(" | ") : "every rule holds");
if (bad.length) process.exit(1);
