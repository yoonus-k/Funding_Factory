// Loads the simulator page on a fake DOM and, with --smoke, presses its main
// buttons: a fleet, a day opened from a square, the accounts curve and the
// routing rules, with workers run in place. A syntax check cannot see a name
// used before it is defined, and that blanks the whole page.
const fs = require("fs"), vm = require("vm"), path = require("path");
const page = process.argv[2], smoke = process.argv.includes("--smoke");
const html = fs.readFileSync(page, "utf8");
const els = new Map();
function make(id) {
  const listeners = {};
  const store = { id, dataset: {}, style: {}, hidden: false, value: "", innerHTML: "", textContent: "",
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    addEventListener: (t, f) => { (listeners[t] = listeners[t] || []).push(f); },
    fire: (t, e) => (listeners[t] || []).forEach((f) => f(e)),
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 900, height: 300, right: 900, bottom: 300 }),
    clientWidth: 900, focus() {}, closest: () => null };
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(t, k) {
      if (k in store) return store[k];
      if (k === Symbol.toPrimitive) return () => "";
      if (k === Symbol.iterator) return function* () {};
      if (k === "length") return 0;
      if (k === "then") return undefined;
      return proxy;
    },
    set(t, k, v) { store[k] = v; return true; },
    apply() { return proxy; },
  });
  return proxy;
}
const byId = (id) => { if (!els.has(id)) els.set(id, make(id)); return els.get(id); };
const document = { getElementById: byId, querySelectorAll: () => [], querySelector: () => make(),
  addEventListener() {}, documentElement: make(), body: make(), createElement: () => make() };
let pending = [];
function Worker(src) {
  const self = this, ctx = { console, Math, JSON, Date, Number, String, Array, Object, Map, Set, Intl,
    postMessage: (d) => pending.push(() => self.onmessage && self.onmessage({ data: d })) };
  ctx.self = ctx; vm.createContext(ctx); vm.runInContext(src, ctx);
  this.postMessage = (a) => ctx.onmessage({ data: a });
  this.terminate = () => {};
}
const ctx = { document, console, Math, JSON, Date, Number, String, Array, Object, Map, Set, Intl,
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, addEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }), getComputedStyle: () => ({ getPropertyValue: () => "#123456" }),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, innerWidth: 1200, innerHeight: 800, devicePixelRatio: 1,
  Worker, Blob: function (parts) { this.text = parts.join(""); }, URL: { createObjectURL: (b) => b.text, revokeObjectURL() {} },
  MutationObserver: function () { return { observe() {} }; }, navigator: {}, location: { hash: "" }, requestAnimationFrame: () => 0 };
ctx.window = ctx; ctx.self = ctx;
vm.createContext(ctx);
const parts = html.split(/<script(?: src="([^"]+)")?>([\s\S]*?)<\/script>/);
for (let i = 1; i < parts.length; i += 3) {
  const src = parts[i] ? fs.readFileSync(path.join(path.dirname(page), parts[i]), "utf8") : parts[i + 1];
  vm.runInContext(src, ctx, { filename: parts[i] || "inline-" + i });
}
const drain = () => { while (pending.length) pending.shift()(); };
if (smoke) {
  const $ = byId, ev = (x, y) => ({ clientX: x, clientY: y, target: { closest: () => null }, preventDefault() {} });
  const must = (id, what) => { const t = String($(id).innerHTML); if (/class="alert"/.test(t)) throw new Error(what + ": " + t.slice(0, 300)); };
  $("fseed").value = "5"; $("bFleet").onclick(); drain();
  $("cLanes").fire("pointermove", ev(300, 20));
  $("cFloat").fire("pointermove", ev(300, 20));
  $("cLanes").fire("click", ev(300, 20));
  if ($("day").hidden !== false) throw new Error("clicking a square opened nothing");
  $("dNext").onclick(); $("dNextA").onclick(); $("dClose").onclick();
  $("cuMax").value = "4"; $("bCurve").onclick(); drain(); must("cuBody", "curve");
  if (!/accounts your/.test(String($("cuBody").innerHTML))) throw new Error("the curve did not paint");
  ["cPer", "cDead", "cDays", "cCurve", "cHeat"].forEach((id) => $(id).fire("pointermove", ev(200, 30)));
  $("fmN").value = "200"; $("bRules").onclick(); drain(); must("ruBody", "rules");
  if (!/Closest to done/.test(String($("ruBody").innerHTML))) throw new Error("the rules did not paint");
  // Compare: the current settings, then a sweep of trades a session, on Quick.
  $("bCmpAdd").onclick();
  if (!/#1/.test(String($("cmpList").innerHTML))) throw new Error("adding a scenario listed nothing");
  $("cmpSweep").hidden = true; $("bCmpSweep").onclick();
  $("sw1").value = "f.perSession"; $("swv1").value = "1, 3"; $("sw2").value = ""; $("swRep").checked = false;
  $("bSwGo").onclick();
  if (/class="alert/.test(String($("swErr").innerHTML))) throw new Error("sweep: " + $("swErr").innerHTML);
  if (!/#3/.test(String($("cmpList").innerHTML))) throw new Error("the sweep made no scenarios");
  $("cmpAcc").value = "test"; $("cmpAcc").onchange();
  $("bCmpRun").onclick(); drain(); must("cmpBody", "compare");
  const cb = String($("cmpBody").innerHTML);
  if (!/Deadlocked or liquidated/.test(cb) || !/Deadlock under 1 in 100/.test(cb)) throw new Error("the comparison did not paint");
  if (!/Not beaten|Beaten/.test(String($("cmpVerdict").innerHTML))) throw new Error("no verdict");
  if (/>not run</.test(String($("cmpList").innerHTML))) throw new Error("a scenario did not run");
  $("tabs").onclick({ target: { closest: () => ({ dataset: { tab: "cmp" } }) } });
  $("cCmpCurve").fire("pointermove", ev(300, 40)); $("cCmpPareto").fire("pointermove", ev(300, 40));
  $("cmpIO").hidden = true; $("bCmpIO").onclick(); $("bCmpImport").onclick();
  if (!/Imported 3/.test(String($("cmpIONote").textContent))) throw new Error("import: " + $("cmpIONote").textContent);
  // every view draws
  const view = (v) => $("cmpViews").onclick({ target: { closest: () => ({ dataset: { v } }) } });
  ["time", "spread", "curve", "rules", "sens", "sum"].forEach(view);
  ["cTimeBal", "cSpNet", "cMap", "cSensN1"].forEach((id) => $(id).fire("pointermove", ev(200, 30)));
  // the studies, at the test accuracy
  $("stBase").value = "0"; $("bSens").onclick(); drain();
  if (!/Sensitivity of/.test(String($("sensHead").textContent))) throw new Error("sensitivity: " + $("sensHead").textContent);
  for (const id of ["cSensN1", "cSensAll", "cSensNet"]) if (!($(id)._rows && $(id)._rows.length >= 5)) throw new Error(id + " drew no bars");
  $("bStress").onclick(); drain();
  if (!/Float that survives every single stress/.test(String($("stressRead").innerHTML))) throw new Error("stress: " + $("stressRead").innerHTML);
  if (!/turns negative at/.test(String($("stressRead").innerHTML))) throw new Error("no break points");
  { // the float for every single stress is the largest single one, never the combined one
    const h = String($("stressRead").innerHTML);
    const a = /every single stress, 1 in 100<\/span><b[^>]*>(\$[\d,]+)/.exec(h), b = /Everything at once<\/span><b[^>]*>(\$[\d,]+)/.exec(h);
    const num = (x) => Number(x.replace(/[^0-9]/g, ""));
    if (!a || !b) throw new Error("the stress summary has no float figures");
    if (num(a[1]) === num(b[1])) throw new Error("the single-stress float is the combined one: " + a[1]);
  }
  $("whyA").value = "0"; $("whyB").value = "1"; $("bWhy").onclick(); drain();
  if (!/A = #1/.test(String($("whyHead").textContent))) throw new Error("why: " + $("whyHead").textContent);
  if (!($("cWhyN1")._rows && $("cWhyN1")._rows.length)) throw new Error("why drew no bars");
  // the edge sweep and the measured-live version join the list and run
  $("bEdge").onclick(); $("bLive").onclick();
  if (!/as measured live/.test(String($("cmpList").innerHTML))) throw new Error("live: " + $("stNote").textContent);
  $("bCmpRun").onclick(); drain();
  if (/>not run<|out of date/.test(String($("cmpList").innerHTML))) throw new Error("the new scenarios did not run");
  view("curve");
  if (!/Win rate/.test(String($("crvNote").textContent)) || !/Shape/.test(String($("crvRead").innerHTML))) throw new Error("curve: " + $("crvNote").textContent);
  $("crvX").value = "40"; $("crvX").oninput(); $("crvY").oninput();
  ["time", "spread", "rules"].forEach(view);

}
console.log(smoke ? "page loads and its main buttons work" : "page loads without errors");
