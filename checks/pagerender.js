/* RUN the dashboard's renderers against real payloads, in node.
 *
 *     node checks/pagerender.js <web/index.html> <payloads.json>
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
const path = require('path');

const html = fs.readFileSync(process.argv[2], 'utf8');
const spec = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const payloads = spec.payloads || {};
const expect = spec.expect || {};

/* **EVERYTHING THE BROWSER WOULD LOAD, RESOLVED FROM THE PAGE ITSELF.**
 * This took the inline <script> bodies and joined them, which was the whole
 * story while the page was one file. It is three now, and the bodies of its
 * `<script src=...>` tags are EMPTY -- so this would have evaluated the
 * pre-paint theme script and nothing else, found no renderers to call, and
 * reported a page that runs.
 *
 * The src attributes are read out of the shell rather than hard-coded here,
 * so adding or reordering a file needs no change in this probe and cannot
 * silently drop one. Local paths only: the vega tags point at a CDN, and
 * those are stubbed further down. */
const WEB = path.dirname(path.resolve(process.argv[2]));
const inline = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)]
  .map(m => m[1]);
const external = [...html.matchAll(/<script[^>]*\bsrc="(\/[^"]+)"/g)]
  .map(m => fs.readFileSync(path.join(WEB, m[1].replace(/^\//, '')), 'utf8'));
const src = [...inline, ...external].join('\n;\n');

const written = {};
/* **THE SHELL'S IDS PLUS THE ONES THE SCRIPT ITSELF WRITES.** `getElementById`
 * below returns null for anything not in here, so this set is what the stub
 * DOM is said to contain. The shell alone is not it: the page builds panels at
 * runtime and then looks their controls up -- `btn-offer-record` is created by
 * a renderer and read back by the handler beside it, and that is correct code.
 *
 * While the page was ONE file this worked by accident, because `html` held the
 * script too and an id sitting inside a template literal was indistinguishable
 * from one in the markup. Splitting the files made the accident visible: the
 * check failed on a page that is fine. Stating the union is the same answer,
 * deliberately -- what it still catches is a `getElementById` for an id that
 * appears NOWHERE, which is the typo this was written for. */
const ids = new Set([...(html + src).matchAll(/\bid="([\w-]+)"/g)]
  .map(m => m[1]));
const missing = new Set();
const cache = {};

/* THE STUB HAS TO SURVIVE A RENDERER, not merely record one.
 *
 * `closest()` returned null, so `renderFleet`'s
 * `tbody.closest('table').querySelectorAll('.firm-col')` -- the line that hides
 * a column carrying no information -- threw TypeError, and the fleet renderer
 * could not be exercised here at all. Nine of the page's thirteen renderers
 * were unreachable for reasons of exactly that shape, which is why only the
 * four factory ones were ever called.
 *
 * So the stub answers every traversal with another stub. It is still thin: it
 * records what was WRITTEN and knows nothing about layout. A renderer that
 * reads back geometry is out of scope here and belongs in a browser. */
const makeEl = (id) => {
  const el = {
    id,
    set innerHTML(v) { written[id] = String(v); },
    get innerHTML() { return written[id] || ''; },
    set textContent(v) { written[id] = String(v); },
    get textContent() { return written[id] || ''; },
    style: {}, value: '', checked: false, disabled: false, hidden: false,
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
    // `renderChannel` asks whether the strip already holds a node before it
    // rebuilds one; a stub without this throws before the panel is written.
    contains: () => false,
    dataset: {}, addEventListener() {}, removeEventListener() {},
    appendChild() {}, removeChild() {}, remove() {}, focus() {}, blur() {},
    setAttribute() {}, removeAttribute() {}, getAttribute: () => null,
    showModal() {}, close() {}, scrollIntoView() {},
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 0, bottom: 0,
                                    width: 0, height: 0 }),
    insertAdjacentHTML() {}, cloneNode: () => makeEl(id),
  };
  // Traversal lands on a stub of its own, under a derived id, so what a
  // renderer writes THROUGH one of these is still recorded and still checked
  // for `undefined` -- it simply is not the id an `expect` entry names.
  el.closest = () => makeEl(id + ':closest');
  el.querySelector = () => makeEl(id + ':q');
  el.querySelectorAll = () => [];
  el.parentElement = null;
  el.firstChild = null;
  el.options = [];
  return el;
};

global.document = {
  createTreeWalker: () => ({ nextNode: () => null, currentNode: null }),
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
// The page reads bare `location.origin` (not `window.location`) when it
// prints the master EA's setup line, so a bare global is needed too.
global.location = { origin: 'https://check.invalid', search: '', href: '' };
global.prompt = () => null;
global.confirm = () => false;
global.alert = () => {};
/* `TRADESYNC_LANG=ar` boots the page in Arabic, which is the only way to reach
 * `applyLang` and the DOM walk behind it from here. Everything else reads a
 * null store, which is a first visit. */
const stored = { tradesync_lang: process.env.TRADESYNC_LANG || null };
global.localStorage = {
  getItem: (k) => (k in stored ? stored[k] : null),
  setItem(k, v) { stored[k] = String(v); }, removeItem(k) { delete stored[k]; },
};

// Enough of a TreeWalker for `translateTree` to run its filter and find
// nothing: the stub DOM holds no text nodes, so this proves the walk is
// reached and does not throw, not that it translates.
global.NodeFilter = { SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2 };

/* The sidebar mirrors the active tab's sub-tabs through a MutationObserver,
 * because the sub-tab is switched from several places and a mirror refreshed
 * from only one of them goes stale. Node has no such global, so the page
 * threw `ReferenceError: MutationObserver is not defined` at boot and BOTH
 * render checks failed -- against a page that is fine in a browser.
 *
 * It never fires, and that is honest rather than lazy: this DOM is static, so
 * a real observer would have nothing to report either. Same bargain as the
 * TreeWalker above -- it proves the wiring is reached and does not throw. */
global.MutationObserver = class {
  constructor(callback) { this.callback = callback; }
  observe() {} disconnect() {} takeRecords() { return []; }
};
/* THE PAGE BOOTS ITSELF: `pollDashboard()` runs at the bottom of the script,
 * so `renderDashboard` is called once during the eval below, before this file
 * calls anything. Answering that with `{}` made the boot throw into stderr on
 * every run -- noise that would hide a real one. It gets the same payloads
 * every other fetch does, which makes the page's own boot path a test too. */
global.fetch = async (url) => {
  const base = String(url).split('?')[0];
  /* THE TRANSLATION DICTIONARY IS A FETCHED FILE, and it sits next to the
   * page rather than behind the API -- so it is served off disk here, not
   * out of `payloads`. Without this every Arabic assertion below would be
   * testing an empty dictionary and passing for the wrong reason. */
  if (/^\/i18n\/[a-z-]+\.json$/.test(base)) {
    const file = path.join(WEB, base.replace(/^\//, ''));
    const body = fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '{}';
    return { ok: true, status: 200, json: async () => JSON.parse(body) };
  }
  return { ok: true, status: 200,
           json: async () => payloads[base] || {} };
};
global.setInterval = () => 0;
global.setTimeout = () => 0;
/* A CHART DRAWN INTO SOMETHING THAT IS NOT DISPLAYED IS NOT DRAWN.
 * Vega-Lite's `width: "container"` measures the parent, and the hedge curve's
 * parent is inside a `<dialog>`: embedding while that dialog is shut produced
 * a canvas of zero width AND marked the spec as already drawn, so opening the
 * dialog skipped the embed and the panel came up blank.
 *
 * Only targets that actually sit inside a `<dialog>` count -- the rotation
 * calendar is a chart in an ordinary panel and embedding that is exactly
 * right. The set is read out of the markup rather than listed here, so a
 * chart moved into a dialog later is covered without anybody remembering. */
const inDialog = new Set();
// `<dialog` must carry attributes to count: the stylesheet's own comment
// says "A native <dialog>: it comes with a backdrop", and a bare tag in
// prose matched, swallowing the header and the calendar with it.
for (const block of html.match(/<dialog\s+[^>]*>[\s\S]*?<\/dialog>/g) || []) {
  for (const m of block.matchAll(/\bid="([\w-]+)"/g)) inDialog.add(m[1]);
}
let embeds = [];
global.vegaEmbed = async (target) => {
  const id = String(target).replace(/^#/, '');
  if (inDialog.has(id)) embeds.push(String(target));
  return {};
};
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
    ;({ AR, t, lang, chartTooltip,
        renderHedge, renderFactoryAlerts, renderJourney, renderFactory,
        renderFleet, renderHistory, renderPipeline, renderOverlap,
        renderNews, renderChannel, renderMoney, renderSafety,
        renderDashboard, renderSignalSource,
        __setJSON: (f) => { getJSON = f; },
        __setFetch: (f) => { api = f; } })`);
} catch (error) {
  console.log(`FAIL the page script runs | ${error.name}: ${error.message}`);
  // The line number is in the stack and nowhere else, and "null.addEventListener"
  // names neither the element nor the call site without it.
  console.log(String(error.stack || '').split('\n').slice(0, 4).join('\n'));
  if (missing.size) console.log(`note ids not in the page: ${[...missing].join(', ')}`);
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

  /* EVERY RENDERER, not the four that happened to be exported.
   *
   * Nine of these had never been executed by anything but a browser. The gap
   * is not theoretical and this file's own history says so: a renderer that
   * throws on its first row leaves a panel empty under cards that already
   * painted, and `node --check` passes on it all day. A renderer whose payload
   * is absent is skipped and SAID so, rather than passing quietly. */
  const alerts = payloads['/alerts'] || {};
  const feed = [
    ['renderFactory', api.renderFactory, []],
    ['renderJourney', api.renderJourney, []],
    ['renderHedge', api.renderHedge, []],
    ['renderFactoryAlerts', api.renderFactoryAlerts, [alerts.alerts || alerts || []]],
    ['renderFleet', api.renderFleet, []],
    ['renderHistory', api.renderHistory, []],
    ['renderPipeline', api.renderPipeline, [true]],
    ['renderOverlap', api.renderOverlap, []],
    ['renderNews', api.renderNews, []],
    ['renderChannel', api.renderChannel, []],
    ['renderMoney', api.renderMoney, []],
    ['renderSafety', api.renderSafety, []],
    ['renderDashboard', api.renderDashboard, [payloads['/dashboard/data']]],
  ];
  for (const [name, fn, args] of feed) {
    if (typeof fn !== 'function') { console.log(`note ${name} is not exported`); continue; }
    if (name === 'renderDashboard' && !payloads['/dashboard/data']) {
      console.log('note renderDashboard skipped -- no /dashboard/data payload');
      continue;
    }
    await run(name, fn, ...args);
  }

  /* THE DICTIONARY, CHECKED AS DATA. English strings are their own keys, so
   * the failure mode is not a missing key -- it is an entry that quietly does
   * nothing (translates to itself), or one left empty, which renders as a
   * blank label rather than as English. Neither is visible by reading it. */
  if (api.AR) {
    const same = Object.entries(api.AR).filter(([k, v]) => k === v);
    const blank = Object.entries(api.AR).filter(([, v]) => !String(v).trim());
    const latin = Object.entries(api.AR).filter(
      ([, v]) => !/[؀-ۿ]/.test(String(v)));
    const n = Object.keys(api.AR).length;
    /* **"0 entries" PASSED, AND THAT IS THE FAILURE THIS GUARDS.** The
     * dictionary is a fetched file now, so every Arabic assertion below it
     * can be satisfied by an empty object -- nothing maps to itself and
     * nothing is blank when there is nothing there. In the Arabic pass an
     * empty dictionary means the file did not load, which is the whole thing
     * breaking silently. In the English pass it is correct: no file is
     * fetched at all. */
    const needDict = process.env.TRADESYNC_LANG === 'ar';
    if (needDict && !n) {
      failures++;
      console.log('FAIL the Arabic dictionary translates something | '
        + 'it is empty -- /i18n/ar.json did not load');
    } else if (same.length || blank.length) {
      failures++;
      console.log('FAIL the Arabic dictionary translates something | '
        + `${same.length} map to themselves, ${blank.length} are empty`);
    } else {
      console.log(`PASS the Arabic dictionary translates something | ${n} entries`);
    }
    // An entry with no Arabic letters at all is almost always a key copied
    // into the value slot. Reported, not failed: a few are legitimately
    // symbols or Latin abbreviations.
    if (latin.length) {
      console.log(`note ${latin.length} entries carry no Arabic letters: `
        + latin.slice(0, 5).map(([k]) => k).join(', '));
    }
    if (process.env.TRADESYNC_LANG === 'ar') {
      /* THE SAMPLE COMES OUT OF THE DICTIONARY, never a literal typed here.
       * This asked for `t('🏭 Factory')` -- a key that stopped existing the
       * day the sidebar split its emoji into its own <span>, so the one check
       * that proves the page boots translated started reporting the PROBE's
       * staleness as a page defect. Any entry answers the actual question,
       * which is whether `applyLang` ran and `t` consults AR at all. */
      const [key, want] = Object.entries(api.AR)[0];
      const got = api.t(key);
      console.log(got === want
        ? `PASS the page boots in Arabic | t(${JSON.stringify(key)}) is translated`
        : (failures++, 'FAIL the page boots in Arabic | t() returned English'));
    }
  }

  if (embeds.length) {
    failures++;
    console.log('FAIL no chart is embedded into a closed dialog | '
      + `vegaEmbed called for ${embeds.join(', ')} with nothing open`);
  } else {
    console.log('PASS no chart is embedded into a closed dialog');
  }

  /* 'NON-EMPTY' IS A WEAK ASSERTION -- a card reading `-undefined` is
   * non-empty, and this file has said so in a comment since the day it was
   * written without ever acting on it. These four strings are what a template
   * literal prints when a field it names is missing, a number is NaN, or an
   * object reached the page instead of one of its fields. None of them is ever
   * a thing a person should read. */
  const JUNK = ['undefined', 'NaN', '[object Object]', 'null%'];
  for (const [id, markup] of Object.entries(written)) {
    const found = JUNK.filter(j => String(markup).includes(j));
    if (!found.length) continue;
    // One line of context, so the fix does not start with a search.
    const where = String(markup);
    const at = where.indexOf(found[0]);
    failures++;
    console.log(`FAIL ${id} renders no placeholder text | ${found.join(', ')}`
      + ` -- "${where.slice(Math.max(0, at - 60), at + 40).replace(/\s+/g, ' ')}"`);
  }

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

  /* A ROW ABOUT A STAGE MUST NOT WEAR THE ACCOUNT'S VERDICT.
     The Hedge tab's "what it carried" table drew `close_reason || outcome`,
     and `close_reason` belongs to the ACCOUNT -- so every stage of a lineage
     that ended blown was labelled BLOWN, including the ones that PASSED.
     Account 16 cleared eval1 at 110,188 and then blew eval2, and the table
     said BLOWN twice. The payload was right the whole time, which is why
     nothing server-side could catch it; this reads the pill that was drawn
     and compares it with the row it was drawn from. */
  const carried = written['hedge-attempts'];
  const stages = (payloads['/factory/hedge'] || {}).attempts || [];
  if (typeof carried === 'string' && stages.length) {
    const pills = [...carried.matchAll(/<span class="pill [a-z]+">([A-Z ]+)</g)]
      .map(m => m[1].trim());
    const wrong = [];
    stages.forEach((row, i) => {
      const want = String(row.outcome || '').toUpperCase();
      if (want && pills[i] && pills[i] !== want
          && !(want === 'PAID_OUT' && pills[i] === 'PAID OUT')) {
        wrong.push(`#${row.account_id} ${row.stage}: drew ${pills[i]},`
          + ` the stage says ${want}`);
      }
    });
    if (wrong.length) {
      failures++;
      console.log(`FAIL every stage row wears its OWN outcome | `
        + wrong.join(' · '));
    } else {
      console.log(`PASS every stage row wears its OWN outcome`
        + ` | ${pills.length} row(s)`);
    }
  }

  /* THE TOOLTIP HAS TO BE A CHILD OF THE DIALOG THAT OWNS THE CHART.
     A modal <dialog> renders in the browser's TOP LAYER, above every
     stacking context in the document. vega-tooltip appends its element to
     <body>, so hovering a point on the hedge curve drew the tooltip BEHIND
     the backdrop -- greyed out, off to the side of the dialog, nowhere near
     the cursor -- and no z-index could have lifted it.

     Run here rather than read out of the source, because "it is in the
     dialog" and "it stays on screen" are both things the function DOES. The
     second one is the easier to get wrong: a point near the right-hand edge
     has to flip the box to the left of the cursor. */
  if (typeof api.chartTooltip === 'function') {
    const made = [];
    const dialog = {
      kids: [],
      querySelector: () => dialog.kids[0] || null,
      appendChild(el) { dialog.kids.push(el); },
    };
    const host = { closest: (sel) => (sel === 'dialog' ? dialog : null) };
    // <body> records too, so "it went to the wrong parent" is reported as
    // that and not as a TypeError about an element nobody created.
    const body = {
      kids: [],
      querySelector: () => body.kids[0] || null,
      appendChild(el) { body.kids.push(el); },
    };
    const realQuery = document.querySelector;
    const realCreate = document.createElement;
    const realBody = document.body;
    document.body = body;
    document.querySelector = () => host;
    document.createElement = () => {
      const el = { className: '', style: {}, innerHTML: '',
                   getBoundingClientRect: () => ({ width: 220, height: 90 }) };
      made.push(el);
      return el;
    };
    window.innerWidth = 1200;
    window.innerHeight = 800;
    try {
      const tip = api.chartTooltip('#hedge-curve');
      // Hovered hard against the bottom-right corner, which is the case the
      // default handler got wrong.
      tip(null, { clientX: 1180, clientY: 770 }, null,
          { balance: '2,997.55', 'capital in': '3,000.00' });
      const el = made[0] || {};
      el.style = el.style || {};
      const left = parseFloat(el.style.left), top = parseFloat(el.style.top);
      const held = [
        [dialog.kids.length === 1 && dialog.kids[0] === el,
         `it is parented to the dialog, not to <body> (dialog got `
         + `${dialog.kids.length}, body got ${body.kids.length})`],
        [el.style.display === 'block', 'it is shown'],
        [el.innerHTML.includes('2,997.55')
         && el.innerHTML.includes('capital in'),
         'it carries what the point said'],
        [left >= 0 && left + 220 <= 1200,
         `it stays inside the window horizontally (left ${left})`],
        [top >= 0 && top + 90 <= 800,
         `it stays inside the window vertically (top ${top})`],
      ];
      // And it goes away again. Vega calls the handler with a null value on
      // the way out; a tooltip that only ever appears is worse than none.
      tip(null, { clientX: 100, clientY: 100 }, null, null);
      held.push([el.style.display === 'none', 'and it hides on the way out']);
      const bad = held.filter(([ok]) => !ok).map(([, why]) => why);
      if (bad.length) {
        failures++;
        console.log('FAIL the chart tooltip lands inside the dialog | '
          + 'not true: ' + bad.join(' · '));
      } else {
        console.log('PASS the chart tooltip lands inside the dialog'
          + ` | at ${left},${top} from a corner hover`);
      }
    } catch (error) {
      failures++;
      console.log('FAIL the chart tooltip lands inside the dialog | '
        + `${error.name}: ${error.message}`);
    } finally {
      document.querySelector = realQuery;
      document.createElement = realCreate;
      document.body = realBody;
    }
  } else {
    failures++;
    console.log('FAIL the chart tooltip lands inside the dialog | '
      + 'chartTooltip is not defined, so the charts are back on '
      + "vega-tooltip's own element in <body>");
  }

  /* ...AND EVERY CHART ASKS FOR IT. One embed left on the default handler is
     one chart whose tooltip is still in <body>. */
  {
    const calls = [...html.matchAll(/vegaEmbed\(([\s\S]*?)\}\);/g)];
    const plain = calls.filter(m => !m[1].includes('tooltip:'));
    if (plain.length) {
      failures++;
      console.log('FAIL every chart uses that tooltip | '
        + `${plain.length} vegaEmbed call(s) take the default handler`);
    } else {
      console.log(`PASS every chart uses that tooltip | ${calls.length} embed(s)`);
    }
  }

  /* THE FLAT STAGE TABLE IS IN THE ORDER THINGS HAPPENED.
     `attempts` arrives newest account first with each one's stages in `seq`
     order, so flattening them gave account-descending with chronology only
     INSIDE each account -- and attempts overlap in time. The `ended` column
     read 16:36, 17:08, 15:39, 20 Oct, 21 Oct, 19 Oct, which is not an order.
     This reads the timestamps out of the drawn rows. */
  {
    const flat = written['journey-stages'];
    if (typeof flat === 'string' && flat.includes('<tr>')) {
      // The `ended` cell is the last one in each row.
      const when = [...flat.matchAll(/<td class="hint">([^<]*)<\/td>/g)]
        .map(m => m[1].trim());
      const real = when.filter(w => w && w !== 'running');
      const sorted = [...real].sort().reverse();
      // Dates are rendered for people, so they are compared as drawn: the
      // test is that the order does not CHANGE when sorted, whatever the
      // format. A running stage carries no end time and belongs at the top.
      const topIsLive = when.length === 0 || when[0] === 'running'
        || real[0] === sorted[0];
      const ordered = real.every((w, i) => w === real[i]) &&
        real.join('|') === real.slice().sort((a, b) => (
          a < b ? 1 : a > b ? -1 : 0)).join('|');
      if (!ordered || !topIsLive) {
        failures++;
        console.log('FAIL every stage is listed in the order it happened | '
          + when.slice(0, 6).join(' -> '));
      } else {
        console.log('PASS every stage is listed in the order it happened'
          + ` | ${when.length} row(s), newest first`);
      }
    }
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
