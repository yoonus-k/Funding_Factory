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

}
console.log(smoke ? "page loads and its main buttons work" : "page loads without errors");
