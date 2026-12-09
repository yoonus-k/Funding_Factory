/* The hedge simulator's engine. No page, no clock, no hidden state.

   ONE ENGINE, ONE MODE. A single lineage is a fleet of one, so "one account"
   and "a fleet" cannot disagree: they are the same function.

   Units: everything on the prop side is PERCENT OF THE ACCOUNT SIZE. K is
   dollars of hedge per 1%.

     K    = ratio x owed / (room x (1 - allowance))
     win  costs  K x (take + cost x stake)
     loss brings K x (stake - cost x stake)

   `allowance` is what K is grossed up by, once per stage (the live ledger's
   measured shortfall). `cost` is what a trade really pays, as a share of its
   STOP, won or lost, because spread and commission are paid on lots. They are
   two numbers: the first is what the hedge expects and the second is what
   happens to it.

   THE MONEY. `bank` is the hedge account, less what was put in it, and
   `cash` is the bankroll. Fees and payouts are bankroll. After a death what
   the lineage's hedge is up is swept back to the bankroll; when a payout
   lands it first refills what that lineage drew. So the float is hedge cover
   and nothing else, and it always returns to its own level.

   `docs/audits/hedge_simulator_audit_2026-12-04.md` is why it is written
   this way; `tests/suites/test_hedge_engine.py` is what holds it. */
(function (root, factory) {
  const E = factory();
  E.source = "(" + factory.toString() + ")";      // for a Worker, from file://
  if (typeof module === "object" && module.exports) module.exports = E;
  else root.HedgeEngine = E;
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";
  const EPS = 1e-9;

  /* ---------- random numbers --------------------------------------------
     Scrambled seeds: neighbouring seeds must give unrelated streams, from
     the FIRST draw. */
  function scramble(a, b, c) {
    let h = 0x9e3779b9;
    for (const v of [a | 0, b | 0, c | 0]) {
      h = Math.imul(h ^ v, 0x85ebca6b);
      h ^= h >>> 13;
      h = Math.imul(h, 0xc2b2ae35);
      h ^= h >>> 16;
    }
    return h >>> 0;
  }
  function rng(a, b, c) {                          // mulberry32
    let s = scramble(a || 0, b || 0, c || 0);
    return () => {
      s = (s + 0x6d2b79f5) | 0;
      let t = Math.imul(s ^ (s >>> 15), 1 | s);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  /* ---------- a product, and how it is traded ---------------------------- */
  const PART = { target: 10, mll: 10, dll: 0, dd: "static", lock: 1, cons: 0,
                 dayCap: 0, minDays: 0, maxDays: 0, maxRisk: 0,
                 risk: 2, rr: 2 };
  /* `cycle` is when the firm lets a payout be asked for; `payLag` is how long
     the money then takes to arrive. Both are the firm's, so both live here. */
  const FUNDED = Object.assign({}, PART, { target: 0, risk: 1, split: 80,
                 minPay: 0, maxPay: 0, buffer: 0, cycle: 0, refund: 0, payLag: 5 });
  const PRODUCT = { name: "New product", size: 100000, fee: 600,
                    activation: 0, monthly: 0,
                    phases: [Object.assign({}, PART)],
                    funded: Object.assign({}, FUNDED) };
  /* `cost` 2.3 is not a guess and not a measurement: it is the cost at which
     the simulated 2-step stages show the 4.24% the live ones did. 4.24% was
     measured over whole stages, chop included, so charging it on every trade
     counts the chop twice. `calibrate` is the sum. */
  const TRADE = { ratio: 1, allowance: 4.24, cost: 2.3, kpol: "stage",
                  grad: "first", targetMode: "track", wd: 4, cushion: 1,
                  tpd: 2, winRate: 0, refuse: 0, gapChance: 0, gapSize: 50,
                  lots: 0, stop: 5, price: 4000, lev: 2000, lotStep: 0.01,
                  dllUse: 98, maxAttempts: 40 };
  const FLEET = { n: 3, float: 8000, floor: 0, tpd: 2, corr: 0,
                  policy: "block", reserve: "trade", maxDays: 2000, seed: 7,
                  shared: true, payouts: "refill",
                  order: "turns", streak: 3, tightAt: 1, overlap: 0, session: 0, whileOpen: "another", fanout: 1, admit: 0, fit: "skip",
                  /* How live trading is planned (contract 4.5.2): `sessions` a day
                     (Asia, NY), `perSession` trades in each, open together on
                     different accounts and instruments. 0 = off, and tpd /
                     session / overlap say it the old way. When on, they are
                     derived: tpd = sessions x perSession, and an account takes
                     at most one trade a session, so `sessions` a day. */
                  sessions: 0, perSession: 1 };
  /* Who gets the next trade. Each one is a rule the live router could run. */
  const ORDERS = ["turns", "closest", "capped", "spread", "least-need",
                  "funded-first", "random", "adaptive"];
  const part = (o) => Object.assign({}, PART, o);
  const firm = (o, phases, funded) => Object.assign({}, PRODUCT, o, {
    phases: phases.map(part), funded: Object.assign({}, FUNDED, funded) });

  /* Rules from the research notes; a firm changes them without telling. */
  const PRESETS = {
    ftmo: firm({ name: "FTMO 1-Step", fee: 527 },
      [{ target: 10, dll: 3, dd: "eod", cons: 50, risk: 2.5, rr: 1.333 }],
      { dll: 3, dd: "eod", cons: 50, risk: 1.5, rr: 1.333, split: 90,
        cycle: 14 }),
    fn1: firm({ name: "FundedNext Stellar 1-Step" },
      [{ target: 10, mll: 6, dll: 3, minDays: 2, risk: 2 }],
      { mll: 6, dll: 3, maxRisk: 3, risk: 1, cycle: 5 }),
    fn2: firm({ name: "FundedNext Stellar 2-Step" },
      [{ target: 8, dll: 5, minDays: 5, risk: 3 },
       { target: 5, dll: 5, minDays: 5, risk: 3 }],
      { dll: 5, maxRisk: 3, risk: 2, cycle: 21 }),
    fp2: firm({ name: "FundingPips 2-Step", fee: 466 },
      [{ target: 6, mll: 6, dll: 3, risk: 2 },
       { target: 6, mll: 6, dll: 3, risk: 2 }],
      { mll: 6, dll: 3, risk: 1.5, cycle: 14 }),
  };

  /* Refuse, never repair: a max loss of 0 read as something else would be an
     answer about another product. Returns a list of {field, why}. */
  function check(p, t, f) {
    const bad = [];
    const num = (v, field, lo, hi, open) => {
      if (typeof v !== "number" || !Number.isFinite(v)) {
        bad.push({ field, why: "is not a number" });
      } else if (v < lo || v > hi || (open && v <= lo)) {
        bad.push({ field, why: "must be " + (open ? "above " : "from ") + lo
                   + " to " + hi });
      }
    };
    if (!p || !Array.isArray(p.phases) || !p.funded) {
      return [{ field: "product", why: "is missing" }];
    }
    num(p.size, "size", 0, 1e8, true);
    for (const k of ["fee", "activation", "monthly"]) num(p[k], k, 0, 1e6);
    if (p.phases.length > 3) bad.push({ field: "phases", why: "up to 3" });
    const all = p.phases.map((x, i) => [x, "phase " + (i + 1)])
      .concat([[p.funded, "funded"]]);
    for (const [x, name] of all) {
      num(x.mll, name + " max loss", 0, 99, true);
      if (name !== "funded") num(x.target, name + " target", 0, 200, true);
      num(x.risk, name + " risk", 0, 99, true);
      num(x.rr, name + " RR", 0, 100, true);
      for (const k of ["dll", "cons", "dayCap", "maxRisk"]) {
        num(x[k], name + " " + k, 0, 100);
      }
      for (const k of ["minDays", "maxDays"]) num(x[k], name + " " + k, 0, 1e5);
      if (!["static", "eod", "close", "intraday"].includes(x.dd)) {
        bad.push({ field: name + " drawdown", why: "is unknown" });
      }
    }
    num(p.funded.split, "split", 0, 100, true);
    for (const k of ["minPay", "maxPay", "buffer", "refund"]) {
      num(p.funded[k], k, 0, 100);
    }
    num(p.funded.cycle, "cycle", 0, 1e4);
    if (p.funded.payLag != null) num(p.funded.payLag, "days to receive a payout", 0, 1000);
    if (t) {
      num(t.ratio, "ratio", 0, 2, true);
      num(t.allowance, "allowance", 0, 50);
      num(t.cost, "cost", 0, 100);
      num(t.tpd, "tpd", 1, 100);
      num(t.winRate, "winRate", 0, 99);
      num(t.refuse, "refuse", 0, 100);
      num(t.gapChance, "gapChance", 0, 100);
      num(t.gapSize, "gapSize", 0, 1000);
      num(t.cushion, "cushion", 0, 100);
      num(t.wd, "wd", 0, 200);
      for (const k of ["stop", "price", "lev", "lotStep"]) num(t[k], k, 0, 1e7, true);
    }
    if (f) {
      num(f.n, "accounts", 1, 30);
      num(f.float, "float", 0, 1e12, true);
      num(f.floor, "floor", 0, 1e12);
      if (f.lag != null) num(f.lag, "lag", 0, 1000);   // only for a product without payLag
      num(f.tpd, "fleet tpd", 1, 100);
      num(f.corr, "corr", 0, 1);
      num(f.maxDays, "maxDays", 1, 1e6);
      if (f.order != null && !ORDERS.includes(f.order)) bad.push({ field: "routing", why: "is unknown" });
      if (f.tightAt != null) num(f.tightAt, "tight below", 0, 20);
      if (f.overlap != null) num(f.overlap, "overlap", 0, 1);
      if (f.session != null) num(f.session, "trades per session", 0, 100);
      if (f.sessions != null) num(f.sessions, "sessions a day", 0, 12);
      if (f.sessions > 0) num(f.perSession, "trades a session", 1, 30);
      if (f.whileOpen != null && !["another", "skip"].includes(f.whileOpen)) bad.push({ field: "while a trade is open", why: "is unknown" });
      if (f.streak != null) num(f.streak, "streak", 1, 1000);
      if (f.fanout != null) num(f.fanout, "copies", 1, 30);
      if (f.fit != null && !["skip", "shrink"].includes(f.fit)) bad.push({ field: "fit", why: "is unknown" });
    }
    return bad;
  }

  /* ---------- arithmetic ------------------------------------------------- */
  const kFor = (t, owed, room) =>
    t.ratio * Math.max(0, owed) / (room * (1 - t.allowance / 100));
  const rateOf = (t) => t.ratio * (1 + t.allowance / 100) / (1 - t.allowance / 100);

  function payoutAt(p, climb) {
    const f = p.funded;
    let pct = Math.max(0, climb - f.buffer);
    if (f.maxPay > 0) pct = Math.min(pct, f.maxPay);
    return pct <= 0 ? 0
      : pct * p.size / 100 * f.split / 100 + p.fee * f.refund / 100;
  }
  function gainPerStrike(x, t, target) {
    let d = x.risk * x.rr * (x.dd === "intraday" || x.dd === "close" ? 1 : t.tpd);
    if (x.cons > 0) d = Math.min(d, target * x.cons / 100);
    return Math.max(d, 1e-6);
  }
  const moves = (x, t) => x.dd !== "static" && t.kpol === "dynamic";
  const lift = (line, top, x) => {
    const n = Math.max(line, top - x.mll);
    return x.lock ? Math.min(n, Math.max(0, line)) : n;
  };
  /* What climbing `target` does to what is owed, win after win, and the odds
     of it with no edge. Static is the one-rung case. */
  function climbTo(p, t, x, target) {
    const rate = rateOf(t);
    const oddsStatic = x.mll / (x.mll + target);
    if (x.dd === "static") {
      return { multiple: 1 + rate * target / x.mll, odds: oddsStatic,
               strikes: 0, last: 1, room: x.mll };
    }
    const d = gainPerStrike(x, t, target);
    let at = 0, line = -x.mll, mult = 1, odds = 1, strikes = 0, last = 1,
        room = x.mll, guard = 0;
    while (target - at > EPS && guard++ < 5000 && mult < 1e9) {
      const step = Math.min(d, target - at);
      room = at - line;
      last = mult;
      mult *= 1 + rate * step / room;
      odds *= room / (room + step);
      at += step;
      line = lift(line, at, x);
      strikes++;
    }
    return { multiple: moves(x, t) ? mult : 1 + rate * target / x.mll,
             odds, strikes: moves(x, t) ? Math.max(0, strikes - 1) : 0,
             last: moves(x, t) ? last : 1, room: moves(x, t) ? room : x.mll };
  }
  /* owed -> {even, climb}: the climb whose FIRST payout returns it all. */
  function payoutFinder(p, t) {
    const f = p.funded;
    const pays = p.size / 100 * f.split / 100;
    const most = f.maxPay > 0 ? f.maxPay + f.buffer : null;
    const floor = Math.max(f.minPay + f.buffer, 0.01);
    const out = (even) => even == null ? { even: null, climb: null }
      : { even, climb: most == null ? even + t.cushion
                                    : Math.min(even + t.cushion, most) };
    if (!moves(f, t)) {
      return (owed) => {
        const edge = pays - rateOf(t) * owed / f.mll;
        if (edge <= 0) return out(null);
        const w = Math.max((owed + f.buffer * pays - p.fee * f.refund / 100)
                           / edge, floor);
        return out(most != null && w > most + EPS ? null : w);
      };
    }
    const ws = [], best = [];
    let top = 0;
    const end = most == null ? 60 : most;
    for (let i = 0; floor + i * 0.02 <= end + EPS; i++) {
      const w = floor + i * 0.02;
      top = Math.max(top, payoutAt(p, w) / climbTo(p, t, f, w).multiple);
      ws.push(w);
      best.push(top);
    }
    return (owed) => {
      let lo = 0, hi = best.length;
      while (lo < hi) {
        const m = (lo + hi) >> 1;
        if (best[m] >= owed) hi = m; else lo = m + 1;
      }
      return out(lo < ws.length ? ws[lo] : null);
    };
  }
  /* The clean run: pass every phase first time and take the first payout. */
  function plan(p, t) {
    let owed = p.fee, spent = 0, odds = 1;
    const rows = [];
    for (const x of p.phases) {
      const c = climbTo(p, t, x, x.target);
      const cost = owed * (c.multiple - 1);
      rows.push({ owed, k: kFor(t, owed, x.mll),
                  kLast: kFor(t, owed * c.last, c.room),
                  cost, odds: c.odds, strikes: c.strikes });
      const d = x.risk * x.rr * t.tpd;
      const day = x.cons > 0 ? Math.min(d, x.target * x.cons / 100) : d;
      const days = Math.max(x.minDays, Math.ceil(x.target / day - EPS));
      spent += cost;
      owed += cost + p.monthly * days / 21;
      odds *= c.odds;
    }
    owed += p.activation;
    const r = payoutFinder(p, t)(owed);
    const pays = p.size / 100 * p.funded.split / 100;
    const costs = rateOf(t) * owed / p.funded.mll;
    const out = { rows, owed, pays, costs, score: costs > 0 ? pays / costs : Infinity,
                  even: r.even, climb: r.climb, float: null, net: null,
                  odds: null, oddsFunded: odds };
    if (r.climb != null) {
      const c = climbTo(p, t, p.funded, r.climb);
      const cost = owed * (c.multiple - 1);
      out.float = spent + cost;
      out.net = payoutAt(p, r.climb) - owed - cost;
      out.odds = odds * c.odds;
    }
    return out;
  }

  /* ---------- one trade -------------------------------------------------- */
  /* A walk with no edge, stopped at -stake or +take. `ran` is how far it went
     the right way before it lost, by the exact law. Under an intraday line
     the stop is wherever the line has followed it to, and the law for that is
     exact as well: free until the line reaches the stop, then an exponential
     in the max loss, then fixed again once the line stops at the start. */
  function walk(rand, x, prop, line, peak, stake, take, boost) {
    const fair = (s, g) => Math.min(0.98, s / (s + g) * boost);
    const back = (s, g) => {
      const u = rand(), r = g / s;
      return s * r * (1 - u) / (1 + u * r);
    };
    if (x.dd !== "intraday") {
      return rand() < fair(stake, take) ? { win: true, moved: take, ran: take }
        : { win: false, moved: -stake, ran: back(stake, take) };
    }
    const bind = x.lock && prop - stake >= -EPS ? Infinity : x.mll - stake;
    if (bind >= take) {
      return rand() < fair(stake, take) ? { win: true, moved: take, ran: take }
        : { win: false, moved: -stake, ran: back(stake, take) };
    }
    if (bind > EPS && rand() >= fair(stake, bind)) {
      return { win: false, moved: -stake, ran: back(stake, bind) };
    }
    const stopAt = x.lock ? x.mll - prop : Infinity;   // the line reaches 0
    const open = Math.max(bind, 0);
    const trail = open - x.mll * Math.log(1 - rand());
    const free = Math.min(take, Math.max(open, stopAt));
    if (trail < free) {
      return { win: false, moved: trail - x.mll, ran: trail };
    }
    if (free >= take - EPS) return { win: true, moved: take, ran: take };
    // The line stands at 0 now, `mll` under the price.
    if (rand() < fair(x.mll, take - free)) {
      return { win: true, moved: take, ran: take };
    }
    return { win: false, moved: -prop, ran: free + back(x.mll, take - free) };
  }

  /* ---------- an account ------------------------------------------------- */
  const here = (A) => A.pi < A.p.phases.length ? A.p.phases[A.pi] : A.p.funded;
  const isFunded = (A) => A.pi >= A.p.phases.length;
  const roomOf = (A) => A.prop - A.line;
  const owedNow = (A) => Math.max(0, A.owed - A.made);
  const goalOf = (A) => {
    const x = here(A);
    return x.cons > 0 ? Math.max(A.target, Math.max(A.best, A.dayPnl) / (x.cons / 100))
      : A.target;
  };

  function note(A, kind, label, extra) {
    if (!A.rec) return;
    const x = here(A);
    A.ev.push({ ...(extra || {}), kind, label, t: A.trades, day: A.F.day, prop: A.prop,
      peak: A.peak, line: A.line, room: roomOf(A), pi: A.pi,
      funded: isFunded(A), target: A.target, attempt: A.attempt, k: A.k,
      owed: owedNow(A), drawn: A.lbal, cash: A.cash,
      cover: owedNow(A) > 0.5
        ? A.k * Math.max(0, roomOf(A)) * (1 - A.t.allowance / 100) / owedNow(A) : null,
      cons: x.cons, days: A.days });
  }
  function openStage(A, owed) {
    const x = here(A);
    A.owed = owed; A.made = 0;
    A.prop = 0; A.peak = 0; A.line = -x.mll;
    A.dayPnl = 0; A.best = 0; A.today = 0;
    A.days = 0; A.tradeDays = 0; A.waiting = null;
    A.staked = 0; A.struck = 0;
    if (isFunded(A)) {
      const r = A.find(owed);
      A.target = A.t.targetMode === "fixed" ? A.t.wd : r.climb;
      if (A.target == null || !(A.target > 0)) {
        if (A.t.grad === "clear" && A.p.funded.maxPay > 0
            && rateOf(A.t) * owed / x.mll < A.p.size / 100 * x.split / 100) {
          A.target = A.p.funded.maxPay + A.p.funded.buffer;
        } else {
          A.target = null;
          return end(A, "stuck", "no payout can win it back");
        }
      }
    } else A.target = x.target;
    A.k = kFor(A.t, owed, x.mll);
    A.tries[A.pi]++;
  }
  function end(A, outcome, why) {
    A.live = false; A.outcome = outcome; A.why = why;
    if (outcome === "graduated") A.gradDay = A.F.day;
    if (outcome !== "graduated") A.hole = Math.max(A.hole, owedNow(A));
    note(A, outcome, why);
  }
  function buy(A) {
    A.attempt++;
    spend(A, A.p.fee);
    A.base = A.p.fee + A.carry;
    A.got = 0;
    A.pi = 0;
    openStage(A, A.base);
    if (A.p.phases.length === 0) { /* instant funded: nothing to pass */ }
    if (A.live) note(A, A.attempt > 1 ? "rebuy" : "open",
      "challenge " + A.attempt + " bought, " + Math.round(A.base) + " to win back");
  }
  function spend(A, amount) { A.cash -= amount; mark(A.F, A, 0); }
  /* The low points, with an open trade's floating loss in them. */
  function mark(F, A, dip) {
    const b = A.bank;
    b.low = Math.min(b.low, b.bal - dip);
    A.low = Math.min(A.low, A.lbal - dip);
    F.cash = F.accts.reduce((s, a) => s + a.cash, 0);
    const all = F.banks.reduce((s, q) => s + q.bal - q.start, 0) + F.cash - dip;
    F.low = Math.min(F.low, all);
    // The day's own low, open trades included: an end-of-day balance hides it.
    const now = F.banks.reduce((s, q) => s + q.bal, 0) - dip;
    F.dayLow = F.dayLow == null ? now : Math.min(F.dayLow, now);
  }
  function hedge(A, amount) {
    A.bank.bal += amount; A.lbal += amount; A.made += amount; A.got += amount;
  }
  function account(F, p, t, i, bank, rec) {
    const A = { F, p, t, i, bank, rec, ev: [], find: payoutFinder(p, t),
      rand: rng(F.seed, i, 1), luck: rng(F.seed, i, 2),
      live: true, outcome: "", why: "", attempt: 0, trades: 0, carry: 0,
      cash: 0, lbal: 0, low: 0, hole: 0, payouts: 0, paid: 0, owing: 0,
      blocked: false, blockedTurns: 0, naked: 0, lotCarry: 0, sample: [],
      shrunk: 0, queued: false, gradDay: null, dllUsed: 0,
      tries: new Array(p.phases.length + 1).fill(0),
      passes: new Array(p.phases.length + 1).fill(0),
      lane: [], got: 0, base: 0, owed: 0, made: 0, pi: 0 };
    return A;
  }

  /* What it would trade now. `stake` 0 means it is done for the day. */
  function nextTrade(A) {
    const x = here(A);
    let stake = Math.min(x.risk, roomOf(A));
    if (x.maxRisk > 0) stake = Math.min(stake, x.maxRisk);
    if (x.dll > 0) {
      const left = (x.dll + A.dayPnl) * A.t.dllUse / 100;
      stake = left < stake * 0.25 ? 0 : Math.min(stake, left);
    }
    let take = Math.min(stake * x.rr, goalOf(A) - A.prop);
    const cap = x.dayCap > 0 ? x.dayCap : x.cons;
    if (cap > 0) take = Math.min(take, A.target * cap / 100 - A.dayPnl);
    if (stake <= EPS || take <= 1e-6) return null;
    return { stake, take };
  }
  /* Lots are whole steps. The remainder is carried to the next trade, as the
     live sizing carries it. */
  function hedgeK(A, stake) {
    const t = A.t;
    if (!t.lots) return { k: A.k, lots: 0 };
    const prop = stake * A.p.size / 100 / (t.stop * 100);
    const want = prop * A.k * 100 / A.p.size + A.lotCarry;
    const lots = Math.floor(want / t.lotStep + 0.5) * t.lotStep;
    A.lotCarry = Math.max(-t.lotStep, Math.min(t.lotStep, want - lots));
    return { k: prop > 0 ? lots / prop * A.p.size / 100 : 0, lots };
  }
  const marginFor = (A, stake) => {
    const t = A.t;                // lots x 100 oz x price / leverage
    return stake * A.k / (t.stop * 100) * 100 * t.price / t.lev;
  };
  /* What the bank must be able to lose on it, and still hold the margin. */
  function needFor(A, tr) {
    const c = A.t.cost / 100;
    const span = A.F.C.reserve === "climb"
      ? Math.max(tr.take, goalOf(A) - A.prop) : tr.take;
    return A.k * (span + c * tr.stake) + (A.t.lots ? marginFor(A, tr.stake) : 0);
  }

  function take(A, tr, unhedged, tick) {
    const x = here(A), t = A.t, c = t.cost / 100;
    const R = tick || { u: A.rand, v: A.luck };
    const missed = unhedged || (t.refuse > 0 && A.luck() < t.refuse / 100);
    if (missed) A.naked++;
    const h = missed ? { k: 0 } : hedgeK(A, tr.stake);
    const boost = t.winRate > 0 ? t.winRate / 100 * (1 + x.rr) : 1;
    const w = walk(R.u, x, A.prop, A.line, A.peak, tr.stake, tr.take, boost);
    const before = A.line, lb0 = A.lbal, p0 = A.prop;
    A.trades++; A.today++; A.staked += tr.stake;
    let gap = 0;
    if (t.gapChance > 0 && A.luck() < t.gapChance / 100) {
      // Past the stop: whichever leg it stops out pays, and the other leg's
      // limit does not give it back.
      gap = -Math.log(1 - A.luck()) * t.gapSize / 100 * tr.stake;
    }
    let dip;
    if (w.win) {
      dip = h.k * (w.moved + gap + c * tr.stake);
      A.prop += w.moved; A.dayPnl += w.moved;
      hedge(A, -h.k * (w.moved + gap + c * tr.stake));
      mark(A.F, A, 0);
    } else {
      dip = h.k * (w.ran + c * tr.stake);
      mark(A.F, A, h.k * (w.ran + c * tr.stake));
      hedge(A, h.k * (-w.moved - c * tr.stake));
      A.prop += w.moved - gap; A.dayPnl += w.moved - gap;
      mark(A.F, A, 0);
    }
    if (x.dll > 0 && A.dayPnl < 0) A.dllUsed = Math.max(A.dllUsed, -A.dayPnl / x.dll);
    if (x.dd === "intraday") {
      const top = Math.max(A.peak, (w.win ? A.prop : A.prop - w.moved + gap + w.ran));
      if (top > A.peak) { A.peak = top; A.line = lift(A.line, top, x); }
    } else if (x.dd === "close") {
      // Trailing on the closed balance: the line stands still while a trade
      // is open and moves when it closes at a new best. K follows it here.
      if (A.prop > A.peak) { A.peak = A.prop; A.line = lift(A.line, A.peak, x); }
    } else if (x.dd === "static") A.peak = Math.max(A.peak, A.prop);
    const gone = A.prop <= A.line + EPS;
    if (!gone) {
      if (t.kpol === "trade") { A.k = kFor(t, owedNow(A), roomOf(A)); A.struck++; }
      else if (moves(x, t) && A.line > before + EPS) {
        A.k = kFor(t, owedNow(A), roomOf(A)); A.struck++;
      }
    }
    note(A, w.win ? "win" : "loss", (w.win ? "win +" : "loss −")
      + Math.abs(w.moved).toFixed(2) + "%" + (missed ? ", unhedged" : "")
      + (gap ? ", gapped" : "")
      + (A.line > before + EPS && moves(x, t) ? ", line moved, K re-struck" : ""),
      { stake: tr.stake, aim: tr.take, pnl: A.prop - p0, hedge: A.lbal - lb0,
        unhedged: !!missed, kUsed: h.k, lineBefore: before });
    if (gone) { die(A, "hit the fail line"); return dip; }
    if (A.prop >= A.target - 1e-6 && A.prop >= goalOf(A) - 1e-6) reach(A);
    return dip;
  }
  /* A settled stage, as the live ledger would measure it. */
  function measure(A) {
    if (A.struck) return;           // one K, or there is no one promise
    const promised = -A.prop * A.k;
    if (Math.abs(promised) < Math.max(25, A.k * here(A).mll * 0.25)) return;
    A.sample.push([(promised - A.made) / Math.abs(promised),
                   A.staked / Math.abs(A.prop)]);
  }
  function bill(A) {
    const m = A.p.monthly * A.days / 21;
    if (m > 0 && !isFunded(A)) { A.base += m; A.owed += m; spend(A, m); }
  }
  function die(A, why) {
    measure(A);
    bill(A);
    A.carry = Math.max(0, A.base - A.got);
    A.hole = Math.max(A.hole, A.carry);
    note(A, "dead", why + ", " + Math.round(A.carry) + " not returned");
    // The hedge's winnings go back, and only what stands above the float's
    // own level: the rest is cover the other lineages are standing on.
    const up = Math.max(0, Math.min(A.lbal, A.bank.bal - A.bank.start));
    A.bank.bal -= up; A.cash += up; A.lbal -= up;
    A.restart = true;             // bought next time it is this one's turn
    A.waiting = null;
    A.today = 0;
    if (A.attempt >= A.t.maxAttempts) {
      A.restart = false;
      end(A, "gave up", A.attempt + " challenges and none graduated");
    }
  }
  function reach(A) {
    const x = here(A);
    const need = Math.max(0, x.minDays - A.tradeDays - 1);
    const until = isFunded(A) ? Math.max(0, x.cycle - A.days - 1) : 0;
    A.waiting = Math.max(need, until);
    A.heldOn = A.F.day;
    if (A.waiting <= 0) passed(A);
    else note(A, "hold", "target made, waiting " + A.waiting + " day(s)");
  }
  function passed(A) {
    const x = here(A), t = A.t;
    A.waiting = null;
    A.passes[A.pi]++;
    measure(A);
    if (!isFunded(A)) {
      bill(A);
      const model = A.k * A.target;
      const owed = moves(x, t) || t.kpol === "trade" ? owedNow(A)
        : A.owed + Math.min(Math.max(model, -A.made), model * 3);
      const done = A.pi + 1 >= A.p.phases.length;
      A.pi++;
      let carry = owed;
      if (done && A.p.activation) {
        A.base += A.p.activation; carry += A.p.activation;
        spend(A, A.p.activation);
      }
      const days = A.F.day;
      openStage(A, carry);
      A.freshDay = days;
      if (A.live) note(A, "pass", (done ? "funded, " : "phase " + A.pi + " passed, ")
        + Math.round(carry) + " to win back");
      return;
    }
    const gross = payoutAt(A.p, A.prop);
    const left = owedNow(A) - gross;
    A.payouts++; A.paid += gross;
    const lag = A.p.funded.payLag != null ? A.p.funded.payLag : A.F.C.lag != null ? A.F.C.lag : 5;
    const q = { day: A.F.day + lag, amount: gross, A };
    if (lag <= 0) land(A.F, q);      // on demand: in the float the same day
    else A.F.pending.push(q);
    if (t.grad === "first" || left <= 0.5) {
      A.owing = Math.max(0, left);
      A.owed = A.owing + A.made;       // what the payout did not cover
      A.k = 0;                         // and the hedge is off
      note(A, "payout", "payout " + Math.round(gross));
      end(A, "graduated", A.owing > 0.5
        ? "first payout, " + Math.round(A.owing) + " still owed"
        : "sunk cleared, hedge off");
      return;
    }
    note(A, "payout", "payout " + Math.round(gross) + ", "
      + Math.round(left) + " still owed");
    A.got += gross;
    openStage(A, left);
    A.freshDay = A.F.day;
  }
  function closeDay(A) {
    if (!A.live || A.restart) return;
    const x = here(A);
    if (A.freshDay === A.F.day && A.today === 0) { A.freshDay = null; return; }
    A.days++;
    if (A.today > 0 || A.waiting != null) A.tradeDays++;
    A.best = Math.max(A.best, A.dayPnl);
    if (x.dd === "eod" && A.prop > A.peak && A.waiting == null) {
      A.peak = A.prop;
      const was = A.line;
      A.line = lift(A.line, A.peak, x);
      if (A.line > was + EPS) {
        if (moves(x, A.t)) { A.k = kFor(A.t, owedNow(A), roomOf(A)); A.struck++; }
        note(A, "line", "end of day, line moved"
          + (moves(x, A.t) ? ", K re-struck" : ""));
      }
    }
    A.dayPnl = 0; A.today = 0;
    if (A.waiting != null) {
      if (A.heldOn === A.F.day) return;     // today is already counted
      A.waiting--;
      if (A.waiting <= 0) passed(A);
      return;
    }
    if (x.maxDays > 0 && A.days >= x.maxDays) die(A, "out of time");
  }

  /* ---------- the fleet -------------------------------------------------- */
  /* C: FLEET fields. `list` is one {p, t} per account, so a fleet may mix
     firms. */
  /* Sessions on: the day is `sessions` sessions of `perSession` signals.
     Every trade of a session closes before the next session opens. */
  function sessionsOf(C) {
    if (!(C.sessions > 0)) return C;
    const k = Math.max(1, Math.floor(C.perSession || 1));
    return Object.assign(C, { tpd: Math.floor(C.sessions) * k, session: k > 1 ? k : 0, overlap: 0, whileOpen: "another" });
  }
  function newFleet(list, C, rec) {
    C = sessionsOf(Object.assign({}, FLEET, C));
    const F = { C, seed: C.seed, day: 1, pending: [], turn: 0, hist: [],
      ev: [], rand: rng(C.seed, 777, 3), low: 0, cash: 0, idle: 0, frozen: 0,
      done: false, ending: "", liquidated: 0, still: 0, rec: !!rec, peakHeld: 0, open: { list: [], busy: new Set(), held: new Map() }, missed: 0,
      pick: rng(C.seed, 778, 4), last: null, run: 0 };
    const n = list.length;
    F.banks = C.shared ? [{ bal: C.float, start: C.float, low: C.float, dead: false }]
      : list.map(() => ({ bal: C.float / n, start: C.float / n,
                          low: C.float / n, dead: false }));
    F.accts = [];
    list.forEach((z, i) => {
      // one position per account: with sessions on, an account trades at
      // most once a session, which is what prices its end-of-day line
      const t = C.sessions > 0 ? Object.assign({}, z.t, { tpd: Math.floor(C.sessions) }) : z.t;
      F.accts.push(account(F, z.p, t, i, C.shared ? F.banks[0] : F.banks[i], rec));
    });
    F.accts.forEach(buy);
    return F;
  }
  const live = (F) => F.accts.filter((a) => a.live);
  function liquidate(F, b, why) {
    if (b.dead) return;
    b.dead = true;
    F.liquidated++;
    F.ev.push({ day: F.day, kind: "liq", label: why });
    for (const A of F.accts) {
      if (A.live && A.bank === b) end(A, "liquidated", why);
    }
  }
  function broke(F) {
    for (const b of F.banks) {
      if (!b.dead && b.bal <= F.C.floor + EPS
          && F.accts.some((a) => a.live && a.bank === b)) {
        liquidate(F, b, "the hedge account reached its floor");
      }
    }
  }
  /* A rebuy is bookkeeping. It happens here, BEFORE the gate, so a fresh
     challenge is checked like any other. */
  function ready(A) {
    A.queued = false;
    if (!A.live || A.waiting != null) return null;
    if (A.restart) {
      if (A.F.C.admit && !admits(A)) { A.queued = true; A.blocked = true; return null; }
      A.restart = false; buy(A); if (!A.live) return null;
    }
    return nextTrade(A);
  }
  /* Buy a new challenge only when the float can carry its first trade on
     top of the next trade of every account already on it. */
  function admits(A) {
    const F = A.F, t = A.t, x = A.p.phases.length ? A.p.phases[0] : A.p.funded;
    let others = 0;
    for (const a of F.accts) {
      if (a === A || a.bank !== A.bank || !a.live || a.restart || a.waiting != null) continue;
      const tr = nextTrade(a);
      if (tr) others += needFor(a, tr);
    }
    const stake = Math.min(x.risk, x.mll);
    const take = Math.min(stake * x.rr, x.target > 0 ? x.target : stake * x.rr);
    const need = kFor(t, A.p.fee + A.carry, x.mll) * (take + t.cost / 100 * stake);
    return A.bank.bal - F.C.floor - others > need;
  }
  /* The trade if it fits, a smaller one if the fleet shrinks to fit, or
     null. */
  function gate(F, A, tr, reserved) {
    const free = A.bank.bal - F.C.floor - (reserved || 0);
    const need = needFor(A, tr);
    if (need < free) return tr;
    if (F.C.fit === "shrink" && free > 0) {
      const f = free / need * 0.999;
      if (f >= 0.25) {
        const s = { stake: tr.stake * f, take: tr.take * f };
        if (needFor(A, s) < free) { A.shrunk++; return s; }
      }
    }
    A.blocked = true; A.blockedTurns++;
    return null;
  }
  /* Trades still to go before this account is done: its own stage, then
     every evaluation after it. A funded account is nearest of all, since its
     payout ends it. */
  function left(A) {
    if (!A.live || A.restart || A.waiting != null) return 1e9;
    const x = here(A), per = Math.max(1e-6, x.risk * x.rr);
    let n = Math.max(0, goalOf(A) - A.prop) / per;
    if (isFunded(A)) return n;
    for (let i = A.pi + 1; i < A.p.phases.length; i++) {
      const y = A.p.phases[i];
      n += y.target / Math.max(1e-6, y.risk * y.rr);
    }
    return 1e4 + n;
  }
  function tight(F) {
    const want = new Map();
    for (const A of F.accts) {
      if (!A.live || A.restart || A.waiting != null) continue;
      const tr = nextTrade(A);
      if (tr) want.set(A.bank, (want.get(A.bank) || 0) + needFor(A, tr));
    }
    for (const [b, w] of want) if (b.bal - F.C.floor < w * F.C.tightAt) return true;
    return false;
  }
  function rank(F) {
    const n = F.accts.length;
    let o = F.C.order || "turns";
    const turns = Array.from({ length: n }, (_, j) => F.accts[(F.turn + j) % n]);
    /* adaptive: turns while the free float is at least `tightAt` times what
       every waiting account's next trade needs, closest to done below that.
       3 measured best on 7 Dec across 45 scenarios (allocator_contract.md 4.5);
       the operator set 1 on 10 Dec, so a real float can leave "closest". Finishing
       a challenge is what brings money back, so a tight float goes to it. */
    if (o === "adaptive") o = tight(F) ? "closest" : "turns";
    if (o === "turns") return turns;
    if (o === "random") {
      const a = turns.slice();
      for (let i = a.length - 1; i > 0; i--) {
        const j = Math.floor(F.pick() * (i + 1));
        [a[i], a[j]] = [a[j], a[i]];
      }
      return a;
    }
    const key = (A) => {
      if (o === "funded-first") return A.live && isFunded(A) ? 0 : 1;
      if (o === "least-need") {
        if (!A.live || A.restart || A.waiting != null) return 1e12;
        const tr = nextTrade(A);
        return tr ? needFor(A, tr) : 1e11;
      }
      const d = left(A);
      return o === "spread" && d < 1e9 ? -d : d;
    };
    const out = turns.map((A, j) => [A, key(A), j])
      .sort((p, q) => p[1] - q[1] || p[2] - q[2]).map((z) => z[0]);
    if (o === "capped" && F.last && F.run >= F.C.streak) {
      out.splice(out.indexOf(F.last), 1);
      out.push(F.last);
    }
    return out;
  }
  /* Close every trade open together. They are resolved one after another,
     and the low the float saw is the sum of their worst points from the
     moment they opened: a bound, since they did not all bottom at once. */
  function settle(F) {
    const list = F.open.list;
    F.open = { list: [], busy: new Set(), held: new Map() };
    if (!list.length) return;
    const start = new Map(F.banks.map((b) => [b, b.bal]));
    const all0 = F.banks.reduce((s, q) => s + q.bal - q.start, 0) + F.cash;
    const dips = new Map();
    for (const [A, tr, bare, tick] of list) {
      const d = take(A, tr, bare, tick) || 0;
      dips.set(A.bank, (dips.get(A.bank) || 0) + d);
    }
    if (list.length < 2) return;
    let sum = 0;
    for (const [b, d] of dips) { b.low = Math.min(b.low, start.get(b) - d); sum += d; }
    F.low = Math.min(F.low, all0 - sum);
    const now = F.banks.reduce((s, q) => s + start.get(q), 0) - sum;
    F.dayLow = F.dayLow == null ? now : Math.min(F.dayLow, now);
  }
  /* A payout arrives: it first refills what its lineage drew from the float. */
  function land(F, q) {
    const A = q.A, back = F.C.payouts === "all" ? q.amount
      : Math.min(q.amount, Math.max(0, -A.lbal));
    if (!A.bank.dead) { A.bank.bal += back; A.lbal += back; A.cash += q.amount - back; }
    else A.cash += q.amount;
    F.ev.push({ day: F.day, kind: "landed", label: Math.round(q.amount) + " landed" });
  }
  function stepDay(F) {
    for (let i = F.pending.length - 1; i >= 0; i--) {
      const q = F.pending[i];
      if (q.day > F.day) continue;
      F.pending.splice(i, 1);
      land(F, q);
    }
    if (!live(F).length) {
      if (!F.pending.length) { F.done = true; F.ending = F.ending || "settled"; }
      snap(F); F.day++;
      return;
    }
    for (const A of F.accts) { A.blocked = false; A.traded = false; A.wasNaked = false; }
    let traded = 0, resting = 0;
    for (let slot = 0; slot < F.C.tpd; slot++) {
      let took = false;
      if (F.C.corr > 0 && F.rand() < F.C.corr) {
        // One trade, every account, open together: each is checked against
        // what the ones beside it have already claimed.
        settle(F);
        const s = scramble(F.seed, F.day, slot + 1);
        const held = new Map(), go = [];
        for (const A of F.accts) {
          const tr = ready(A);
          if (!tr) continue;
          const had = held.get(A.bank) || 0;
          const g = gate(F, A, tr, had);
          if (!g && F.C.policy !== "naked") continue;
          if (g) held.set(A.bank, had + needFor(A, g));
          go.push([A, g || tr, !g]);
        }
        { let hs = 0; for (const v of held.values()) hs += v; F.peakHeld = Math.max(F.peakHeld, hs); }
        for (const [A, tr, bare] of go) {
          take(A, tr, bare, { u: rng(s, 5, 5), v: A.luck });
          A.traded = true; A.wasNaked = bare; traded++; took = true;
        }
      } else {
        // One trade, to the first `fanout` accounts in routing order that
        // can afford it. Copies open together and go the same way.
        // `overlap` is the chance the trades before it are still open: then
        // it is checked against their reservations, goes to an account that
        // holds no position, and their floating losses add up.
        // `session` k: the day's signals come in sessions of k, the k of a
        // session open together (different instruments, independent), and a
        // session's trades have closed before the next session starts.
        const joins = F.C.session > 1 ? slot % F.C.session !== 0
          : slot > 0 && F.C.overlap > 0 && F.rand() < F.C.overlap;
        if (!joins) settle(F);
        if (joins && F.C.whileOpen === "skip") { F.missed++; continue; }
        const want = Math.max(1, Math.floor(F.C.fanout || 1));
        const order = rank(F), go = [], held = F.open.held;
        for (let j = 0; j < order.length && go.length < want; j++) {
          const A = order[j];
          if (F.open.busy.has(A)) continue;
          const tr = ready(A);
          if (!tr) { if (A.live && !A.queued) resting++; continue; }
          const had = held.get(A.bank) || 0;
          const g = gate(F, A, tr, had);
          if (!g && F.C.policy !== "naked") continue;
          if (g) held.set(A.bank, had + needFor(A, g));
          go.push([A, g || tr, !g]);
        }
        if (!go.length && joins && F.open.list.length) F.missed++;
        { let hs = 0; for (const v of held.values()) hs += v; F.peakHeld = Math.max(F.peakHeld, hs); }
        const s = go.length > 1 ? scramble(F.seed, F.day, 1000 + slot) : 0;
        for (const [A, tr, bare] of go) {
          F.open.busy.add(A);
          F.open.list.push([A, tr, bare, go.length > 1 ? { u: rng(s, 5, 5), v: A.luck } : undefined]);
          A.traded = true; A.wasNaked = bare; traded++; took = true;
          F.turn = (A.i + 1) % F.accts.length;
        }
        if (go.length === 1) {
          if (F.last === go[0][0]) F.run++;
          else { F.last = go[0][0]; F.run = 1; }
        } else if (go.length) { F.last = null; F.run = 0; }
        if (!F.C.overlap && !(F.C.session > 1)) settle(F);
      }
      broke(F);
      if (!took && !((F.C.overlap > 0 || F.C.session > 1) && F.open.list.length)) break;
    }
    settle(F);
    broke(F);
    for (const A of F.accts) closeDay(A);
    broke(F);
    if (traded === 0) {
      F.idle++;
      const moving = F.pending.length || F.accts.some((a) => a.live
        && (a.waiting != null || (a.restart && !a.queued)));
      const stuckAll = live(F).length > 0 && live(F).every((a) => a.blocked);
      if (!moving && stuckAll) {
        if (++F.frozen >= 2) {
          F.done = true;
          F.ending = "deadlocked on day " + F.day;
          for (const A of live(F)) { A.outcome = "deadlocked"; A.why = F.ending; A.hole = Math.max(A.hole, owedNow(A)); }
        }
      } else F.frozen = 0;
      if (!moving && !stuckAll && resting && live(F).length) {
        if (++F.still >= 50) { F.done = true; F.ending = "nothing left to trade"; }
      }
    } else { F.frozen = 0; F.still = 0; }
    snap(F);
    F.day++;
  }
  function snap(F) {
    if (!F.rec) return;
    const want = (a) => {
      if (!a.live || a.waiting != null || a.restart) return 0;
      const tr = nextTrade(a);
      return tr ? needFor(a, tr) : 0;
    };
    const bal = F.banks.reduce((s, b) => s + b.bal, 0);
    F.hist.push({ day: F.day, bal, dayLow: Math.min(bal, F.dayLow == null ? bal : F.dayLow),
      low: F.banks.reduce((s, b) => s + b.low, 0), cash: F.cash,
      need: F.accts.reduce((s, a) => s + want(a), 0),
      pending: F.pending.reduce((s, q) => s + q.amount, 0) });
    F.dayLow = null;
    for (const A of F.accts) {
      A.lane.push({ s: !A.live ? A.outcome
        : A.wasNaked ? "naked" : A.traded ? (isFunded(A) ? "funded" : "eval")
        : A.queued ? "queued" : A.blocked ? "blocked" : A.waiting != null ? "hold" : "waiting",
        prop: A.prop, line: A.line, pi: A.pi, target: A.target, owed: owedNow(A), k: A.k,
        need: want(A), free: A.bank.bal - F.C.floor, attempt: A.attempt,
        funded: isFunded(A) });
    }
  }
  /* `watch(F)`, if given, sees the fleet after every day. It must only read. */
  function runFleet(list, C, rec, watch) {
    const F = newFleet(list, C, rec);
    while (!F.done && F.day <= F.C.maxDays) { stepDay(F); if (watch) watch(F); }
    if (!F.ending) {
      F.ending = "out of calendar";
      for (const A of live(F)) { A.outcome = "out of calendar"; A.why = F.ending; }
    }
    const n = F.accts.length;
    const owedIn = F.pending.reduce((s, q) => s + q.amount, 0);
    const gd = F.accts.filter((a) => a.outcome === "graduated").map((a) => a.gradDay);
    return { F, accts: F.accts, hist: F.hist, days: F.day - 1, ending: F.ending,
      graduated: F.accts.filter((a) => a.outcome === "graduated").length,
      liquidated: F.liquidated, deadlocked: /^deadlocked/.test(F.ending), n,
      low: Math.min(...F.banks.map((b) => b.low)),
      drawn: -Math.min(0, F.banks.reduce((s, b) => s + b.low - b.start, 0)),
      capital: -F.low, blocked: F.accts.reduce((s, a) => s + a.blockedTurns, 0),
      naked: F.accts.reduce((s, a) => s + a.naked, 0), missed: F.missed,
      shrunk: F.accts.reduce((s, a) => s + a.shrunk, 0),
      peakHeld: F.peakHeld, dllUsed: Math.max(0, ...F.accts.map((a) => a.dllUsed)),
      firstGrad: gd.length ? Math.min(...gd) : null,
      allGrad: gd.length === n ? Math.max(...gd) : null,
      net: F.banks.reduce((s, b) => s + b.bal - b.start, 0)
        + F.accts.reduce((s, a) => s + a.cash, 0) + owedIn };
  }
  /* One lineage on a float that cannot run out: what it draws is the answer. */
  function runChain(p, t, seed, rec, lag) {
    const r = runFleet([{ p, t }], { float: 1e8, tpd: t.tpd, seed,
      lag: lag == null ? 5 : lag, maxDays: 20000 }, rec);
    const A = r.accts[0];
    return { A, graduated: A.outcome === "graduated", outcome: A.outcome || r.ending,
      attempts: A.attempt, days: r.days, trades: A.trades, float: Math.max(0, -A.low),
      capital: r.capital, net: r.net, hole: A.hole, owing: A.owing,
      payouts: A.payouts, paid: A.paid, tries: A.tries, passes: A.passes,
      sample: A.sample, ev: A.ev };
  }

  /* ---------- many of them ----------------------------------------------- */
  function pct(sorted, q) {                        // nearest rank
    return sorted.length
      ? sorted[Math.max(0, Math.min(sorted.length - 1, Math.ceil(q * sorted.length) - 1))]
      : null;
  }
  const asc = (a) => a.slice().sort((x, y) => x - y);
  const mean = (a) => a.length ? a.reduce((s, v) => s + v, 0) / a.length : null;

  function mcChains(p, t, n, seed, lag, tick, keep) {
    const xs = [], paths = [];
    for (let i = 0; i < n; i++) {
      const r = runChain(p, t, scramble(seed, i, 11), i < (keep || 0), lag);
      if (i < (keep || 0)) paths.push(r.ev.map((e) => e.drawn));
      delete r.A; delete r.ev;
      xs.push(r);
      if (tick && i % 50 === 49) tick((i + 1) / n);
    }
    const won = xs.filter((r) => r.graduated);
    const col = (k, from) => asc((from || xs).map((r) => r[k]));
    const ph = p.phases.length;
    const tries = new Array(ph + 1).fill(0), passes = new Array(ph + 1).fill(0);
    let s1 = 0, s2 = 0, sn = 0;
    for (const r of xs) {
      r.tries.forEach((v, i) => { tries[i] += v; passes[i] += r.passes[i]; });
      for (const [a, b] of r.sample) { s1 += a; s2 += b; sn++; }
    }
    const out = {};
    for (const r of xs) out[r.outcome] = (out[r.outcome] || 0) + 1;
    const fl = col("float"), cp = col("capital"), nt = col("net"), ho = col("hole");
    const bought = xs.reduce((s, r) => s + r.attempts, 0);
    return { n, outcomes: out, graduated: won.length / n, bought,
      attempts: bought / n, attemptsWon: col("attempts", won),
      float: { p50: pct(fl, .5), p95: pct(fl, .95), p99: pct(fl, .99),
               max: fl[fl.length - 1], all: fl },
      capital: { p95: pct(cp, .95), p99: pct(cp, .99) },
      net: { mean: mean(nt), p05: pct(nt, .05), lost: nt.filter((v) => v < -1).length / n },
      hole: { mean: mean(ho), p95: pct(ho, .95) },
      owing: mean(won.map((r) => r.owing)) || 0,
      owingShare: won.length ? won.filter((r) => r.owing > 0.5).length / won.length : 0,
      days: { p50: pct(col("days", won), .5), p90: pct(col("days", won), .9) },
      trades: { p50: pct(col("trades", won), .5), p90: pct(col("trades", won), .9) },
      payouts: xs.reduce((s, r) => s + r.payouts, 0), tries, passes,
      paid: mean(xs.map((r) => r.paid)), fees: mean(xs.map((r) => r.attempts)) * p.fee,
      shortfall: sn ? s1 / sn : null, chop: sn ? s2 / sn : null, paths };
  }
  /* The whole spread of one figure: 21 quantiles, 0% to 100%. */
  function shape(a) {
    const v = asc(a.filter((x) => x != null && Number.isFinite(x)));
    if (!v.length) return null;
    const q = [];
    for (let k = 0; k <= 20; k++) q.push(k === 0 ? v[0] : pct(v, k / 20));
    return { n: v.length, mean: mean(v), q };
  }
  /* A 90% range for a statistic of the fleets, by resampling them. */
  function boot(a, stat, reps, seed) {
    if (a.length < 10) return null;
    const r = rng(seed, 91, 9), out = [];
    for (let b = 0; b < reps; b++) {
      const x = new Array(a.length);
      for (let i = 0; i < a.length; i++) x[i] = a[Math.floor(r() * a.length)];
      const v = stat(x);
      if (v != null && Number.isFinite(v)) out.push(v);
    }
    const v = asc(out);
    return v.length ? [pct(v, 0.05), pct(v, 0.95)] : null;
  }
  const medianOf = (x) => { const v = asc(x.filter((y) => y != null)); return v.length ? pct(v, 0.5) : null; };
  const BANDS = [0.01, 0.1, 0.5, 0.9, 0.99];
  /* `detail`: also keep every fleet's day-by-day path, so the result can say
     how it got there. The draws are the same either way. */
  function mcFleets(list, C, n, seed, tick, detail) {
    const N = list.length, dist = new Array(N + 1).fill(0);
    const dead = new Array(N + 1).fill(0);
    let g = 0, liq = 0, dl = 0, nk = 0, bl = 0, sk = 0, dsum = 0, ms = 0;
    const low = [], days = [], net = [], first = [], all = [];
    const D = detail ? { fleets: [], bal: [], wealth: [], grads: [], room: [], outcomes: {}, stages: new Map(), attempts: [] } : null;
    for (let i = 0; i < n; i++) {
      let b, w, gr, rm, watch;
      if (D) {
        b = []; w = []; gr = []; rm = [];
        watch = (F) => {
          let bal = 0, start = 0, free = 0;
          for (const q of F.banks) { bal += q.bal; start += q.start; free += q.bal - F.C.floor; }
          let cash = 0, done = 0, need = 0;
          for (const A of F.accts) {
            cash += A.cash;
            if (A.outcome === "graduated") done++;
            if (A.live && A.waiting == null && !A.restart) { const tr = nextTrade(A); if (tr) need += needFor(A, tr); }
          }
          b.push(bal); w.push(bal - start + cash); gr.push(done);
          rm.push(need > 0 ? free / need : NaN);
        };
      }
      const r = runFleet(list, Object.assign({}, C, { seed: scramble(seed, i, 12) }), false, watch);
      g += r.graduated; dist[r.graduated]++;
      if (r.liquidated) liq++;
      if (r.deadlocked) { dl++; dead[r.graduated]++; }
      nk += r.naked; bl += r.blocked; sk += r.shrunk; dsum += r.days; ms += r.missed;
      if (r.firstGrad != null) first.push(r.firstGrad);
      if (r.allGrad != null) all.push(r.allGrad);
      low.push(r.drawn); days.push(r.days); net.push(r.net);
      if (D) {
        let last = -1, lo = 0;
        for (let d = 0; d < w.length; d++) { if (w[d] < -0.5) last = d; lo = Math.min(lo, w[d]); }
        // the day the money is back to even and stays there; null if it never is
        const back = r.net < -0.5 ? null : last < 0 ? 1 : last + 1 < w.length ? last + 2 : w.length + 1;
        D.fleets.push({ net: r.net, drawn: r.drawn, days: r.days, all: r.allGrad, grads: r.graduated,
          dead: r.deadlocked ? r.days : null, liq: r.liquidated ? r.days : null, back, hole: -lo,
          held: r.peakHeld, dll: r.dllUsed });
        D.bal.push(b); D.wealth.push(w); D.grads.push(gr); D.room.push(rm);
        for (const A of r.accts) {
          const k = A.outcome || "running";
          D.outcomes[k] = (D.outcomes[k] || 0) + 1;
          D.attempts.push(A.attempt);
          A.tries.forEach((v, j) => {
            const nm = j < A.p.phases.length ? "Phase " + (j + 1) : "Funded";
            const st = D.stages.get(nm) || { tries: 0, passes: 0 };
            st.tries += v; st.passes += A.passes[j]; D.stages.set(nm, st);
          });
        }
      }
      if (tick && i % 20 === 19) tick((i + 1) / n);
    }
    const out = { n, N, float: C.float, grad: g / n, dist, liq: liq / n,
      deadlock: dl / n, dead, naked: nk / n, blocked: bl / n,
      drawn: { p50: pct(asc(low), .5), p99: pct(asc(low), .99) },
      days: pct(asc(days), .5), net: mean(net), shrunk: sk / n, missed: ms / n,
      first: pct(asc(first), .5), all: pct(asc(all), .5),
      allShare: all.length / n,
      perGrad: g ? dsum / g : null };
    if (D) out.detail = summarise(D, N, seed);
    return out;
  }
  function summarise(D, N, seed) {
    const fl = D.fleets, col = (k) => fl.map((f) => f[k]);
    const H = Math.max(1, ...col("days")), G = Math.min(H, 160), grid = [];
    for (let k = 0; k < G; k++) grid.push(G === 1 ? 1 : Math.round(1 + k * (H - 1) / (G - 1)));
    // A fleet that has ended keeps its last value: the money is what it is.
    // `room` is a running fleet's only: an ended one has nothing to trade.
    // `room` swings day to day, so each point takes every day since the one
    // before it; the money is read on the day itself.
    const band = (arr, carry) => grid.map((d, gi) => {
      const v = [], from = carry ? d : (gi ? grid[gi - 1] + 1 : 1);
      for (const a of arr) {
        if (!a.length) continue;
        if (carry) { const x = a[Math.min(d, a.length) - 1]; if (Number.isFinite(x)) v.push(x); continue; }
        for (let t = from; t <= Math.min(d, a.length); t++) { const x = a[t - 1]; if (Number.isFinite(x)) v.push(Math.min(x, 50)); }
      }
      if (!v.length) return null;
      const s = asc(v);
      return BANDS.map((q) => pct(s, q)).concat([mean(s), v.length]);
    });
    // The share of fleet-days, among fleets still trading, on which the free
    // float could not cover every waiting trade. Too few fleets left: no figure.
    const short = grid.map((d, gi) => {
      const from = gi ? grid[gi - 1] + 1 : 1;
      let k = 0, m = 0, alive = 0;
      for (const a of D.room) {
        if (a.length >= d) alive++;
        for (let t = from; t <= Math.min(d, a.length); t++) { const x = a[t - 1]; if (Number.isFinite(x)) { m++; if (x < 1) k++; } }
      }
      return alive >= Math.max(5, fl.length * 0.05) && m ? k / m : null;
    });
    const hist = new Array(12).fill(0);
    for (const a of D.attempts) hist[Math.min(11, Math.max(0, a))]++;
    const perGrad = (x) => { let d = 0, k = 0; for (const f of x) { d += f.days; k += f.grads; } return k ? d / k : null; };
    const backs = col("back"), alls = col("all"), seen = (x) => x.filter((v) => v != null);
    return {
      grid, bal: band(D.bal, true), wealth: band(D.wealth, true), grads: band(D.grads, true), room: band(D.room, false), short,
      deadDays: seen(col("dead")), liqDays: seen(col("liq")),
      net: shape(col("net")), drawn: shape(col("drawn")), all: shape(alls), back: shape(backs),
      hole: shape(col("hole")), held: shape(col("held")),
      lost: fl.filter((f) => f.net < -0.5).length / fl.length,
      backShare: seen(backs).length / fl.length,
      dll: Math.max(0, ...col("dll")),
      outcomes: D.outcomes, accounts: D.attempts.length, attempts: hist,
      stages: [...D.stages].map(([name, st]) => ({ name, tries: st.tries, passes: st.passes }))
        .sort((a, b) => (a.name === "Funded") - (b.name === "Funded") || a.name.localeCompare(b.name)),
      ci: {
        net: boot(col("net"), mean, 200, seed),
        all: boot(seen(alls), medianOf, 200, seed),
        back: boot(seen(backs), medianOf, 200, seed),
        perGrad: boot(fl, perGrad, 200, seed),
      },
    };
  }
  /* The trade cost whose simulated stages show the shortfall the live ones
     measured. The paths do not depend on it, so it is one division. */
  function calibrate(p, t, shortfall, seed) {
    const free = Object.assign({}, t, { kpol: "stage", cost: 0, lots: 0, refuse: 0, gapChance: 0 });
    const m = mcChains(p, free, 400, seed || 7, 0);
    return m.chop ? shortfall / m.chop : null;
  }

  /* ---------- comparing scenarios -------------------------------------- */
  /* A scenario is everything a run reads: `prods`, one {p, t} per distinct
     product; `mix`, which product each account trades, by index; `main`,
     the product the one-lineage figures are for; and `f`, the fleet. Every
     scenario is run on the SAME seeds (common random numbers), so a
     difference between two is the settings, not the luck. */
  function wilson(k, n) {                          // 95% interval of k in n
    if (!n) return [0, 1];
    const z = 1.96, q = k / n, d = 1 + z * z / n;
    const c = (q + z * z / (2 * n)) / d, h = z * Math.sqrt(q * (1 - q) / n + z * z / (4 * n * n)) / d;
    return [Math.max(0, c - h), Math.min(1, c + h)];
  }
  function scenario(sc) {
    const f = sessionsOf(Object.assign({}, FLEET, sc.f));
    const s = f.sessions > 0 ? Math.floor(f.sessions) : 0;
    const prods = sc.prods.map((z) => ({ p: z.p, t: s ? Object.assign({}, z.t, { tpd: s }) : z.t }));
    const mi = prods[sc.main] ? sc.main : 0, main = prods[mi];
    const n = Math.max(1, Math.floor(f.n) || 1);
    const list = Array.from({ length: n }, (_, i) => {
      const j = sc.mix ? sc.mix[i] : null;
      return j != null && prods[j] ? prods[j] : main;
    });
    return { f, main, list, prods };
  }
  function checkScenario(sc) {
    if (!sc || !Array.isArray(sc.prods) || !sc.prods.length || !sc.f) return [{ field: "scenario", why: "is incomplete" }];
    const { f, main, prods } = scenario(sc);
    const bad = check(main.p, main.t, f);
    for (const z of prods) if (z !== main) for (const b of check(z.p, z.t)) bad.push(b);
    return bad;
  }
  /* o: chains (one lineage), fleets (at its own float), search (each float
     tried while looking for the float it needs), seed. */
  function compare(sc, o, tick) {
    o = Object.assign({ chains: 2000, fleets: 600, search: 300, seed: 7 }, o);
    const { f, main, list } = scenario(sc);
    const post = (v) => { if (tick) tick(Math.max(0, Math.min(1, v))); };
    const bad = (m) => Math.min(1, m.deadlock + m.liq);
    const pl = plan(main.p, main.t);
    const mc = mcChains(main.p, main.t, o.chains, o.seed, undefined, (v) => post(0.12 * v));
    const own = mcFleets(list, f, o.fleets, o.seed, (v) => post(0.12 + 0.2 * v), true);
    const free = mcFleets(list, Object.assign({}, f, { float: 1e9 }), o.search, o.seed);
    // Every float tried is kept: they are the deadlock curve.
    const seen = new Map(), BUDGET = 28;
    const at = (x) => {
      x = Math.max(0, Math.round(x / 50) * 50);
      if (!seen.has(x)) {
        seen.set(x, mcFleets(list, Object.assign({}, f, { float: x }), o.search, o.seed));
        post(0.32 + 0.68 * Math.min(1, seen.size / BUDGET));
      }
      return seen.get(x);
    };
    const floor = Math.max(0, f.floor || 0);
    const top = Math.max(floor + 500, Math.ceil((floor + free.drawn.p99 * 1.25) / 50) * 50);
    // The smallest float whose deadlock share is at or under `lim`: a bisection
    // on the same seeds, so the share moves with the float and not with luck.
    const need = (lim, start) => {
      let hi = start || top, k = 0;
      while (bad(at(hi)) > lim && k < 6) { hi *= 2; k++; }
      if (bad(at(hi)) > lim) return null;
      let lo = floor;
      const res = Math.max(50, Math.round(hi / 200 / 50) * 50);
      while (hi - lo > res) {
        const mid = Math.round((lo + hi) / 2 / 50) * 50;
        if (mid <= lo || mid >= hi) break;
        if (bad(at(mid)) <= lim) hi = mid; else lo = mid;
      }
      return hi;
    };
    const n1 = need(0.01), n5 = need(0.05, n1 || top);
    const hiC = Math.max(n1 || 0, top);
    for (let j = 1; j <= 8; j++) at(floor + (hiC - floor) * j / 8);
    const atNeed = n1 == null ? null : at(n1);
    post(1);
    const k = (m) => Math.round(bad(m) * m.n);
    const curve = [...seen.entries()].sort((a, b) => a[0] - b[0]).map(([x, m]) => [x, bad(m), m.n]);
    // How sure the float it needs is: where the curve crosses 1 in 100 give or
    // take its own sampling error at that count of fleets.
    const e1 = 1.96 * Math.sqrt(0.01 * 0.99 / o.search);
    const cross = (lv) => {
      for (let i = curve.length - 1; i >= 0; i--) {
        if (curve[i][1] > lv + 1e-12) {
          if (i === curve.length - 1) return null;
          const [x0, y0] = curve[i], [x1, y1] = curve[i + 1];
          return x0 + (y0 - lv) / Math.max(1e-12, y0 - y1) * (x1 - x0);
        }
      }
      return curve.length ? curve[0][0] : null;
    };
    const n1lo = n1 == null ? null : Math.min(n1, cross(0.01 + e1) ?? n1);
    const n1hi = n1 == null ? null : Math.max(n1, cross(Math.max(0, 0.01 - e1)) ?? n1);
    // Live side: the hedge a trade needs, and how much of it is open at once.
    const ph = main.p.phases.concat([main.p.funded]);
    const kMax = Math.max(...pl.rows.map((r) => Math.max(r.k, r.kLast)), kFor(main.t, pl.owed, main.p.funded.mll));
    const risk = Math.max(...ph.map((x) => x.maxRisk > 0 ? Math.min(x.risk, x.maxRisk) : x.risk));
    const propLots = risk * main.p.size / 100 / (main.t.stop * 100);
    const lots = propLots * kMax * 100 / main.p.size;
    const together = Math.min(list.length, f.session > 1 ? f.session : 1) * Math.max(1, Math.floor(f.fanout || 1));
    const margin = (l) => l * 100 * main.t.price / main.t.lev;
    const D = own.detail;
    const perMonth = (net, float, days) => net == null || !(float > 0) || !(days > 0) ? null : net / (float / 1000) / (days / 30);
    return {
      N: list.length, float: f.float, tpd: f.tpd,
      lineage: { clean: pl.float, score: Number.isFinite(pl.score) ? pl.score : null, payAt: pl.climb,
        f50: mc.float.p50, f95: mc.float.p95, f99: mc.float.p99, attempts: mc.attempts, grad: mc.graduated,
        days: mc.days.p50, net: mc.net.mean, lost: mc.net.lost },
      fleet: { bad: bad(own), ci: wilson(k(own), own.n), grad: own.grad, all: own.all, allShare: own.allShare,
        perGrad: own.perGrad, d50: own.drawn.p50, d99: own.drawn.p99, net: own.net,
        missed: own.missed, naked: own.naked, days: own.days,
        lost: D.lost, back: D.back && D.back.q[10], back90: D.back && D.back.q[18], backShare: D.backShare,
        hole50: D.hole && D.hole.q[10], hole95: D.hole && D.hole.q[19],
        value: perMonth(own.net, f.float, own.days), gradsPerK: f.float > 0 ? own.grad / (f.float / 1000) : null },
      need: { n1, n5, n1lo, n1hi, free50: free.drawn.p50, free99: free.drawn.p99,
        at: atNeed && { bad: bad(atNeed), all: atNeed.all, allShare: atNeed.allShare,
                        perGrad: atNeed.perGrad, net: atNeed.net, days: atNeed.days,
                        value: perMonth(atNeed.net, n1, atNeed.days), gradsPerK: n1 > 0 ? atNeed.grad / (n1 / 1000) : null } },
      live: { kMax, lots, together, peakLots: lots * together, margin: margin(lots * together),
        held: D.held && D.held.q[20], held50: D.held && D.held.q[10], dll: D.dll },
      detail: D,
      curve,
      counts: { chains: o.chains, fleets: o.fleets, search: o.search } };
  }

  /* **THE PARITY PROBE.** The live router (`src/tradesync/live/hedge/
     fleetrules.py`) must order a fleet exactly as `rank` does. This builds
     the smallest fleet `rank`, `tight` and `needFor` read, from plain
     numbers, and returns what they say. It changes nothing the simulator
     does; `tests/suites/test_fleet_parity.py` is its only caller.
     spec: { order, tightAt, streak, floor, bal, cost, last, run,
             accounts: [{ id, pi, phases: [{target, risk, rr}],
                          funded: {risk, rr}, prop, target, k, live }] } */
  function _routeProbe(spec) {
    const C = Object.assign({}, FLEET, { order: spec.order, tightAt: spec.tightAt,
      streak: spec.streak, floor: spec.floor || 0, reserve: "trade" });
    const bank = { bal: spec.bal };
    const accts = spec.accounts.slice().sort((a, b) => a.id - b.id);
    const F = { C, accts: [], turn: 0, last: null, run: spec.run || 0, pick: () => 0.5 };
    accts.forEach((s, i) => {
      const ph = s.phases.map((x) => Object.assign({}, PART, { cons: 0, dll: 0, dayCap: 0, maxRisk: 0 }, x));
      const fu = Object.assign({}, FUNDED, { cons: 0, dll: 0, dayCap: 0, maxRisk: 0 }, s.funded);
      F.accts.push({ F, i, id: s.id, bank, live: s.live !== false, restart: false, waiting: null,
        pi: s.pi, p: { phases: ph, funded: fu }, prop: s.prop, line: -1000, target: s.target,
        best: 0, dayPnl: 0, k: s.k, t: Object.assign({}, TRADE, { cost: spec.cost, lots: 0 }) });
    });
    const li = F.accts.findIndex((a) => a.id === spec.last);
    if (li >= 0) { F.turn = (li + 1) % F.accts.length; F.last = F.accts[li]; }
    const out = rank(F);
    const needs = {};
    for (const A of F.accts) { const tr = nextTrade(A); needs[A.id] = tr ? needFor(A, tr) : null; }
    return { order: out.map((a) => a.id), needs };
  }

  return { PART, FUNDED, PRODUCT, TRADE, FLEET, ORDERS, PRESETS, part, firm, check,
    rng, scramble, kFor, payoutAt, climbTo, payoutFinder, plan, walk, newFleet,
    stepDay, runFleet, runChain, mcChains, mcFleets, calibrate, pct, needFor,
    nextTrade, gainPerStrike, rank, sessionsOf, wilson, scenario, checkScenario, compare,
    _routeProbe };
});
