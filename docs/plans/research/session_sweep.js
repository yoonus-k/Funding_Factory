/* node session_sweep.js -- several accounts trading different instruments at
   once, two sessions a day (allocator_contract.md 4.5.2). For k trades open
   together per session, the smallest float that keeps deadlock under 1 in
   100, and how fast the fleet graduates there. Takes several minutes. */
const E = require("./hedge_engine.js");
const q = E.PRESETS.fn1;
const fn1u = Object.assign({}, q, { name: "FN 1-Step 2%/RR 3", phases: [Object.assign({}, q.phases[0], { risk: 2, rr: 3 })], funded: Object.assign({}, q.funded, { risk: 2, rr: 3, payLag: 1 }) });
const products = [fn1u, E.PRESETS.ftmo, E.PRESETS.fn2];
const N = 10, M = 200;
const floats = [2000, 3000, 4000, 5000, 6000, 7000, 8000, 10000, 12000, 14000, 17000, 20000, 24000, 28000, 33000, 40000];
for (const p of products) {
  const t = Object.assign({}, E.TRADE, { kpol: p.funded.dd === "static" ? "stage" : "dynamic" });
  const list = Array.from({ length: N }, () => ({ p, t }));
  console.log("== " + p.name + ", " + N + " accounts, two sessions a day, adaptive routing");
  console.log("per session | trades a day | float for deadlock < 1% | all graduated, day | days per graduation | missed signals");
  for (const k of [1, 2, 3, 5]) {
    const C = Object.assign({}, E.FLEET, { n: N, tpd: 2 * k, session: k, order: "adaptive" });
    let row = null;
    for (const float of floats) {
      const m = E.mcFleets(list, Object.assign({}, C, { float }), M, 7);
      if (m.deadlock + m.liq <= 0.01) { row = [float, m]; break; }
    }
    if (!row) { console.log(`${k} | ${2 * k} | over ${floats[floats.length - 1]} | - | - | -`); continue; }
    const [float, m] = row;
    console.log(`${k} | ${2 * k} | ${float} | ${m.all} | ${Math.round(m.perGrad)} | ${m.missed.toFixed(0)}`);
  }
}
