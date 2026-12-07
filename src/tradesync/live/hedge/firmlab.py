"""Can this firm's product be hedged to graduation, and on what float?

Pure arithmetic over a PROFILE -- a product's published rules plus how it will
be traded. It reads no account and changes nothing but its own saved profiles.

**THE SAME RULE THE LIVE LEDGER SIZES BY**, so a product judged here is judged
by what would really happen (`tests/suites/test_firmlab.py` holds the two
together):

    K      = ratio x owed / (max loss x (1 - f))      frozen for the stage
    pass   costs K x target x (1 + f)                 added to what is owed
    fail   returns K x max loss x (1 - f) = owed      at ratio 1

With g = (1 + f) / (1 - f), and ratio 1, the whole question is one number:

    owed when funded  S = fee x PRODUCT over steps of (1 + g x target / max loss)
    a funded 1% pays  p = size/100 x split
    hedging it costs  c = g x S / funded max loss

    SCORE  Q = p / c  = p x funded max loss / (g x S)

Q <= 1 and no payout can ever win the stake back. The payout that does is
`S / (p - c)`, which fits inside the funded loss limit only once Q is about 2.

**A TRAILING LINE NEEDS K RE-STRUCK EVERY TIME IT MOVES** -- the dynamic K:

    K = owed NOW / (room x (1 - f))        room = balance - line

which is the same rule from where the account stands. At a new peak the room is
the max loss again, so climbing `d` multiplies what is owed by `1 + g x d / room`
and it COMPOUNDS: (1 + g x d / M) ^ (T / d), or e ^ (g x T / M) in many small
steps, against the static 1 + g x T / M. A death at the line still returns
everything. Fewer, bigger winning days cost less. End of day it moves once a
day; on each close (balance trailing) it moves when a trade closes at a new
best, so K is re-struck after that trade, exactly like end of day but once
per winning trade; intraday it moves inside a trade, where nothing can be
re-struck, so a trade that runs far and reverses to the line keeps a piece
of it.

**WHAT IS STILL NOT COVERED**: a daily limit or a time limit kills somewhere
the hedge was not sized for. Those losses are shown before they are paid.
"""

from __future__ import annotations

import bisect
import functools
import json
import math
import random
import time

STATIC, EOD, CLOSE, INTRADAY = "static", "eod", "close", "intraday"
MAX_STEPS = 3
MAX_ATTEMPTS = 25

STEP = {"target": 8.0, "mll": 10.0, "dll": 5.0, "dd": STATIC, "lock": 1,
        "consistency": 0.0, "day_cap": 0.0, "min_days": 0, "max_days": 0,
        "max_risk": 0.0, "risk": 2.0, "rr": 2.0}
FUNDED = {"mll": 10.0, "dll": 5.0, "dd": STATIC, "lock": 1,
          "consistency": 0.0, "day_cap": 0.0, "min_days": 0, "max_risk": 0.0,
          "risk": 1.0, "rr": 2.0,
          "split": 80.0, "min_payout": 0.0, "max_payout": 0.0, "buffer": 0.0,
          "cycle_days": 14, "pay_lag_days": 0.0, "refund": 0.0}
DEFAULT = {
    "name": "New product", "note": "", "size": 100000.0, "fee": 500.0,
    "activation_fee": 0.0, "monthly_fee": 0.0,
    "steps": [dict(STEP), dict(STEP, target=5.0)], "funded": dict(FUNDED),
    "dll_breach": "fail", "hedge_forbidden": 0, "news_restricted": 0,
    "weekend_closed": 0, "copy_forbidden": 0,
    "win_rate": 0.0, "trades_per_day": 2,
    "hedge_ratio": 1.0, "friction": 0.0, "payout_cushion": 1.0,
    "accounts": 1, "float_have": 0.0,
    # **WHAT THE SIMULATOR MODELS AND THIS DID NOT** (v55). How consistency
    # is counted -- the best DAY or the best single TRADE against the total
    # -- and three things that cost the float in the stress test only:
    # a hedge refused (that trade runs naked), a stop that gaps (the prop
    # leg loses past its stop and the mirror pays only to the stop), and how
    # many challenges a chain may buy before it is called stuck.
    "consistency_basis": "day",
    "refuse_pct": 0.0, "gap_chance_pct": 0.0, "gap_size_pct": 50.0,
    "max_attempts": 25,
}

#: Starting points from the research notes. A firm changes its rules without
#: telling anybody, so each one says to check it.
_CHECK = "Template. Check every number against the firm's own site first."
TEMPLATES = [
    dict(DEFAULT, name="FTMO 1-Step", note=_CHECK, fee=527.0,
         steps=[dict(STEP, target=10.0, dll=3.0, dd=EOD, consistency=50.0,
                     risk=2.5, rr=1.333)],
         funded=dict(FUNDED, dll=3.0, dd=EOD, consistency=50.0, risk=1.5,
                     rr=1.333, split=90.0)),
    dict(DEFAULT, name="FundedNext Stellar 1-Step", note=_CHECK, fee=600.0,
         steps=[dict(STEP, target=10.0, mll=6.0, dll=3.0, min_days=2)],
         funded=dict(FUNDED, mll=6.0, dll=3.0, max_risk=3.0, cycle_days=5)),
    dict(DEFAULT, name="FundedNext Stellar 2-Step", note=_CHECK, fee=600.0,
         steps=[dict(STEP, min_days=5, risk=3.0),
                dict(STEP, target=5.0, min_days=5, risk=3.0)],
         funded=dict(FUNDED, max_risk=3.0, risk=2.0, cycle_days=21)),
    dict(DEFAULT, name="FundingPips 2-Step", note=_CHECK, fee=466.0,
         steps=[dict(STEP, target=6.0, mll=6.0, dll=3.0),
                dict(STEP, target=6.0, mll=6.0, dll=3.0)],
         funded=dict(FUNDED, mll=6.0, dll=3.0, risk=1.5)),
]


class BadProfile(ValueError):
    pass


def _num(v, name, lo=0.0, hi=1e9):
    try:
        x = float(v if v not in (None, "") else 0.0)
    except (TypeError, ValueError):
        raise BadProfile(f"{name} is not a number") from None
    if not math.isfinite(x) or x < lo or x > hi:
        raise BadProfile(f"{name} must be between {lo:g} and {hi:g}")
    return x


def clean(body: dict) -> dict:
    """A whole profile out of whatever was sent, or the reason it is not one.

    Refuses rather than repairs: a max loss of 0 quietly read as 10 would be
    an answer about a different product.
    """
    if not isinstance(body, dict):
        raise BadProfile("a profile is required")
    out = {}
    for key, default in DEFAULT.items():
        if key in ("steps", "funded"):
            continue
        v = body.get(key, default)
        if key == "dll_breach":
            out[key] = "pause" if v == "pause" else "fail"
        elif key == "consistency_basis":
            out[key] = "trade" if v == "trade" else "day"
        elif isinstance(default, str):
            out[key] = str(v or "").strip()[:200]
        else:
            out[key] = _num(v, key.replace("_", " "))
    out["name"] = out["name"] or "New product"

    def part(src, default, label, with_target):
        if not isinstance(src, dict):
            raise BadProfile(f"{label} is missing")
        d = {}
        for k, base in default.items():
            v = src.get(k, base)
            if k == "dd":
                if v not in (STATIC, EOD, CLOSE, INTRADAY):
                    raise BadProfile(f"{label}: unknown drawdown type")
                d[k] = v
            else:
                d[k] = _num(v, f"{label}: {k.replace('_', ' ')}")
        if not 0 < d["mll"] < 100:
            raise BadProfile(
                f"{label}: the max loss must be above 0 and under 100")
        if with_target and not 0 < d["target"] < 200:
            raise BadProfile(f"{label}: the target must be above 0")
        if d["risk"] <= 0 or d["rr"] <= 0:
            raise BadProfile(f"{label}: risk and RR must be above 0")
        if d["consistency"] > 100:
            raise BadProfile(f"{label}: consistency is a percent")
        return d

    steps = body.get("steps", DEFAULT["steps"])
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise BadProfile(f"up to {MAX_STEPS} steps")
    out["steps"] = [part(s, STEP, f"step {i + 1}", True)
                    for i, s in enumerate(steps)]
    out["funded"] = part(body.get("funded"), FUNDED, "funded", False)
    if not 0 < out["funded"]["split"] <= 100:
        raise BadProfile("funded: the split must be above 0 and up to 100")
    if out["size"] <= 0:
        raise BadProfile("the account size must be above 0")
    if out["friction"] >= 50:
        raise BadProfile("friction must be under 50")
    if out["hedge_ratio"] <= 0 or out["hedge_ratio"] > 2:
        raise BadProfile("the hedge ratio must be above 0 and up to 2")
    if out["win_rate"] >= 100:
        raise BadProfile("the win rate must be under 100")
    if out["refuse_pct"] >= 100 or out["gap_chance_pct"] >= 100:
        raise BadProfile("refusals and gaps are percentages under 100")
    out["max_attempts"] = max(1.0, min(100.0, round(out["max_attempts"] or 25)))
    out["accounts"] = max(1.0, round(out["accounts"]))
    out["trades_per_day"] = max(1.0, round(out["trades_per_day"]))
    return out


# ---------------------------------------------------------------------------
# The arithmetic
# ---------------------------------------------------------------------------

def k_for(p: dict, owed: float, mll: float) -> float:
    return p["hedge_ratio"] * max(0.0, owed) / (
        mll * (1.0 - p["friction"] / 100))


def _refund(p: dict) -> float:
    return p["fee"] * p["funded"]["refund"] / 100.0


def payout_at(p: dict, climb: float) -> float:
    """Cash from the FIRST payout after climbing `climb` points."""
    f = p["funded"]
    pct = max(0.0, climb - f["buffer"])
    if f["max_payout"] > 0:
        pct = min(pct, f["max_payout"])
    if pct <= 0:
        return 0.0
    return pct * p["size"] / 100.0 * f["split"] / 100.0 + _refund(p)


def _gain(p: dict, part: dict, target: float) -> float:
    """How far one step of a clean climb goes before K can be re-struck: a
    day when the line moves at the end of one, else a trade."""
    d = part["risk"] * part["rr"]
    if part["dd"] not in (INTRADAY, CLOSE):
        d *= p["trades_per_day"]
    if part["consistency"] > 0:
        d = min(d, target * part["consistency"] / 100.0)
    return max(d, 1e-6)


@functools.lru_cache(maxsize=512)
def _ladder(mll: float, lock: bool, d: float, rate: float) -> list[tuple]:
    """(climbed, owed multiple, odds, room) at each re-strike."""
    prop, line, mult, odds = 0.0, -mll, 1.0, 1.0
    out = [(prop, mult, odds, mll)]
    while prop < 200.0 and len(out) < 600 and mult < 1e6:
        room = prop - line
        mult *= 1.0 + rate * d / room
        odds *= room / (room + d)
        prop += d
        line = max(line, min(prop - mll, 0.0) if lock else prop - mll)
        out.append((prop, mult, odds, prop - line))
    return out


def climb_to(p: dict, part: dict, target: float) -> dict:
    """What climbing `target` points does to what is owed, win after win.

    `multiple` of what was owed, the odds of getting there with no edge, the
    room at the last re-strike, and how many times K was re-struck.
    """
    fr = p["friction"] / 100.0
    rate = p["hedge_ratio"] * (1.0 + fr) / (1.0 - fr)
    mll = part["mll"]
    if part["dd"] == STATIC:
        return {"multiple": 1.0 + rate * target / mll,
                "odds": mll / (mll + target), "room": mll, "strikes": 0,
                "last": 1.0}
    d = _gain(p, part, target)
    rungs = _ladder(mll, bool(part["lock"]), d, rate)
    n = min(int(target / d + 1e-9), len(rungs) - 1)
    at, mult, odds, room = rungs[n]
    rest = target - at
    strikes = n
    if rest <= 1e-9 and n:
        # It ends on a rung: the target is the last thing that happened, so
        # the line never moved after it.
        _, last, _, room = rungs[n - 1]
        strikes -= 1
    else:
        last = mult
        mult *= 1.0 + rate * rest / room
        odds *= room / (room + rest)
    return {"multiple": mult, "odds": odds, "room": room,
            "strikes": strikes, "last": last}


def payout_target(p: dict, owed: float, *, cushion: float = 0.0) -> dict:
    """The climb whose first payout returns everything owed.

    What is owed grows with the climb, so this is where the payout catches it.
    `cushion` adds points, as the live target does.
    """
    f = p["funded"]
    pays = p["size"] / 100.0 * f["split"] / 100.0
    costs = k_for(p, owed, f["mll"]) * (1.0 + p["friction"] / 100)
    out = {"pays": pays, "costs": costs, "edge": pays - costs, "climb": None,
           "capped": False}
    floor = max(f["min_payout"] + f["buffer"], 0.01)
    most = f["max_payout"] + f["buffer"] if f["max_payout"] > 0 else None

    if f["dd"] == STATIC:
        if out["edge"] <= 0:
            return out
        climb = max((owed + f["buffer"] * pays - _refund(p)) / out["edge"],
                    floor)
    else:
        def left(w):
            return payout_at(p, w) - owed * climb_to(p, f, w)["multiple"]

        # Not a straight line, and it turns over: the FIRST place it clears.
        step, w = 0.05, floor
        while left(w) < 0:
            w += step
            if w > 60.0 or (most is not None and w > most + step):
                out["capped"] = most is not None
                return out
        lo, hi = max(floor, w - step), w
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (lo, mid) if left(mid) >= 0 else (mid, hi)
        climb = hi
    if most is not None and climb > most + 1e-9:
        # A payout cap: climbing further pays nothing more and still costs.
        out["capped"] = True
        return out
    climb += cushion
    out["climb"] = climb if most is None else min(climb, most)
    return out


def _days(p: dict, part: dict, target: float) -> int:
    """The fewest trading days a clean run takes."""
    day = part["risk"] * part["rr"] * p["trades_per_day"]
    if part["consistency"] > 0:
        day = min(day, target * part["consistency"] / 100.0)
    return max(int(part["min_days"]), math.ceil(target / day - 1e-9))


def _uncovered(p: dict, part: dict, owed: float, k: float,
               run: dict) -> dict:
    """What is NOT returned if this stage dies somewhere else."""
    back = k * (1.0 - p["friction"] / 100)
    trail = 0.0
    if part["dd"] == INTRADAY:
        # The line follows a trade that runs to just under its target and
        # comes back. K moves after a trade and not inside it.
        last = k_for(p, owed * run["last"], run["room"])
        trail = last * min(_gain(p, part, 1e9), run["room"])
    daily = 0.0
    if p["dll_breach"] == "fail" and 0 < part["dll"] < part["mll"]:
        daily = max(0.0, owed - back * part["dll"])
    return {"trailing": trail, "daily": daily}


def plan(p: dict) -> dict:
    """The clean run: pass every step first time, take the first payout.

    **THE RUN THAT NEEDS THE MOST FLOAT ON A STATIC PRODUCT**, near enough:
    every pass is a hedge loss and every death pays the hedge back. Climbs
    that die and passes after a choppy stage go deeper, which is what
    `simulate` is for.
    """
    f = p["funded"]
    fr = p["friction"] / 100.0
    owed, spent, rows, days = p["fee"], 0.0, [], 0
    chance = 1.0

    for i, s in enumerate(p["steps"]):
        k = k_for(p, owed, s["mll"])
        run = climb_to(p, s, s["target"])
        cost = owed * (run["multiple"] - 1.0)
        odds = run["odds"]
        d = _days(p, s, s["target"])
        rows.append({"name": f"Step {i + 1}", "target": s["target"],
                     "mll": s["mll"], "owed_in": owed, "k": k, "cost": cost,
                     "k_last": k_for(p, owed * run["last"], run["room"]),
                     "strikes": run["strikes"], "dd": s["dd"],
                     "fail_returns": k * s["mll"] * (1 - fr),
                     "chance": odds, "days": d,
                     **_uncovered(p, s, owed, k, run)})
        spent += cost
        owed += cost + p["monthly_fee"] * d / 21.0
        chance *= odds
        days += d
    owed += p["activation_fee"]

    even = payout_target(p, owed)
    climb = payout_target(p, owed, cushion=p["payout_cushion"])["climb"]
    k = k_for(p, owed, f["mll"])
    score = even["pays"] / even["costs"] if even["costs"] > 0 else math.inf
    run = climb_to(p, f, climb if climb is not None else f["mll"])
    loose = _uncovered(p, f, owed, k, run)
    out = {
        "rows": rows, "owed": owed, "k_funded": k,
        "k_funded_last": k_for(p, owed * run["last"], run["room"]),
        "funded_strikes": run["strikes"],
        "dynamic": any(x["dd"] != STATIC for x in [*p["steps"], f]),
        "pays": even["pays"], "costs": even["costs"], "score": score,
        "break_even": even["climb"], "climb": climb,
        "possible": climb is not None, "funded_loose": loose,
        "growth": owed / p["fee"] if p["fee"] else None,
        "g": (1.0 + fr) / (1.0 - fr),
        "eval_cost": spent, "chance_funded": chance,
        "funded_cost": None, "payout": None, "funded_chance": None,
        "chance": None, "attempts": None, "float_clean": None,
        "net": None, "days": None,
    }
    if climb is not None:
        cost = owed * (run["multiple"] - 1.0)
        odds = run["odds"]
        out.update(
            funded_cost=cost, payout=payout_at(p, climb), funded_chance=odds,
            chance=chance * odds, attempts=1.0 / (chance * odds),
            float_clean=spent + cost,
            net=payout_at(p, climb) - owed - cost,
            days=days + max(_days(p, f, climb), int(f["cycle_days"])))

    out["warnings"] = warnings(p, out, even)
    out["fixes"] = fixes(p)
    return out


def warnings(p: dict, out: dict, even: dict) -> list[dict]:
    """Every way this product can lose money the hedge does not return."""
    f, owed, climb = p["funded"], out["owed"], out["climb"]
    warn: list[dict] = []

    def say(level, title, why):
        warn.append({"level": level, "title": title, "why": why})

    if p["hedge_forbidden"]:
        say("bad", "The terms forbid hedging on another account",
            "The firm can refuse the payout, and every hedge loss has already "
            "been paid by then. Nothing below makes this safe.")
    if climb is None and not even["capped"]:
        say("bad", "No payout can win it back",
            f"Each 1% pays {even['pays']:,.2f} and hedging it starts at "
            f"{even['costs']:,.2f}. Climbing further does not catch up.")
    elif even["capped"]:
        say("bad", "The payout cap is too low",
            f"The first payout may be at most {f['max_payout']:g}%, which does "
            f"not cover the {owed:,.2f} owed, so it takes more than one "
            f"payout: the factory keeps the hedge on until the losses and "
            f"fees are back, and each payout waits a full cycle.")
    elif climb > f["mll"]:
        say("warn", "The payout is far away",
            f"It needs +{climb:.2f}% on an account that dies at "
            f"-{f['mll']:g}%, so it is more likely to die first.")
    parts = [(f"Step {i + 1}", s, r) for i, (s, r) in
             enumerate(zip(p["steps"], out["rows"], strict=True))]
    parts.append(("Funded", f, out["funded_loose"]))
    for name, part, loose in parts:
        if part["dd"] == INTRADAY:
            say("warn", f"{name}: the line moves inside a trade",
                f"K can only be re-struck after a trade. One that runs far and "
                f"reverses to the line leaves up to {loose['trailing']:,.2f} "
                f"not returned.")
        if part["dll"] > 0 and part["risk"] >= part["dll"]:
            say("bad", f"{name}: one loss breaks the daily limit",
                f"You risk {part['risk']:g}% a trade against a "
                f"{part['dll']:g}% daily limit.")
        elif part["dll"] > 0 and part["risk"] > part["dll"] * 0.8:
            say("warn", f"{name}: risk is close to the daily limit",
                f"{part['risk']:g}% a trade against {part['dll']:g}% a day "
                f"leaves little for slippage.")
        if part["max_risk"] > 0 and part["risk"] > part["max_risk"] + 1e-9:
            say("bad", f"{name}: risk is over the firm's limit",
                f"You risk {part['risk']:g}%, the firm allows "
                f"{part['max_risk']:g}%.")
        if loose["daily"] > 1:
            say("info", f"{name}: never break the daily limit",
                f"Dying at the {part['dll']:g}% daily limit instead of the "
                f"{part['mll']:g}% max loss leaves up to "
                f"{loose['daily']:,.2f} not returned.")
        if part.get("max_days"):
            say("warn", f"{name}: it has a time limit",
                f"{part['max_days']:g} days, then it fails wherever it stands "
                f"and the hedge is not paid for that. 0 means no limit.")
        goal = part.get("target", climb)
        if part["consistency"] > 0 and goal and \
                part["risk"] * part["rr"] > goal * part["consistency"] / 100:
            say("info", f"{name}: take wins early for consistency",
                f"One full win is more than {part['consistency']:g}% of the "
                f"target, so trades must close sooner or the target grows.")
    if out["dynamic"]:
        say("info", "This needs the dynamic K",
            "Every figure here re-strikes K each time the trailing line moves. "
            "The live hedge still freezes K for the stage, so do not run this "
            "product until it does.")
    if len(p["steps"]) > 2:
        say("bad", "The factory runs up to two steps",
            "A three-step product can be judged here but not run yet.")
    if p["hedge_ratio"] < 1:
        say("warn", "The hedge is not full",
            f"A death returns {p['hedge_ratio'] * 100:.0f}% of what is owed.")
    if p["hedge_ratio"] > 1:
        say("bad", "The hedge is more than full",
            "Failing would pay more than was spent.")
    if f["buffer"] > 0:
        say("info", "Part of the profit stays in the account",
            f"{f['buffer']:g}% cannot be withdrawn, and the hedge pays to "
            f"climb it all the same.")
    if p["news_restricted"]:
        say("info", "News trading is restricted",
            "Switch the news guard on for this firm.")
    if p["weekend_closed"]:
        say("info", "No holding over the weekend",
            "Close before Friday's end. A forced close is not at your price.")
    if p["copy_forbidden"]:
        say("warn", "EAs or copy trading are not allowed",
            "The prop side must be traded by hand.")
    if p.get("refuse_pct"):
        say("warn", f"{p['refuse_pct']:g}% of hedges refused",
            "A refused hedge leaves that trade naked: what it loses is not "
            "returned. The stress test charges it; the clean run cannot.")
    if p.get("gap_chance_pct"):
        say("warn", f"{p['gap_chance_pct']:g}% of stops gap",
            f"A loss that runs past its stop costs the prop account about "
            f"{p['gap_size_pct']:g}% of a stop more, and the mirror -- closed at "
            f"the stop -- pays none of it back.")
    if f.get("pay_lag_days"):
        say("info", f"Payouts land {f['pay_lag_days']:g} days after asking",
            "The money is late, not smaller: the days to graduate include it.")
    if p.get("consistency_basis") == "trade" and any(
            x["consistency"] for x in [*p["steps"], f]):
        say("info", "Consistency counts single trades",
            "No one trade may be more than the limit of the total profit, so "
            "one big winner forces more trading before a pass or a payout.")
    return warn


def _works(p: dict) -> bool:
    """Break-even exists and is no further than the account can fall."""
    owed = p["fee"]
    for s in p["steps"]:
        owed = (owed * climb_to(p, s, s["target"])["multiple"]
                + p["monthly_fee"] * _days(p, s, s["target"]) / 21.0)
    t = payout_target(p, owed + p["activation_fee"])
    return t["climb"] is not None and t["climb"] <= p["funded"]["mll"] + 1e-9


def fixes(p: dict) -> dict:
    """One rule at a time: the value at which the product starts to work.

    Works means the break-even payout is no further away than the fail line.
    None means no value of that rule alone is enough.
    """
    def edge(make, lo, hi):
        """The boundary between lo (does not work) and hi (works)."""
        if not _works(make(hi)):
            return None
        for _ in range(40):
            mid = (lo + hi) / 2
            if _works(make(mid)):
                hi = mid
            else:
                lo = mid
        return hi

    def funded(key, v):
        return dict(p, funded=dict(p["funded"], **{key: v}))

    def steps(fn):
        return dict(p, steps=[fn(s) for s in p["steps"]])

    out = {"works": _works(p),
           "max_fee": edge(lambda v: dict(p, fee=v), 100000.0, 0.01),
           "min_funded_mll": edge(lambda v: funded("mll", v), 0.01, 60.0),
           "min_split": edge(lambda v: funded("split", v), 0.01, 100.0),
           "max_target_share": None, "min_step_mll": None}
    if p["steps"]:
        out["max_target_share"] = edge(
            lambda v: steps(lambda s: dict(s, target=s["target"] * v)),
            20.0, 0.0001)
        out["min_step_mll"] = edge(
            lambda v: steps(lambda s: dict(s, mll=v)), 0.01, 60.0)
    return out


# ---------------------------------------------------------------------------
# The stress test
# ---------------------------------------------------------------------------

def _walk(rnd, part, prop, stake, take, boost):
    """(won, moved, ran): a walk with no edge, stopped at -stake or +take, and
    how far it ran the right way before it lost. Exact, and exact under an
    intraday line too: free until the line reaches the stop, then exponential
    in the max loss, then fixed again once the line stops at the start.
    """
    def fair(s, g):
        return min(0.98, s / (s + g) * boost)

    def back(s, g):
        u, r = rnd.random(), g / s
        return s * r * (1 - u) / (1 + u * r)

    mll = part["mll"]
    bind = math.inf
    if part["dd"] == INTRADAY and not (part["lock"] and prop - stake >= -1e-9):
        bind = mll - stake
    if bind >= take:
        if rnd.random() < fair(stake, take):
            return True, take, take
        return False, -stake, back(stake, take)
    if bind > 1e-9 and rnd.random() >= fair(stake, bind):
        return False, -stake, back(stake, bind)
    start = max(bind, 0.0)
    trail = start - mll * math.log(1 - rnd.random())
    free = min(take, max(start, mll - prop if part["lock"] else math.inf))
    if trail < free:
        return False, trail - mll, trail
    if free >= take - 1e-9 or rnd.random() < fair(mll, take - free):
        return True, take, take
    return False, -prop, free + back(mll, take - free)


def _reach(p: dict):
    """owed -> the climb to aim for. The same answer as `payout_target`, off a
    table built once: the stress test asks it thousands of times."""
    f = p["funded"]
    if f["dd"] == STATIC:
        return lambda owed: payout_target(
            p, owed, cushion=p["payout_cushion"])["climb"]
    most = f["max_payout"] + f["buffer"] if f["max_payout"] > 0 else 60.0
    floor = max(f["min_payout"] + f["buffer"], 0.01)
    ws, best, top = [], [], 0.0
    for i in range(max(1, int((most - floor) / 0.02) + 1)):
        w = floor + i * 0.02
        top = max(top, payout_at(p, w) / climb_to(p, f, w)["multiple"])
        ws.append(w)
        best.append(top)

    def find(owed):
        i = bisect.bisect_left(best, owed)
        if i >= len(ws):
            return None
        climb = ws[i] + p["payout_cushion"]
        return min(climb, most) if f["max_payout"] > 0 else climb
    return find


def _chain(p: dict, rnd, reach) -> dict:
    """One chain: challenges bought until one graduates.

    The float is put back to its level after a death, which is the live rule,
    so what it must hold is its worst drawdown on the way -- an open trade's
    floating loss included, because that is what a margin call reads.

    **FRICTION IS CHARGED ON EVERY TRADE, AS A SHARE OF ITS STOP**, won or
    lost: that is what a spread is. The frozen K allows for it once over the
    fall, so a stage that chops pays more than K returns -- which is why a
    static product can still come up short, and why the clean run alone must
    never size a float.
    """
    fr = p["friction"] / 100.0
    per_day = p["trades_per_day"]
    bal = low = cash = cap_low = carry = hole = 0.0
    days = 0

    def done(graduated, stuck, attempts):
        return {"graduated": graduated, "stuck": stuck, "float": -low,
                "capital": -cap_low, "net": cash + bal,
                "attempts": attempts, "days": days, "hole": hole}

    refuse = p.get("refuse_pct", 0.0) / 100.0
    gap_p = p.get("gap_chance_pct", 0.0) / 100.0
    gap_mean = p.get("gap_size_pct", 50.0) / 100.0
    by_trade = p.get("consistency_basis") == "trade"
    tries = int(p.get("max_attempts") or MAX_ATTEMPTS)
    for attempt in range(1, tries + 1):
        cash -= p["fee"]
        cap_low = min(cap_low, cash + bal)
        owed = base = p["fee"] + carry      # base: everything put in
        made = 0.0                          # the hedge, on this attempt
        for part in [*p["steps"], None]:
            funded = part is None
            if funded:
                part = p["funded"]
                cash -= p["activation_fee"]
                owed += p["activation_fee"]
                base += p["activation_fee"]
                target = reach(owed)
                if target is None:
                    # Nothing left to climb for: it cannot be won back.
                    hole = max(hole, owed)
                    return done(False, True, attempt)
            else:
                target = part["target"]
            mll, risk, rr = part["mll"], part["risk"], part["rr"]
            cons = part["consistency"] / 100.0
            k = k_for(p, owed, mll)
            prop = peak = day_pnl = best = stage_made = 0.0
            line = -mll
            stage_days = today = 0
            passed = False

            def follow(top, line=0.0, mll=mll, lock=part["lock"]):
                new = max(line, top - mll)
                return min(new, max(0.0, line)) if lock else new

            def strike(now, room, k):
                # The dynamic K: what is owed now, over the room there is now.
                return k_for(p, now, room) if room > 1e-9 else k

            for _ in range(1000):
                moved_line = line
                goal = max(target, best / cons) if cons else target
                stake = min(risk, prop - line)
                if part["dll"] > 0:
                    # Never past the daily limit, with a little for slippage.
                    left = (part["dll"] + day_pnl) * 0.98
                    stake = 0.0 if left < stake * 0.25 else min(stake, left)
                take = min(stake * rr, goal - prop)
                if cons:
                    # A trade-counted rule caps one trade; a day-counted one,
                    # what is left of the day.
                    take = min(take, target * cons - (0.0 if by_trade
                                                      else day_pnl))
                if part.get("day_cap"):
                    take = min(take, target * part["day_cap"] / 100.0 - day_pnl)
                if stake <= 1e-9 or take <= 1e-6 or today >= per_day:
                    if today == 0:
                        break                   # nothing left it may do
                    if not by_trade:
                        best = max(best, day_pnl)
                    if part["dd"] == EOD and prop > peak:
                        peak = prop
                        line = follow(peak, line)
                        k = strike(owed - stage_made, prop - line, k)
                    day_pnl, today = 0.0, 0
                    stage_days += 1
                    if prop <= line + 1e-9:
                        break
                    if part.get("max_days") and stage_days >= part["max_days"]:
                        break
                    continue
                today += 1
                boost = p["win_rate"] / 100.0 * (1.0 + rr)                     if p["win_rate"] > 0 else 1.0
                won, went, ran = _walk(rnd, part, prop, stake, take, boost)
                # The hedge mirrors the prop leg up to the stop. A gap takes
                # the prop past it and the mirror, closed at the stop, pays
                # nothing for the rest. A refused hedge moves nothing at all.
                hedged = went
                if gap_p and not won and went <= -stake + 1e-9                         and rnd.random() < gap_p:
                    went = -stake * (1.0 - gap_mean * math.log(
                        1.0 - rnd.random()))
                naked = bool(refuse) and rnd.random() < refuse
                was = prop
                prop += went
                day_pnl += went
                if by_trade and won:
                    best = max(best, went)
                moved = 0.0 if naked else -k * (hedged + stake * fr)
                if not won and not naked:
                    dip = bal - k * (ran + stake * fr)
                    low = min(low, dip)
                    cap_low = min(cap_low, cash + dip)
                if part["dd"] == INTRADAY and was + ran > peak:
                    peak = was + ran
                    line = follow(peak, line)
                elif part["dd"] == CLOSE and prop > peak:
                    # The closed balance is a new best: the line follows it
                    # now, while the account is flat.
                    peak = prop
                    line = follow(peak, line)
                bal += moved
                stage_made += moved
                low = min(low, bal)
                cap_low = min(cap_low, cash + bal)
                if prop <= line + 1e-9:
                    break
                if line > moved_line:
                    k = strike(owed - stage_made, prop - line, k)
                if prop >= target - 1e-6 and (
                        not cons or prop >= (best if by_trade else max(best, day_pnl))
                        / cons - 1e-6):
                    passed = True
                    break
            if today:
                stage_days += 1
            if passed:
                stage_days = max(stage_days, int(part["min_days"]))
            days += stage_days
            made += stage_made
            if not funded and p["monthly_fee"]:
                bill = p["monthly_fee"] * stage_days / 21.0
                cash -= bill
                base += bill
                owed += bill
                cap_low = min(cap_low, cash + bal)
            if not passed:
                carry = max(0.0, base - made)
                hole = max(hole, carry)
                if bal > 0:             # back to its level, as it runs live
                    cash += bal
                    bal = 0.0
                break
            if funded:
                days += max(0, int(part["cycle_days"]) - stage_days)
                days += int(part.get("pay_lag_days") or 0)
                cash += payout_at(p, prop)
                return done(True, False, attempt)
            # What the live ledger books for a pass: the larger of the model
            # and what it really cost, and never more than three times it.
            if part["dd"] == STATIC:
                model = k * target
                owed += min(max(model, -stage_made), model * 3.0)
            else:
                owed = max(0.0, owed - stage_made)
    return done(False, False, tries)


def _pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[max(0, min(len(xs) - 1, math.ceil(q * len(xs)) - 1))]


def simulate(p: dict, *, chains: int = 2000, seed: int = 7,
             budget: float = 4.0) -> dict:
    """Many chains, on a seed, so the same product answers the same twice."""
    out = []
    stop = time.monotonic() + budget
    rnd = random.Random(seed)
    reach = _reach(p)
    for _ in range(max(50, min(int(chains), 5000))):
        out.append(_chain(p, rnd, reach))
        if time.monotonic() > stop:
            break
    n = len(out)
    won = [x for x in out if x["graduated"]]
    col = lambda name: [x[name] for x in out]       # noqa: E731
    return {
        "chains": n, "graduated": len(won) / n,
        "stuck": sum(col("stuck")) / n,
        "float_p50": _pct(col("float"), .5),
        "float_p95": _pct(col("float"), .95),
        "float_p99": _pct(col("float"), .99),
        "capital_p95": _pct(col("capital"), .95),
        "capital_p99": _pct(col("capital"), .99),
        "attempts": sum(col("attempts")) / n,
        "days_p50": _pct([x["days"] for x in won], .5),
        "net_mean": sum(col("net")) / n,
        "net_p05": _pct(col("net"), .05),
        "lost": sum(x["net"] < -1 for x in out) / n,
        "hole_p95": _pct(col("hole"), .95),
    }


def needed(p: dict, pl: dict) -> dict:
    """The float a CLEAN run uses: every hedge loss from the first step to the
    first payout, times the accounts. Nothing is added to it -- the operator's
    choice, 4 Dec. What bad runs use is in the stress test beside it.
    """
    each = pl["float_clean"]
    if each is None:
        return {"float": None, "per_account": None, "fees": None,
                "enough": None}
    total = each * p["accounts"]
    return {"per_account": each, "float": total,
            "fees": (p["fee"] + p["activation_fee"]) * p["accounts"],
            "enough": p["float_have"] >= total if p["float_have"] else None}


@functools.lru_cache(maxsize=256)
def _stressed(text: str) -> dict:
    return simulate(json.loads(text))


def verdict(p: dict, pl: dict, sim: dict) -> str:
    """**THE FORMULA CAN SAY YES TO A PRODUCT THAT LOSES MONEY.** It prices
    one clean run; the stress test prices the ones that chop and die, so a
    product is only good when both say so."""
    say = pl["warnings"]
    if pl["possible"]:
        if sim["graduated"] < 0.9 or sim["net_mean"] < 0:
            say.insert(0, {"level": "bad", "title": "It loses money in the stress test",
                "why": f"{sim['graduated'] * 100:.0f}% of chains graduate and the "
                       f"average one ends {sim['net_mean']:+,.0f}, even though "
                       f"the clean run works. Choppy stages cost more than the "
                       f"hedge gets back."})
        elif sim["lost"] > 0.10:
            say.insert(0, {"level": "warn", "title": "Some chains end at a loss",
                "why": f"{sim['lost'] * 100:.0f}% of chains in the stress test "
                       f"end below zero."})
    levels = {w["level"] for w in say}
    if "bad" in levels:
        return "bad"
    if pl["dynamic"]:
        return "dynamic"
    return "warn" if "warn" in levels or (pl["score"] or 0) < 2 else "good"


def judge(body: dict) -> dict:
    try:
        p = clean(body)
    except BadProfile as exc:
        return {"ok": False, "error": str(exc)}
    pl = plan(p)
    # The name and the notes are not the product.
    sim = _stressed(json.dumps({k: v for k, v in p.items()
                                if k not in ("name", "note")}, sort_keys=True))
    pl["verdict"] = verdict(p, pl, sim)
    return _finite({"ok": True, "profile": p, "plan": pl, "sim": sim,
                    "need": needed(p, pl), "firm": firm_row(p)})


def _finite(x):
    """JSON has no infinity, and a score can be one."""
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_finite(v) for v in x]
    if isinstance(x, float):
        return round(x, 6) if math.isfinite(x) else None
    return x


def firm_row(p: dict) -> dict:
    """The factory firm this profile describes, to pre-fill the firm form."""
    s, f = p["steps"], p["funded"]
    first = s[0] if s else f
    limits = [x["dll"] for x in [*s, f] if x["dll"] > 0]
    return {
        "label": p["name"], "eval_fee": p["fee"],
        "eval_start_balance": p["size"],
        "eval_p1_target_pct": first.get("target", 1.0),
        "eval_p2_target_pct": s[1]["target"] if len(s) > 1 else None,
        "eval_fail_pct": first["mll"],
        "eval2_fail_pct": s[1]["mll"] if len(s) > 1 else None,
        "funded_start_balance": p["size"],
        "funded_lock_pct": max(f["min_payout"] + f["buffer"], 1.0),
        "funded_fail_pct": f["mll"], "funded_profit_split_pct": f["split"],
        "daily_loss_pct": min(limits) if limits else None,
        "drawdown_is_trailing": int(any(x["dd"] != STATIC for x in [*s, f])),
        # v55: every rule the live firm row can now hold, per phase.
        "eval1_dd_kind": first["dd"] if s else None,
        "eval2_dd_kind": s[1]["dd"] if len(s) > 1 else None,
        "funded_dd_kind": f["dd"],
        "dd_stops_at_start": int(bool(next((x["lock"] for x in [*s, f]
                                             if x["dd"] != STATIC), 1))),
        "min_trading_days": int(max([x["min_days"] for x in s] or [0])) or None,
        "funded_min_trading_days": int(f["min_days"]) or None,
        "eval_consistency_pct": max([x["consistency"] for x in s] or [0]) or None,
        "funded_consistency_pct": f["consistency"] or None,
        "consistency_basis": p.get("consistency_basis", "day"),
        "eval_max_days": int(max([x["max_days"] for x in s] or [0])) or None,
        "eval_max_risk_pct": max([x["max_risk"] for x in s] or [0]) or None,
        "funded_max_risk_pct": f["max_risk"] or None,
        "day_cap_pct": max([x.get("day_cap", 0) for x in [*s, f]]) or None,
        "payout_cycle_days": int(f["cycle_days"]) or None,
        "payout_lag_days": int(f.get("pay_lag_days") or 0) or None,
        "min_payout_pct": f["min_payout"] or None,
        "max_payout_pct": f["max_payout"] or None,
        "payout_keep_pct": f["buffer"] or None,
        "activation_fee": p["activation_fee"] or None,
        "eval_fee_refundable": int(f["refund"] > 0),
    }


# ---------------------------------------------------------------------------
# Kept profiles
# ---------------------------------------------------------------------------

def listing(conn) -> dict:
    out = []
    for r in conn.execute("SELECT * FROM firm_profile ORDER BY name"):
        try:
            got = judge(json.loads(r["body"]))
        except ValueError:
            got = {"ok": False, "error": "this one cannot be read"}
        out.append({"profile_id": r["profile_id"], "name": r["name"],
                    "updated_at": r["updated_at"], **got})
    return {"profiles": out, "default": DEFAULT, "templates": TEMPLATES}


def save(conn, body: dict, *, now: str) -> dict:
    try:
        p = clean(body.get("profile"))
    except BadProfile as exc:
        return {"ok": False, "error": str(exc)}
    pid = body.get("profile_id")
    if pid:
        n = conn.execute(
            "UPDATE firm_profile SET name=?, body=?, updated_at=? "
            " WHERE profile_id=?",
            (p["name"], json.dumps(p), now, int(pid))).rowcount
        if not n:
            return {"ok": False, "error": "that product is gone"}
    else:
        pid = conn.execute(
            "INSERT INTO firm_profile (name, body, updated_at) VALUES (?,?,?)",
            (p["name"], json.dumps(p), now)).lastrowid
    return {"ok": True, "profile_id": int(pid)}


def delete(conn, profile_id: int) -> dict:
    n = conn.execute("DELETE FROM firm_profile WHERE profile_id=?",
                     (int(profile_id),)).rowcount
    return {"ok": True} if n else {"ok": False,
                                   "error": "that product is gone"}
