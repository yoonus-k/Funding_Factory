/* node hedge_report.js > hedge_results.md
   Every figure in hedge_results.md, from the engine the page uses. */
const E = require("./hedge_engine.js");
const n = (v) => v == null ? "—" : Math.round(v).toLocaleString("en-US");
const T = (x) => Object.assign({}, E.TRADE, x);
const natural = (p) => p.funded.dd === "static" ? "stage" : "dynamic";
const say = (s) => console.log(s);
const N = 5000;

say("# What the hedge simulator says\n");
say("Written by `node hedge_report.js`. Nothing here is typed by hand, and the same");
say("seeds give the same file.\n");
say(`No trading edge, ${E.TRADE.allowance}% K allowance, ${E.TRADE.cost}% of the stop per trade, ${E.TRADE.cushion}% cushion,`);
say(`first payout graduates (the live rule), ${N.toLocaleString("en-US")} chains. A trailing product uses the dynamic K.`);
say("Firm rules are from the research notes: check them before using any of this.\n");
say("**The float excludes fees and margin.** The result excludes the funded account you keep.\n");
say("## One account\n");
say("| product | K | clean run | typical | 1 in 20 | 1 in 100 | graduate | challenges | result | not returned, 1 in 20 |");
say("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|");
for (const p of Object.values(E.PRESETS)) {
  const t = T({ kpol: natural(p) }), m = E.mcChains(p, t, N, 7);
  say(`| ${p.name} | ${t.kpol} | ${n(E.plan(p, t).float)} | ${n(m.float.p50)} | ${n(m.float.p95)} | ${n(m.float.p99)} | ${(100 * m.graduated).toFixed(1)}% | ${m.attempts.toFixed(1)} | ${n(m.net.mean)} | ${n(m.hole.p95)} |`);
}
say("\n## The same, with no friction at all\n");
say("A death returns everything, so a static chain always draws the clean float and ends on the cushion. A trailing one draws more when it chops, because its K follows the line.\n");
say("| product | clean run | 1 in 100 | result | not returned, 1 in 20 |");
say("|---|---:|---:|---:|---:|");
for (const p of Object.values(E.PRESETS)) {
  const t = T({ kpol: natural(p), cost: 0, allowance: 0 }), m = E.mcChains(p, t, 2000, 7);
  say(`| ${p.name} | ${n(E.plan(p, t).float)} | ${n(m.float.p99)} | ${n(m.net.mean)} | ${n(m.hole.p95)} |`);
}
say("\n## What a frozen K costs on a trailing line\n");
say("FTMO 1-Step, and the same product if its line were intraday.\n");
say("| line | K | 1 in 100 float | not returned, 1 in 20 | result |");
say("|---|---|---:|---:|---:|");
for (const dd of ["eod", "intraday"]) for (const kpol of ["stage", "dynamic"]) {
  const q = E.PRESETS.ftmo, p = Object.assign({}, q, {
    phases: q.phases.map((x) => Object.assign({}, x, { dd })),
    funded: Object.assign({}, q.funded, { dd }) });
  const m = E.mcChains(p, T({ kpol }), N, 7);
  say(`| ${dd} | ${kpol} | ${n(m.float.p99)} | ${n(m.hole.p95)} | ${n(m.net.mean)} |`);
}
say("\n## What each assumption is worth\n");
say("1 in 100 float, one at a time, from the table above.\n");
say("| product | as above | cost 4.24% | cost 0 | refused 5% | 2% of trades gap | 45% win rate |");
say("|---|---:|---:|---:|---:|---:|---:|");
for (const p of Object.values(E.PRESETS)) {
  const f = (x) => n(E.mcChains(p, T(Object.assign({ kpol: natural(p) }, x)), 2500, 7).float.p99);
  say(`| ${p.name} | ${f({})} | ${f({ cost: 4.24 })} | ${f({ cost: 0 })} | ${f({ refuse: 5 })} | ${f({ gapChance: 2 })} | ${f({ winRate: 45 })} |`);
}
say("\n## Three accounts\n");
say("400 fleets a row, two trades a day between them. `copied` is every trade to all three.\n");
say("| product | float | shared | split | shared, copied | deadlocked, shared |");
say("|---|---:|---:|---:|---:|---:|");
for (const p of Object.values(E.PRESETS)) for (const float of [3000, 5000, 8000, 12000]) {
  const t = T({ kpol: natural(p) }), list = [1, 2, 3].map(() => ({ p, t }));
  const f = (x) => E.mcFleets(list, Object.assign({}, E.FLEET, { float }, x), 400, 7);
  const a = f({ shared: true });
  say(`| ${p.name} | ${n(float)} | ${a.grad.toFixed(2)} | ${f({ shared: false }).grad.toFixed(2)} | ${f({ shared: true, corr: 1 }).grad.toFixed(2)} | ${(100 * a.deadlock).toFixed(1)}% |`);
}
