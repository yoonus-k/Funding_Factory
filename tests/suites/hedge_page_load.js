// Runs the page's scripts top to bottom against a forgiving fake DOM, so an
// error at load (like a name used before it is defined) is caught.
const fs = require("fs"), vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const make = () => {
  const store = { dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } } };
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(t, k) {
      if (k in store) return store[k];
      if (k === Symbol.toPrimitive) return () => "";
      if (k === Symbol.iterator) return function* () {};
      if (k === "value" || k === "textContent" || k === "innerHTML") return "";
      if (k === "clientWidth" || k === "width" || k === "height") return 800;
      if (k === "length") return 0;
      if (k === "then") return undefined;
      return proxy;
    },
    set(t, k, v) { store[k] = v; return true; },
    apply() { return proxy; },
  });
  return proxy;
};
const el = make();
const document = { getElementById: () => make(), querySelectorAll: () => [], querySelector: () => make(),
  addEventListener() {}, documentElement: make(), body: make(), createElement: () => make() };
const ctx = { document, window: null, console, Math, JSON, Date, Number, String, Array, Object, Map, Set,
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, addEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }), getComputedStyle: () => ({ getPropertyValue: () => "#123456" }),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, innerWidth: 1200, innerHeight: 800, devicePixelRatio: 1,
  Worker: function () { return { postMessage() {}, terminate() {} }; }, Blob: function () {}, URL: { createObjectURL: () => "", revokeObjectURL() {} },
  MutationObserver: function () { return { observe() {} }; }, navigator: {}, location: { hash: "" }, requestAnimationFrame: () => 0, Intl };
ctx.window = ctx; ctx.self = ctx;
vm.createContext(ctx);
const parts = html.split(/<script(?: src="([^"]+)")?>([\s\S]*?)<\/script>/);
for (let i = 1; i < parts.length; i += 3) {
  const src = parts[i] ? fs.readFileSync(require("path").join(require("path").dirname(process.argv[2]), parts[i]), "utf8") : parts[i + 1];
  vm.runInContext(src, ctx, { filename: parts[i] || "inline-" + i });
}
console.log("page loads without errors");
