/* RUN the dashboard's renderers against real payloads, in node.
 *
 *     node checks/pagerender.js <dashboard.html> <payloads.json>
 *
 * `node --check` proves the file PARSES, and its own comment in controlcheck.py
 * admits that is not a run. The gap is not theoretical: `esc()` looked like a
 * global helper and was a local `const` inside a different renderer, so the
 * hedge table threw ReferenceError on its first row, the panel came up empty,
 * and the cards above it were already painted -- a half-rendered tab that
 * parses perfectly and reports nothing wrong.
 *
 * So: evaluate the page's script against a DOM thin enough to record what was
 * written, call each renderer with a captured payload, and fail on a throw or
 * on a panel that should have content and does not.
 *
 * `payloads.json` maps a URL to what the server answers with, plus an
 * `expect` map of element id -> whether it must end up non-empty.
 */
'use strict';
const fs = require('fs');

const html = fs.readFileSync(process.argv[2], 'utf8');
const spec = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const payloads = spec.payloads || {};
const expect = spec.expect || {};

const src = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)]
  .map(m => m[1]).join('\n;\n');

const written = {};
const ids = new Set([...html.matchAll(/\bid="([\w-]+)"/g)].map(m => m[1]));
const missing = new Set();
const cache = {};

const makeEl = (id) => ({
  id,
  set innerHTML(v) { written[id] = String(v); },
  get innerHTML() { return written[id] || ''; },
  set textContent(v) { written[id] = String(v); },
  get textContent() { return written[id] || ''; },
  style: {},
  classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  dataset: {}, addEventListener() {}, closest: () => null,
  parentElement: null, appendChild() {}, remove() {}, focus() {},
  showModal() {}, close() {}, querySelector: () => null,
  querySelectorAll: () => [],
});

global.document = {
  getElementById(id) {
    if (!ids.has(id)) { missing.add(id); return null; }
    return (cache[id] = cache[id] || makeEl(id));
  },
  querySelectorAll: () => [], querySelector: () => null,
  addEventListener() {}, createElement: () => makeEl('new'),
  body: makeEl('body'), documentElement: makeEl('html'),
};
global.window = {
  addEventListener() {}, location: { search: '', href: '' },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  prompt: () => null, confirm: () => false, alert: () => {},
};
global.prompt = () => null;
global.confirm = () => false;
global.alert = () => {};
global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
global.setInterval = () => 0;
global.setTimeout = () => 0;
global.vegaEmbed = async () => ({});
// `navigator` is a getter-only global on newer node, so it is defined
// rather than assigned.
if (!global.navigator || !global.navigator.clipboard) {
  Object.defineProperty(global, 'navigator', {
    value: { clipboard: { writeText: async () => {} } },
    configurable: true, writable: true });
}

let api;
try {
  // eslint-disable-next-line no-eval
  api = eval(src + `
    ;({ renderHedge, renderFactoryAlerts, renderJourney, renderFactory,
        __setJSON: (f) => { getJSON = f; } })`);
} catch (error) {
  console.log(`FAIL the page script runs | ${error.name}: ${error.message}`);
  process.exit(1);
}

const unanswered = new Set();
api.__setJSON(async (url) => {
  const base = String(url).split('?')[0];
  if (payloads[base]) return payloads[base];
  unanswered.add(base);
  return {};
});

(async () => {
  let failures = 0;
  const run = async (name, fn, ...args) => {
    try {
      await fn(...args);
      console.log(`PASS ${name} runs`);
    } catch (error) {
      failures++;
      console.log(`FAIL ${name} runs | ${error.name}: ${error.message}`);
    }
  };

  await run('renderFactory', api.renderFactory);
  await run('renderJourney', api.renderJourney);
  await run('renderHedge', api.renderHedge);
  const alerts = payloads['/alerts'] || {};
  await run('renderFactoryAlerts', api.renderFactoryAlerts,
            alerts.alerts || alerts || []);

  for (const [id, mustFill] of Object.entries(expect)) {
    const value = written[id];
    const filled = typeof value === 'string' && value.trim().length > 0;
    if (mustFill && !filled) {
      failures++;
      console.log(`FAIL ${id} has content | `
        + (value === undefined ? 'never written' : 'written empty'));
    } else {
      console.log(`PASS ${id} has content`
        + (filled ? ` | ${value.length} chars` : ''));
    }
  }

  /* `DUMP=<id>` prints what a panel actually rendered. "Non-empty" is a weak
     assertion -- a card reading "-undefined" is non-empty -- and this is how
     the markup gets read without a browser. */
  if (process.env.DUMP && written[process.env.DUMP] !== undefined) {
    console.log(`---- ${process.env.DUMP} ----`);
    console.log(written[process.env.DUMP]);
    console.log('---- end ----');
  }

  if (missing.size) {
    failures++;
    console.log(`FAIL every element the script writes exists | `
      + `not in the page: ${[...missing].join(', ')}`);
  } else {
    console.log('PASS every element the script writes exists');
  }
  if (unanswered.size) {
    console.log(`note untested fetches: ${[...unanswered].join(', ')}`);
  }
  process.exit(failures ? 1 : 0);
})();
