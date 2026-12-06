/* node routing_sweep.js out.json -- the 7 Dec routing sweep in allocator_contract.md 4.5.
   45 scenarios x every rule, 300 fleets each. Takes several minutes. */
const E = require("./hedge_engine.js");
const out = process.argv[2], fs = require("fs");
const q = E.PRESETS.fn1;
const fn1u = Object.assign({}, q, { name: "FN1 risk2 RR3", phases: [Object.assign({}, q.phases[0], { risk: 2, rr: 3 })], funded: Object.assign({}, q.funded, { risk: 2, rr: 3 }) });
const products = { ftmo: E.PRESETS.ftmo, fn1: E.PRESETS.fn1, fn1rr3: fn1u, fn2: E.PRESETS.fn2, fp2: E.PRESETS.fp2 };
const rules = E.ORDERS.map((o) => [o, { order: o }]).concat([1.5, 2, 4, 5].map((k) => ["adaptive x" + k, { order: "adaptive", tightAt: k }]));
const res = [], M = 300;
for (const [pk, p] of Object.entries(products)) for (const N of [3, 5, 10]) {
  const t = Object.assign({}, E.TRADE, { kpol: p.funded.dd === "static" ? "stage" : "dynamic" });
  const list = Array.from({ length: N }, () => ({ p, t }));
  const free = E.mcFleets(list, Object.assign({}, E.FLEET, { n: N, float: 1e9 }), 300, 11);
  for (const [lvl, k] of [["tight", 0.8], ["medium", 1.0], ["ample", 1.3]]) {
    const float = Math.round(free.drawn.p50 * k / 50) * 50;
    for (const [rn, o] of rules) {
      const m = E.mcFleets(list, Object.assign({}, E.FLEET, { n: N, float }, o), M, 7);
      res.push({ product: pk, N, lvl, float, rule: rn, bad: m.deadlock + m.liq, grad: m.grad / N, all: m.all, allShare: m.allShare, perGrad: m.perGrad, first: m.first, net: m.net });
    }
    fs.writeFileSync(out, JSON.stringify(res));
    console.error(pk, N, lvl, float);
  }
}
console.error("done");
