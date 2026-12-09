// Change each setting and see whether anything moves. A setting that changes
// nothing in a scenario where it should matter is a lever that is not wired.
const E = require(process.argv[2]);
const base = () => {
  const q = E.PRESETS.fn2;
  return { p: JSON.parse(JSON.stringify(Object.assign({}, q, { funded: Object.assign({}, q.funded, { cycle: 5, minPay: 0 }) }))),
           t: Object.assign({}, E.TRADE, { kpol: "stage" }), f: Object.assign({}, E.FLEET, { n: 4, float: 5000, order: "adaptive" }) };
};
const sig = (z) => {
  const list = Array.from({ length: z.f.n }, () => ({ p: z.p, t: z.t }));
  const m = E.mcFleets(list, z.f, 40, 9);
  const c = E.mcChains(z.p, z.t, 150, 9);
  return [m.net, m.days, m.drawn.p99, m.deadlock, m.blocked, m.missed, c.net.mean, c.float.p99, c.attempts, c.days.p50].map((v) => v == null ? "-" : Math.round(v * 1000) / 1000).join(",");
};
const B = sig(base());
const phase = (k, v) => (z) => { z.p.phases.forEach((x) => { x[k] = v; }); };
const funded = (k, v) => (z) => { z.p.funded[k] = v; };
const both = (k, v) => (z) => { z.p.phases.forEach((x) => { x[k] = v; }); z.p.funded[k] = v; };
const top = (k, v) => (z) => { z.p[k] = v; };
const tr = (k, v) => (z) => { z.t[k] = v; };
const fl = (k, v) => (z) => { z.f[k] = v; };
const cases = [
  ["target", phase("target", 6)], ["mll", both("mll", 8)], ["dll", both("dll", 2)], ["dd", both("dd", "eod")],
  ["lock (intraday)", (z) => { both("dd", "intraday")(z); both("lock", 0)(z); }], ["cons", both("cons", 30)],
  ["dayCap", both("dayCap", 20)], ["minDays", phase("minDays", 12)], ["maxDays", phase("maxDays", 6)],
  ["maxRisk", both("maxRisk", 1)], ["risk", both("risk", 2)], ["rr", both("rr", 3)],
  ["size", top("size", 50000)], ["fee", top("fee", 900)], ["activation", top("activation", 150)], ["monthly", top("monthly", 80)],
  ["split", funded("split", 60)], ["minPay", funded("minPay", 4)], ["maxPay", funded("maxPay", 2)], ["buffer", funded("buffer", 1)],
  ["cycle", funded("cycle", 30)], ["payLag", funded("payLag", 0)], ["refund", funded("refund", 100)],
  ["kpol", tr("kpol", "trade")], ["grad clear", tr("grad", "clear")], ["targetMode fixed", tr("targetMode", "fixed")],
  ["wd (with fixed)", (z) => { tr("targetMode", "fixed")(z); tr("wd", 8)(z); }], ["cushion", tr("cushion", 3)],
  ["ratio", tr("ratio", 0.8)], ["allowance", tr("allowance", 0)], ["cost", tr("cost", 6)], ["tpd (trade)", tr("tpd", 4)],
  ["winRate", tr("winRate", 45)], ["refuse", tr("refuse", 10)], ["gapChance", tr("gapChance", 10)],
  ["gapSize (with gaps)", (z) => { tr("gapChance", 10)(z); tr("gapSize", 200)(z); }],
  ["lots", tr("lots", 1)], ["stop (with lots)", (z) => { tr("lots", 1)(z); tr("stop", 20)(z); }],
  ["price (with lots)", (z) => { tr("lots", 1)(z); tr("price", 2000)(z); }], ["lev (with lots)", (z) => { tr("lots", 1)(z); tr("lev", 50)(z); }],
  ["lotStep (with lots)", (z) => { tr("lots", 1)(z); tr("lotStep", 0.1)(z); }], ["dllUse", tr("dllUse", 60)], ["maxAttempts", tr("maxAttempts", 2)],
  ["n", fl("n", 2)], ["float", fl("float", 3000)], ["floor", fl("floor", 1000)], ["tpd (fleet)", fl("tpd", 4)], ["corr", fl("corr", 0.5)],
  ["policy naked", (z) => { fl("policy", "naked")(z); fl("float", 2500)(z); }], ["reserve climb", fl("reserve", "climb")],
  ["payouts all", fl("payouts", "all")], ["shared split", fl("shared", false)], ["maxDays fleet", fl("maxDays", 30)], ["seed", fl("seed", 99)],
  ["order closest", fl("order", "closest")], ["tightAt", fl("tightAt", 5)], ["streak (capped)", (z) => { fl("order", "capped")(z); fl("streak", 1)(z); }],
  ["fanout", fl("fanout", 2)], ["overlap", fl("overlap", 0.5)], ["whileOpen skip", (z) => { fl("overlap", 0.5)(z); fl("whileOpen", "skip")(z); }],
  ["admit", (z) => { fl("admit", 1)(z); fl("float", 3000)(z); }], ["fit shrink", (z) => { fl("fit", "shrink")(z); fl("float", 3000)(z); }],
  ["sessions", fl("sessions", 3)], ["perSession (with sessions)", (z) => { fl("sessions", 2)(z); fl("perSession", 3)(z); }],
  ["lag (fleet, now unused)", fl("lag", 0)],
  ["grad clear, capped payout", (z) => { tr("grad", "clear")(z); funded("maxPay", 2)(z); }],
];
const inert = [];
for (const [name, f] of cases) {
  const z = base(); f(z);
  const bad = E.check(z.p, z.t, z.f);
  if (bad.length) { console.log("REFUSED", name, JSON.stringify(bad)); continue; }
  if (sig(z) === B) inert.push(name);
}
// seed: the Monte Carlo has its own; grad clear: only differs where a payout is capped.
const allowed = ["seed", "lag (fleet, now unused)", "grad clear"];
const wrong = inert.filter((x) => !allowed.includes(x));
console.log(wrong.length ? "settings that changed nothing: " + wrong.join(" | ") : "every setting moves something");
if (wrong.length) process.exit(1);
