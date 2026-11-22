#!/usr/bin/env python
"""onboard.py -- stand this system up on YOUR box, from a clone and nothing else.

    python onboard.py              the interview, then the stages
    python onboard.py --doctor     report every stage, change nothing
    python onboard.py --dry-run    print the plan, change nothing
    python onboard.py --resume     carry on from the last completed stage
    python onboard.py --stage 4    one stage

**IT RUNS ON YOUR PC AND DRIVES YOUR VPS OVER SSH**, exactly as `push.ps1`
already does. That is the only shape that works: stages 2-6 are root work on
the box and stage 1 is a conversation, and there is no browser to serve a
wizard from until stage 3 has finished.

Nine stages, and the order is the dependency order -- each one is useless
before the one above it:

    0  preflight    ssh answers, the domain resolves TO THIS BOX, disk, vCPU
    1  interview    operator.yaml, every field validated AS IT IS TYPED
    2  provision    deploy/provision_vps.sh   Wine, python, terminals, display
    3  control      push.ps1 -Domain ...      deploy.sh: systemd, Caddy, ufw
    4  seed         fleetctl bootstrap        the database, POLICY FIRST
    5  agents       deploy/install_vps.sh     the two agent units
    6  terminals    mt5 writeini / install-ea / setpass
    7  verify       the matrix, as pass/fail
    8  handover     what is shadow, what to watch, what is still yours

Five rules, each of which this repository has already paid for once:

* **VALIDATE AT THE PROMPT, NOT AT THE END.** A 40-minute install that
  discovers at stage 3 that the domain points somewhere else has wasted the
  40 minutes. The domain is resolved while you are sitting there.
* **RESUMABLE.** State in `storage/onboard-state.json`, `--resume` picks up
  after the last stage that finished. A failure at stage 6 must not restart
  at stage 0.
* **`--dry-run` CHANGES NOTHING.** A provisioner for live trading terminals
  has to be provable without touching one, which is the argument
  `HEAL_DRY=1 mt5 heal` already makes for the watchdog.
* **IT ENDS IN SHADOW AND CANNOT BE TOLD OTHERWISE.** There is no `--go-live`
  flag and there will not be one. The factory ships `execute=0`, the runbook
  says three to four weeks of shadow and "do not skip it", and an installer is
  precisely what makes skipping easy -- so the installer has to be the thing
  that refuses. Going live is a separate act by someone who has read the
  numbers.
* **SECRETS ARE NEVER WRITTEN HERE.** Broker passwords are typed into
  `mt5 setpass` on the box, over an interactive SSH session, which reads
  without echo and writes into a root-owned 0600 file -- never as an argument,
  because arguments are visible in `ps`. The dashboard and master keys are
  minted by `deploy.sh` and printed once to your screen; this script does not
  capture them, does not store them and does not echo them back.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

STATE = ROOT / "storage" / "onboard-state.json"
OPERATOR = ROOT / "operator" / "operator.yaml"
EXAMPLE = ROOT / "operator" / "operator.example.yaml"

STAGES = ["preflight", "interview", "provision", "control", "seed",
          "agents", "terminals", "verify", "handover"]


def prop_accounts(fleet: dict) -> list[dict]:
    """Every prop account in `fleet:`, normalised to a list.

    **A COPY OF `tradesync.operator.prop_accounts`, AND THE DUPLICATION IS
    DELIBERATE.** Importing it would mean importing `tradesync`, whose
    `__init__` pulls the engine and the models -- numpy, pandas -- and this
    script's whole point is running on a machine where nothing is installed
    yet. `ensure_deps` installs `.[agent,yaml]`, not the control stack, so
    that import would fail at exactly the moment this has to work.

    Kept to the same six lines on both sides so there is nothing to drift:
    the SHAPE is the contract, and `operator/operator.example.yaml`
    documents it once for both readers.
    """
    rows = fleet.get("accounts")
    if not rows:
        single = fleet.get("prop")
        rows = [single] if isinstance(single, dict) and single else []
    default_firm = ((fleet.get("firm") or {}).get("id")) or ""
    out = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not row.get("login"):
            continue
        entry = dict(row)
        entry.setdefault("firm", default_firm)
        entry.setdefault("terminal", index + 1)
        entry.setdefault("phase", "eval1")
        entry["login"] = str(entry["login"])
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, args):
        self.args = args
        self.mode = ("doctor" if args.doctor else
                     "dry" if args.dry_run else "run")
        self.failures: list[str] = []
        self.notes: list[str] = []

    @property
    def acting(self) -> bool:
        return self.mode == "run"


def head(stage: int, title: str) -> None:
    print(f"\n{'=' * 70}\nSTAGE {stage}  {title}\n{'=' * 70}")


def say(state: str, text: str) -> None:
    print(f"  {state:<5} {text}")


def ok(text: str) -> None:
    say("ok", text)


def bad(ctx: Ctx, text: str) -> None:
    say("FAIL", text)
    ctx.failures.append(text)


def warn(ctx: Ctx, text: str) -> None:
    say("WARN", text)
    ctx.notes.append(text)


def run(*cmd: str, check: bool = True, capture: bool = False,
        interactive: bool = False) -> subprocess.CompletedProcess:
    """A subprocess, printed before it runs so the transcript is the record."""
    print(f"\n$ {' '.join(cmd)}", flush=True)
    done = subprocess.run(
        cmd, cwd=ROOT, text=True,
        capture_output=capture and not interactive)
    if check and done.returncode:
        raise SystemExit(f"\n!! {cmd[0]} exited {done.returncode}. Fix it and "
                         f"re-run with --resume.")
    return done


def ssh(host: str, script: str, *, capture: bool = True,
        interactive: bool = False) -> subprocess.CompletedProcess:
    args = ["ssh"]
    if interactive:
        # **A PASSWORD PROMPT NEEDS A TTY.** `mt5 setpass` reads without echo
        # and must get its own terminal: piping anything into it would mean
        # this process had held the password, which is the thing the design
        # avoids by never letting it exist here at all.
        args.append("-t")
    args += [f"root@{host}", script]
    return run(*args, check=False, capture=capture, interactive=interactive)


def load_state() -> dict:
    if STATE.is_file():
        try:
            return json.loads(STATE.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# the interview
# ---------------------------------------------------------------------------

SLUG = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")


def ask(prompt: str, *, default: str = "", validate=None,
        why: str = "") -> str:
    """One field, validated AS IT IS TYPED rather than at the end."""
    while True:
        suffix = f" [{default}]" if default else ""
        try:
            got = input(f"  {prompt}{suffix}: ").strip()
        except EOFError:
            raise SystemExit("\n!! no input available -- run this in a terminal")
        if not got:
            got = default
        if not got:
            print(f"      required. {why}" if why else "      required.")
            continue
        if validate is not None:
            problem = validate(got)
            if problem:
                print(f"      {problem}")
                continue
        return got


def ask_number(prompt: str, *, default: str = "", minimum: float | None = None):
    def check(value):
        try:
            number = float(value)
        except ValueError:
            return "a number, please"
        if minimum is not None and number < minimum:
            return f"must be at least {minimum}"
        return None
    return float(ask(prompt, default=default, validate=check))


def resolves_to(domain: str, host: str) -> str | None:
    """None when the domain resolves to this box, else what is wrong.

    **THIS IS THE CHECK WORTH DOING EARLY.** `deploy.sh` asks Caddy for a
    certificate, and Caddy asks Let's Encrypt, which resolves the name itself
    -- so a domain pointing at the wrong address fails three stages later with
    an ACME error that reads like a Caddy problem.
    """
    try:
        found = {info[4][0] for info in socket.getaddrinfo(domain, None)}
    except OSError as exc:
        return f"{domain} does not resolve ({exc.strerror or exc})"
    if host not in found:
        return (f"{domain} resolves to {', '.join(sorted(found))}, not {host}. "
                "Fix the A record and wait for the TTL.")
    return None


def interview(ctx: Ctx) -> dict:
    print("""
Everything below goes into operator.yaml, which is gitignored. NOTHING SECRET
GOES IN IT -- broker passwords are typed into the box itself at stage 6, and
the dashboard and master keys are minted by the deploy and printed once to
your screen.
""")
    cfg: dict = {"operator": {}, "control": {},
                 "fleet": {"firm": {}, "accounts": [], "hedge": {}}}

    print("WHO YOU ARE")
    cfg["operator"]["id"] = ask(
        "a short slug for you (lower case, no spaces)",
        validate=lambda v: None if SLUG.match(v) else
        "lower case letters, digits, - and _, 2-24 characters",
        why="It is stamped on every Telegram message and shown in the "
            "dashboard header, so two fleets can be told apart.")
    cfg["operator"]["name"] = ask("your name, for your own reading",
                                  default=cfg["operator"]["id"])
    cfg["operator"]["coordination"] = "standalone"

    print("\nTHE CONTROL HOST")
    host = ask("the VPS address (IP or an ssh-config name)")
    cfg["control"]["host"] = host

    def domain_ok(value):
        return resolves_to(value, host)

    cfg["control"]["domain"] = ask(
        "the domain Caddy will serve, pointed at that box", validate=domain_ok,
        why="An empty domain is NOT a neutral choice: deploy.sh then binds "
            "uvicorn to 0.0.0.0, opens 8080 in ufw and writes no Caddyfile -- "
            "which puts the keyless EA endpoints on the public internet with "
            "the auth matcher bypassed.")
    cfg["control"]["terminals"] = int(ask_number(
        "how many SLAVE terminals (1 prop + 1 hedge is 2, and is the right "
        "place to start)", default="2", minimum=1))
    # Loopback by default. RDP/VNC open to the internet on a box holding live
    # broker credentials is the largest attack surface this system has, and an
    # installer that defaults to it propagates that shape to everyone it
    # touches. `ssh -L 5901:localhost:5901` is the replacement.
    cfg["control"]["allow_ports"] = ""

    print("\nTHE FIRM")
    print("  Its rules decide every line your account is judged on, and they")
    print("  have NO DEFAULTS on purpose -- a fail line guessed on your behalf")
    print("  reads healthy right up until the firm closes the account.")
    firms = sorted(p.stem for p in (ROOT / "src" / "tradesync" / "config"
                                    / "firms").glob("*.yaml"))
    print(f"  shipped firm files: {', '.join(firms) or '(none)'}")
    firm_id = ask("firm id (a shipped name imports its YAML; anything else "
                  "asks you for the numbers)")
    cfg["fleet"]["firm"]["id"] = firm_id
    if firm_id not in firms:
        print("\n  No YAML for that firm, so its eight numbers are yours to read")
        print("  off the firm's own terms:")
        cfg["fleet"]["firm"]["label"] = ask("    a human label", default=firm_id)
        for field, prompt in (
            ("eval_fee", "evaluation fee you PAID (not the list price)"),
            ("eval_start_balance", "evaluation starting balance"),
            ("eval_p1_target_pct", "phase 1 profit target, percent"),
            ("eval_p2_target_pct", "phase 2 profit target, percent"),
            ("eval_fail_pct", "evaluation max loss, percent"),
            ("funded_start_balance", "funded starting balance"),
            ("funded_lock_pct", "funded payout threshold, percent"),
            ("funded_fail_pct", "funded max loss, percent"),
        ):
            cfg["fleet"]["firm"][field] = ask_number(f"    {prompt}", minimum=0)
    daily = ask("  daily loss limit, percent (blank if the firm has none)",
                default="-", validate=None)
    if daily not in ("-", ""):
        try:
            cfg["fleet"]["firm"]["daily_loss_pct"] = float(daily)
        except ValueError:
            warn(ctx, f"daily loss {daily!r} is not a number -- left unset")
    cap = ask("  the firm's TOTAL funded allocation for one trader, in dollars "
              "(blank for no ceiling)", default="-")
    if cap not in ("-", ""):
        try:
            cfg["fleet"]["firm"]["max_funded_capital"] = float(cap)
        except ValueError:
            warn(ctx, f"ceiling {cap!r} is not a number -- left unset")

    # **A LIST, ASKED FOR ONE AT A TIME.** Most installs start with a single
    # prop account, and the second one arrives months later when a terminal
    # is woken -- so the format is plural from the beginning and the
    # interview simply loops. Adding one afterwards is six lines of YAML plus
    # `onboard.py --stage 4 --stage 6`, rather than the eight hand-typed
    # commands this used to force.
    cfg["fleet"].pop("prop", None)
    cfg["fleet"]["accounts"] = []
    used_terminals: set[int] = set()
    used_nodes: set[str] = set()
    while True:
        index = len(cfg["fleet"]["accounts"]) + 1
        print(f"\nPROP ACCOUNT {index}")
        entry: dict = {}
        entry["login"] = ask("broker login")
        entry["server"] = ask("broker server, exactly as the terminal spells it")
        entry["label"] = ask("a short label for it",
                             default=f"{firm_id}-{entry['login']}")
        entry["phase"] = ask(
            "phase", default="eval1",
            validate=lambda v: None if v in ("eval1", "eval2", "funded")
            else "eval1, eval2 or funded")
        entry["starting_balance"] = ask_number("starting balance",
                                               default="100000", minimum=1)
        entry["risk_pct"] = ask_number(
            "risk per trade, percent of balance", default="1.0", minimum=0.01)
        entry["fee"] = ask_number(
            "fee to book against the bankroll (0 if none)", default="0",
            minimum=0)
        entry["node_id"] = ask(
            "the slave EA's SLAVE_ID, character for character",
            default=f"Slave_{index:02d}",
            validate=lambda v: ("another account already uses that id -- two "
                                "terminals on one node id share routing "
                                "decisions and overwrite each other's "
                                "telemetry") if v in used_nodes else None,
            why="It travels as X-Node-Id and it is identity, not "
                "authentication -- an unknown id routes to NOTHING, which is "
                "safe and also silent.")
        entry["terminal"] = int(ask_number(
            "which MT5-N directory is its terminal", default=str(index),
            minimum=1))
        if entry["terminal"] in used_terminals:
            warn(ctx, f"MT5-{entry['terminal']} is already taken by another "
                      f"account in this list -- one terminal drives one login")
        used_terminals.add(entry["terminal"])
        used_nodes.add(entry["node_id"])
        cfg["fleet"]["accounts"].append(entry)

        more = ask("another prop account on this box? [y/N]", default="n")
        if more.strip().lower() not in ("y", "yes"):
            break

    print("\nTHE HEDGE ACCOUNT")
    print("  The real account at a broker that is NOT a prop firm. It is the")
    print("  only account in this system anything writes to, and its terminal")
    print("  carries no EA -- the hedge side is Python driving MT5 directly.")
    cfg["fleet"]["hedge"]["login"] = ask("broker login")
    cfg["fleet"]["hedge"]["server"] = ask("broker server, exactly as the "
                                          "terminal spells it")
    cfg["fleet"]["hedge"]["terminal"] = int(ask_number(
        "which MT5-N directory is its terminal", default="2", minimum=1))
    cfg["fleet"]["hedge"]["symbol_map"] = ask(
        "symbol map prop:hedge (blank if both brokers name it the same)",
        default="-")
    if cfg["fleet"]["hedge"]["symbol_map"] == "-":
        cfg["fleet"]["hedge"]["symbol_map"] = ""
    return cfg


def write_operator(cfg: dict) -> None:
    import yaml
    if OPERATOR.is_file():
        backup = OPERATOR.with_suffix(".yaml.bak")
        shutil.copy2(OPERATOR, backup)
        say("did", f"existing operator.yaml copied to {backup.name}")
    text = ("# Written by onboard.py. Gitignored. See operator/operator.example.yaml\n"
            "# for what every field means and why nothing secret is in here.\n")
    OPERATOR.write_text(text + yaml.safe_dump(cfg, sort_keys=False),
                        encoding="utf-8")
    say("did", f"wrote {OPERATOR.name}")


# ---------------------------------------------------------------------------
# the stages
# ---------------------------------------------------------------------------

def stage_preflight(ctx: Ctx, cfg: dict) -> None:
    head(0, "preflight -- can we even reach the box?")
    host = (cfg.get("control") or {}).get("host")
    if not host:
        warn(ctx, "no control.host yet -- stage 1 will ask for it")
        return
    probe = ssh(host, "nproc; free -m | awk '/Mem:/{print $2}'; "
                      "df -BG --output=avail / | tail -1; . /etc/os-release && echo $PRETTY_NAME")
    if probe.returncode:
        bad(ctx, f"ssh root@{host} failed -- check the key and the address")
        return
    lines = [ln.strip() for ln in (probe.stdout or "").splitlines() if ln.strip()]
    ok(f"ssh root@{host} answers")
    if len(lines) >= 4:
        cores, mem, avail, osname = lines[0], lines[1], lines[2], lines[3]
        ok(f"{osname}, {cores} vCPU, {mem}MB RAM, {avail} free on /")
        if int(cores) < 2:
            warn(ctx, "under 2 vCPU: Wine plus two terminals will miss polls")
        if int(mem) < 3800:
            warn(ctx, "under 4GB RAM: the terminals will swap")
        if int(avail.rstrip("G")) < 12:
            warn(ctx, "under 12GB free: Wine, the python and two terminals "
                      "need roughly that much")
    domain = (cfg.get("control") or {}).get("domain")
    if domain:
        problem = resolves_to(domain, host)
        if problem:
            bad(ctx, problem)
        else:
            ok(f"{domain} resolves to {host}")


def stage_interview(ctx: Ctx, cfg: dict) -> dict:
    head(1, "interview -- operator.yaml")
    if ctx.mode != "run":
        say("dry", "would ask for operator, control host, domain, firm, "
                   "prop account and hedge map")
        return cfg
    if cfg and (cfg.get("fleet") or {}).get("prop", {}).get("login") \
            and not ctx.args.force_interview:
        ok("operator.yaml already has a fleet block -- keeping it "
           "(--force-interview to redo)")
        return cfg
    fresh = interview(ctx)
    write_operator(fresh)
    return fresh


def stage_provision(ctx: Ctx, cfg: dict) -> None:
    head(2, "provision -- Wine, the Windows python, the terminals, the display")
    host = cfg["control"]["host"]
    terminals = int(cfg["control"].get("terminals") or 2)
    dest = "/tmp/provision_vps.sh"
    if ctx.acting:
        run("scp", "-q", "deploy/provision_vps.sh", f"root@{host}:{dest}")
    flag = {"doctor": "--doctor", "dry": "--dry-run"}.get(ctx.mode, "")
    cmd = f"bash {dest} --terminals {terminals} {flag}".strip()
    if not ctx.acting and ctx.mode == "dry":
        say("dry", f"would run: {cmd}")
        return
    done = ssh(host, cmd, capture=False)
    if done.returncode:
        bad(ctx, "provision_vps.sh failed -- its own output says which step")


def stage_control(ctx: Ctx, cfg: dict) -> None:
    head(3, "control plane -- push.ps1, which runs deploy.sh")
    host, domain = cfg["control"]["host"], cfg["control"]["domain"]
    ports = cfg["control"].get("allow_ports") or ""
    if ctx.mode != "run":
        say("dry", f"would run push.ps1 -VpsHost {host} -Domain {domain} "
                   f"-AllowPorts '{ports}'")
        return
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        bad(ctx, "powershell not found -- run src/tradesync/live/push.ps1 by hand")
        return
    print("\n  deploy.sh MINTS BOTH KEYS on a first install and prints them\n"
          "  once. They are not stored here and not echoed again. Copy them\n"
          "  out of the output below before you close this window.\n")
    args = [shell, "-NoProfile", "-File", "src/tradesync/live/push.ps1",
            "-VpsHost", host, "-Domain", domain]
    if ports:
        args += ["-AllowPorts", ports]
    done = run(*args, check=False)
    if done.returncode:
        bad(ctx, "push.ps1 failed")


def stage_seed(ctx: Ctx, cfg: dict) -> None:
    head(4, "seed -- the database, policy FIRST")
    host = cfg["control"]["host"]
    # operator.yaml is a developer-side file and push.ps1 does not ship it, so
    # bootstrap's inputs have to travel. The whole `fleet:` block goes, and
    # nothing in it is secret -- that is the property the file was designed to
    # have, and it is what makes this one scp rather than a secret channel.
    if ctx.mode != "run":
        say("dry", "would copy operator.yaml's fleet block to the box and run "
                   "`tradesync fleetctl bootstrap`")
        return
    import yaml
    payload = yaml.safe_dump({"fleet": cfg["fleet"],
                              "operator": {"id": cfg["operator"]["id"]}},
                             sort_keys=False)
    tmp = ROOT / "storage" / "operator-for-box.yaml"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(payload, encoding="utf-8")
    run("scp", "-q", str(tmp), f"root@{host}:/opt/tradesync/operator.yaml")
    tmp.unlink(missing_ok=True)
    done = ssh(host, "cd /opt/tradesync && tradesync fleetctl bootstrap",
               capture=False)
    if done.returncode:
        bad(ctx, "bootstrap failed -- it names the value it would not guess")
    ssh(host, f"cd /opt/tradesync && tradesync fleetctl operator "
              f"--id {cfg['operator']['id']}", capture=False)


def stage_agents(ctx: Ctx, cfg: dict) -> None:
    head(5, "agents -- install_vps.sh, then factory doctor")
    host = cfg["control"]["host"]
    accounts = prop_accounts(cfg["fleet"])
    if ctx.mode != "run":
        say("dry", "would run deploy/install_vps.sh on the box and then "
                   "`factory doctor`")
        return
    # **LOOK FIRST, AND SAY WHICH OF THE TWO IT IS.** This used to be one
    # `cd ... 2>/dev/null && bash ...`, so a box without the clone produced a
    # non-zero exit and a warning that said "did not complete" -- which reads
    # as a failed install rather than as a missing directory, and leaves the
    # operator with nothing to do about it. The two cases need different
    # sentences.
    clone = "/root/Funding_Factory"
    found = ssh(host, f"test -f {clone}/deploy/install_vps.sh && echo yes || echo no")
    if "yes" not in (found.stdout or ""):
        warn(ctx, f"no clone at {clone}, so the agents were not installed")
        say("note", "The agents are the half that watches the prop terminal "
                    "and places the hedge. To install them:")
        say("note", f"  ssh root@{host} 'git clone <this repo> {clone}'")
        say("note", "  python onboard.py --stage 5")
        say("note", "Nothing above this stage depends on them, so the rest of "
                    "the run is still good.")
    else:
        hedge_login = (cfg["fleet"].get("hedge") or {}).get("login") or ""
        env = f"PROP_LOGIN={accounts[0]['login']}" if accounts else ""
        if hedge_login:
            env += f" HEDGE_LOGIN={hedge_login}"
        done = ssh(host, f"cd {clone} && {env} bash deploy/install_vps.sh",
                   capture=False)
        if done.returncode:
            bad(ctx, f"install_vps.sh exited {done.returncode} -- its own "
                     f"output says which step")

    # Worth running either way: it reports the agents that are ALREADY there,
    # which on a box being re-onboarded is the answer to "did I break them".
    ssh(host, "factory doctor || true", capture=False)


def stage_terminals(ctx: Ctx, cfg: dict) -> None:
    head(6, "terminals -- startup.ini, the EA, and the password you type")
    host = cfg["control"]["host"]
    hedge = cfg["fleet"].get("hedge") or {}
    accounts = prop_accounts(cfg["fleet"])

    # **BOTH TERMINALS, FROM operator.yaml -- AND THIS USED TO DO HALF THE
    # JOB.** The hedge login had nowhere to live, so the first run of this
    # wrote MT5-1 and then printed instructions telling the operator to go and
    # do MT5-2 by hand. An installer that gets half way and hands you a note
    # is not an installer. `fleet.hedge.login` / `.server` / `.terminal` exist
    # now and stage 1 asks for them.
    #
    # **THE HEDGE TERMINAL GETS NO EXPERT, AND THAT IS NOT CONFIGURABLE
    # HERE.** It is driven by Python over the MetaTrader5 package, so a
    # missing `Expert=` line in its startup.ini is CORRECT -- it was read as a
    # fault on 20 Nov 2026 and "fixed", which attached Trade_S to the hedge
    # broker's terminal. `mt5 writeini` writes none unless asked, and the only
    # place in this whole flow that asks is the prop line below.
    # Every prop account, then the hedge. A `preset` per slave carries its
    # own SLAVE_ID -- `mt5 preset` refuses an id another terminal already
    # uses, which is the one mistake a cloned terminal sets up for you.
    plan = [(str(a["terminal"]), a["login"], a.get("server") or "",
             "Trade_S", a["node_id"], a.get("label") or "prop")
            for a in accounts]
    if hedge.get("login"):
        plan.append((str(hedge.get("terminal") or 2), str(hedge["login"]),
                     hedge.get("server") or "", None, None, "hedge"))

    if ctx.mode != "run":
        for n, login, _s, expert, node, role in plan:
            say("dry", f"would configure MT5-{n} for {role} ({login})"
                       + (f", expert Trade_S, SLAVE_ID {node}" if expert
                          else ", NO expert"))
        say("dry", "would then prompt for each password via `mt5 setpass N`")
        if not hedge.get("login"):
            say("dry", "fleet.hedge.login is unset -- the hedge terminal "
                       "would be skipped")
        return

    if not hedge.get("login"):
        warn(ctx, "fleet.hedge.login is not set in operator.yaml, so the "
                  "hedge terminal is not configured. Add it and re-run "
                  "--stage 6.")

    for n, login, server, expert, node, _role in plan:
        extra = ""
        if expert:
            # The preset first: writeini's `--params` has to name a file that
            # exists, and without it the EA falls back to its SOURCE default
            # SLAVE_ID -- an unknown node id, routed nothing, silently.
            ssh(host, f"mt5 preset {n} --slave-id {node}", capture=False)
            extra = f" --expert {expert} --params trade_slave.set"
        ssh(host, f"mt5 writeini {n} --login {login} "
                  f"--server '{server}'{extra}", capture=False)

    slaves = " ".join(n for n, _l, _s, expert, _n, _r in plan if expert)
    say("note", "The EA is COMPILED ON YOUR PC with MetaEditor (the box has "
                "none), uploaded, then:")
    say("note", f"  scp Trade_S.ex5 root@{host}:/tmp/ && "
                f"ssh root@{host} 'mt5 install-ea /tmp/Trade_S.ex5 {slaves}'")
    print("\n  THE PASSWORD IS TYPED ON THE BOX, NOT HERE. This opens an\n"
          "  interactive session so the prompt is yours: it reads without\n"
          "  echo and writes into a root-owned 0600 file, never an argument.\n")
    for n, _login, _server, _expert, _node, role in plan:
        print(f"  -- MT5-{n}, the {role} account --", flush=True)
        ssh(host, f"mt5 setpass {n}", capture=False, interactive=True)


def stage_verify(ctx: Ctx, cfg: dict) -> None:
    head(7, "verify -- the matrix")
    host, domain = cfg["control"]["host"], cfg["control"]["domain"]
    checks = [
        ("/health answers 200 over TLS",
         f"curl -fsS -o /dev/null -w '%{{http_code}}' https://{domain}/health",
         "200"),
        ("/trades/active is 403 through the domain (loopback only)",
         f"curl -s -o /dev/null -w '%{{http_code}}' https://{domain}/trades/active",
         "403"),
        ("/dashboard/data refuses an anonymous caller",
         f"curl -s -o /dev/null -w '%{{http_code}}' https://{domain}/dashboard/data",
         "401"),
        ("uvicorn is on loopback only",
         "ss -lntp 2>/dev/null | grep -c '127.0.0.1:8080'", "1"),
        ("8080 is NOT open in ufw",
         "ufw status | grep -c '8080' || true", "0"),
        ("the fleet policy exists (or every slave gets a 503)",
         "sqlite3 /opt/tradesync/tradesync.db 'SELECT COUNT(*) FROM fleet_policy'",
         None),
        # **A WARNING, NOT A FAILURE, AND THE DIFFERENCE IS REAL.** A fresh box
        # reads 0 by itself -- `execute` ships False -- so this passes for the
        # install it exists to check. It reads 1 only on a box somebody took
        # live ON PURPOSE, which is a legitimate later state and not a broken
        # install; treating it as a failure would make `--doctor` report a
        # fault forever on every working fleet, which is how a check stops
        # being read. It still has to be SAID, because an installer that goes
        # quiet about arming is the one thing this whole flow refuses to be.
        ("the factory is in SHADOW", "warn",
         "sqlite3 /opt/tradesync/tradesync.db "
         "'SELECT execute FROM factory_policy ORDER BY version DESC LIMIT 1'",
         "0"),
    ]
    for entry in checks:
        if len(entry) == 4:
            label, severity, cmd, want = entry
        else:
            label, cmd, want = entry
            severity = "fail"
        done = ssh(host, cmd)
        got = (done.stdout or "").strip().splitlines()
        got = got[-1].strip() if got else ""
        if want is None:
            if got and got != "0":
                ok(f"{label}  ({got})")
            else:
                bad(ctx, f"{label}  -- got {got or 'nothing'}")
        elif got == want:
            ok(label)
        elif severity == "warn":
            warn(ctx, f"{label}  -- execute={got}. This box is LIVE. Correct "
                      f"if that was a deliberate decision taken after three "
                      f"weeks of shadow; a fault if it was not.")
        else:
            bad(ctx, f"{label}  -- wanted {want}, got {got or 'nothing'}")


def stage_handover(ctx: Ctx, cfg: dict) -> None:
    head(8, "handover -- what is shadow, and what is still yours")
    domain = cfg["control"]["domain"]
    print(f"""
  THE CONTROL CENTRE      https://{domain}
  Paste the dashboard key once; the browser remembers it.

  THIS FLEET IS IN SHADOW AND THAT IS THE POINT.
  The factory runs execute=0 / require_confirm=1: it computes every hedge,
  records every mandate and places NOTHING. Nothing in onboard.py changes
  that and there is no flag that does.

  WATCH IT FOR THREE TO FOUR WEEKS before going live, and look at:
    fleetctl factory status      the lineage, K, and what a failure would pay
    fleetctl overlap             ~10% is the Revolving Door; climbing is bad
    fleetctl alerts              anything uncleared
    fleetctl bankroll            fees are the denominator of every ROI figure
    the Factory tab              the daily line and the basis

  STILL YOURS TO DO -- none of it can be automated:
    1. Buy the VPS, point the domain's A record at it.        (done, or you
                                                               would not be here)
    2. Buy the prop challenge; the credentials arrive by email.
    3. Open AND FUND the hedge account. An unfunded one authorises, then
       reports trade_allowed=False with balance 0.00, and the hedge agent
       correctly refuses to run while hedging nothing.
    4. @BotFather: make the bot, make a supergroup, turn Topics ON, add the
       bot as admin with post/edit/pin, and read off the two thread ids.
       Then put them in /opt/tradesync/tradesync.env and restart tradesync.
    5. Record your capital:  fleetctl cash add --kind deposit --amount N
       Without it every ROI figure has no denominator.
    6. The investor password for the prop terminal. The prop side is
       read-only by construction AND logged in with the firm's investor
       password -- two layers, and only you can get the second.
    7. Read the firm's terms and fill in what bootstrap listed as unset.

  GOING LIVE IS A SEPARATE ACT:
    fleetctl factory policy --execute 1 --require-confirm 1
  by someone who has read three weeks of numbers. Not by an installer.
""")
    if ctx.notes:
        print("  WARNINGS FROM THIS RUN:")
        for note in ctx.notes:
            print(f"    - {note}")


# ---------------------------------------------------------------------------

# What this machine needs: (import name, the pyproject extra that provides it,
# whether it applies here, why).
#
# **THE PACKAGE NAMES ARE NOT IN THIS FILE.** They are extras in
# `pyproject.toml`, which is the one place that knows what each role installs.
# A second list here would drift from it -- the same two-lists-that-disagree
# failure `tasks.py` was written to end for commands.
NEEDS = [
    ("yaml", "yaml", True,
     "both config files are YAML, and this script reads and writes them"),
    ("MetaTrader5", "agent", sys.platform == "win32",
     "the prop and hedge agents talk to the terminals through it"),
]


def ensure_deps(ctx: Ctx) -> bool:
    """Install everything this machine is missing, in ONE pip call.

    **CHECKING ONE PACKAGE IS NOT A DEPENDENCY CHECK, IT IS THE LAST
    TRACEBACK TURNED INTO A SENTENCE.** The first version of this looked for
    PyYAML and asked permission for PyYAML, because PyYAML is what had just
    failed. A machine missing two things would therefore have been told about
    them one at a time, with a re-run in between, and the second only
    discovered once the first was fixed.

    So: work out everything that is missing, install the whole set at once,
    and let **pip skip what is already there** -- which it does, and which is
    the entire reason this can be unconditional instead of clever.

    It does not ask. This is an installer, it was run deliberately, and a
    prompt whose only sensible answer is yes is a prompt that should not
    exist. `--no-install` is the way out for someone managing their own
    environment.

    Windows-only packages are best-effort: `MetaTrader5` has no wheel for
    Linux or macOS, so an operator driving the VPS from a Mac still gets a
    working onboarding. They simply cannot run the agents locally, which on a
    Mac they were never going to do.
    """
    missing = []
    for module, extra, applies, why in NEEDS:
        if not applies:
            continue
        try:
            __import__(module)
        except ImportError:
            missing.append((module, extra, why))

    if not missing:
        return True

    # **FLUSHED, BECAUSE pip INHERITS THIS STDOUT.** Python buffers its own
    # prints and the subprocess does not, so without this the whole of pip's
    # output arrives ABOVE the lines explaining why it ran -- which reads as
    # an installer that started doing things unannounced.
    print("\n  This machine is missing:", flush=True)
    for module, _extra, why in missing:
        print(f"    - {module:<14} {why}", flush=True)

    target = f".[{','.join(sorted({e for _m, e, _w in missing}))}]"
    byhand = f'{Path(sys.executable).name} -m pip install -e "{target}"'

    if not ctx.acting or ctx.args.no_install:
        reason = ("--no-install was passed" if ctx.args.no_install
                  else f"--{'dry-run' if ctx.mode == 'dry' else ctx.mode} changes nothing")
        print(f"\n  {reason}. Install them with:\n\n      {byhand}\n")
        return False

    print(f"\n  Installing {target} into {sys.executable}\n", flush=True)
    if subprocess.run([sys.executable, "-m", "pip", "install", "-e", target],
                      cwd=ROOT).returncode:
        print(f"\n  pip failed. Fix that and re-run, or:\n\n      {byhand}\n")
        return False

    # Reported rather than retried: a package that installs and does not
    # import is a different problem from one that is absent, and guessing at
    # it in a loop is how an installer hangs.
    blocked = False
    for module, _extra, _why in missing:
        try:
            __import__(module)
        except ImportError:
            required = any(m == module and applies
                           for m, _e, applies, _w in NEEDS if m == module)
            print(f"  installed but not importable: {module}"
                  + ("  -- this one is required" if required else ""))
            blocked = blocked or (module == "yaml")
    print()
    return not blocked


def load_cfg() -> dict:
    if not OPERATOR.is_file():
        return {}
    import yaml
    with OPERATOR.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--doctor", action="store_true",
                        help="report every stage, change nothing")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan, change nothing")
    parser.add_argument("--resume", action="store_true",
                        help="carry on after the last completed stage")
    parser.add_argument("--stage", type=int, action="append",
                        help="run only this stage number (repeatable)")
    parser.add_argument("--force-interview", action="store_true",
                        help="ask again even though operator.yaml is filled in")
    parser.add_argument("--no-install", action="store_true",
                        help="do not touch this machine's packages; print what "
                             "is missing and stop")
    args = parser.parse_args()

    if args.doctor and args.dry_run:
        parser.error("--doctor and --dry-run are the same promise; pick one")

    ctx = Ctx(args)
    # Before anything else, and before any output that implies work is
    # starting: this is the one prerequisite this script cannot do without.
    if not ensure_deps(ctx):
        return 2
    cfg = load_cfg()
    state = load_state()

    wanted = set(args.stage or [])
    start = 0
    if args.resume:
        start = int(state.get("completed", -1)) + 1
        if start >= len(STAGES):
            print("Every stage has already completed. "
                  "Use --stage N to re-run one.")
            return 0
        print(f"Resuming at stage {start} ({STAGES[start]}).")

    runners = {
        0: stage_preflight, 2: stage_provision, 3: stage_control,
        4: stage_seed, 5: stage_agents, 6: stage_terminals,
        7: stage_verify, 8: stage_handover,
    }

    print(f"onboard.py -- mode: {ctx.mode}")
    if not OPERATOR.is_file() and ctx.mode != "run":
        print(f"\nNo operator.yaml yet. Copy {EXAMPLE.name} to "
              f"{OPERATOR.name}, or run without --doctor/--dry-run to be asked.")

    for index, name in enumerate(STAGES):
        if index < start or (wanted and index not in wanted):
            continue
        if index == 1:
            cfg = stage_interview(ctx, cfg)
        else:
            if not cfg and index >= 2:
                print(f"\nSTAGE {index} needs operator.yaml. Run stage 1 first.")
                break
            runners[index](ctx, cfg)
        if ctx.acting:
            state["completed"] = index
            save_state(state)

    print(f"\n{'=' * 70}")
    if ctx.failures:
        print(f"{len(ctx.failures)} CHECK(S) FAILED:")
        for item in ctx.failures:
            print(f"  - {item}")
        print("\nFix them and re-run with --resume.")
        return 1
    print("No failures." + (f" {len(ctx.notes)} warning(s)." if ctx.notes else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
