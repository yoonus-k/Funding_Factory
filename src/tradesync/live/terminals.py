"""The MT5 terminals, as the control plane sees them.

**THE PAGE KNEW ABOUT NODES AND NOT ABOUT TERMINALS, AND THEY ARE DIFFERENT
THINGS.** A *node* is `Slave_FN_P2` -- an EA identity that has posted
telemetry at least once, which is why it has a row in `node`. A *terminal* is
`MT5-3` -- a directory on the box with a `startup.ini`, which may be running,
stopped, parked, or configured for an account nobody has bound yet.

So a parked terminal had no representation anywhere in the API: the fleet
table could not show it, the "terminals" table was really a nodes table, and
the only way to find out what was on the box was to SSH in and look. This is
the half that was missing.

**STATE IS READ, ACTIONS ARE SHELLED.** Reading is a few `open()` calls and a
glance at `/proc`, so it is cheap enough for the page's two-second poll and
cannot hang. Acting goes through `/usr/local/bin/mt5`, because that script is
the one place that knows how to launch into the right X display, wait for a
window, label it and honour the park list -- a second implementation here
would be the duplicated-model mistake this repository has removed twice.

**NOTHING HERE EVER READS `Password=`.** The parser skips it by name. It is
the one value in `startup.ini` that `mt5 setpass` goes to lengths to keep out
of `ps` and out of logs, and a reader that merely *could* return it is a
worse mistake than any convenience it buys. Setting one is `set_password`,
which pipes it to `mt5 setpass` on **stdin** for exactly that reason.
"""

from __future__ import annotations

import hmac
import os
import re
import subprocess
import time
from pathlib import Path

#: Where Wine keeps the terminals, and where `mt5.sh` keeps the park markers.
DRIVE_C = Path("/root/.wine/drive_c")
PARK_DIR = Path("/opt/tradesync/parked")
MT5 = "/usr/local/bin/mt5"

#: `[Common] Password` is the one key never read. Named rather than filtered
#: by heuristic, so a future key cannot sneak into the readable set.
SECRET_KEYS = {"password"}

#: An action takes this long to be considered abandoned. `mt5 start` waits up
#: to WINDOW_TIMEOUT (90s) for a window, so this has to be comfortably past it.
BUSY_TIMEOUT = 180.0

#: terminal -> {"action": str, "since": float}. Deliberately in memory: an
#: in-flight action is not a record of anything, and a process restart losing
#: it is correct -- the terminal's real state is on the filesystem either way.
_busy: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def _ini(path: Path) -> dict[str, str]:
    """`startup.ini` as a flat dict, minus the secret. Sections are dropped:
    the keys are unique across them and the callers want values, not shape."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith((";", "#", "[")):
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.lower() in SECRET_KEYS:
            # Recorded as a BOOLEAN and never as a value, because "is this
            # terminal able to log itself in" is a real question and the
            # answer must not be the password.
            out["_has_password"] = "1" if value.strip() else ""
            continue
        out[key] = value.strip()
    return out


def numbers() -> list[str]:
    """Every terminal on the box, numerics in order and the master last.

    The same order `mt5.sh` iterates in, derived the same way, so the page and
    the launcher cannot disagree about what exists.
    """
    found = []
    try:
        for entry in DRIVE_C.glob("MT5-*"):
            if entry.is_dir():
                found.append(entry.name[4:])
    except OSError:
        return []
    digits = sorted((n for n in found if n.isdigit()), key=int)
    return digits + (["M"] if "M" in found else [])


def _running(n: str) -> int | None:
    """The pid of this terminal's `terminal64.exe`, or None.

    Reads `/proc` rather than shelling to `pgrep`: this runs on every poll,
    and a subprocess per terminal per two seconds is a cost with no payer.
    """
    needle = f"MT5-{n}\\terminal64.exe"
    alt = f"MT5-{n}/terminal64.exe"
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                cmd = handle.read().decode("utf-8", "replace").replace("\0", " ")
        except OSError:
            continue
        if needle in cmd or alt in cmd:
            return int(pid)
    return None


def _preset(dir_: Path, name: str) -> dict[str, str]:
    """The EA's inputs. `SLAVE_ID` is the one that matters."""
    if not name:
        return {}
    out = {}
    try:
        for line in (dir_ / "MQL5" / "Presets" / name).read_text(
                encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key.strip():
                out[key.strip()] = value.split("||")[0].strip()
    except OSError:
        return {}
    return out


def _expert_installed(dir_: Path, expert: str) -> bool:
    """Does the `.ex5` that `Expert=` names actually exist?

    **THIS IS THE CHECK WORTH HAVING.** `Expert=` is a path under
    `MQL5\\Experts`, not a name; point it at a file that is not there and the
    terminal starts, logs in, draws its chart and attaches NOTHING -- process
    up, broker connected, window there, nothing copied. It happened on this
    box on 2026-11-22 and was invisible until the next restart.
    """
    if not expert:
        return True          # no expert wanted is not an expert missing
    rel = expert.replace("\\", "/")
    return (dir_ / "MQL5" / "Experts" / f"{rel}.ex5").is_file()


def _ini_newer_than_process(dir_: Path, pid: int | None) -> bool:
    """Has `startup.ini` changed since the terminal booted?

    A running terminal keeps the configuration it started with, so an edit is
    LATENT -- it applies at the next restart, which may be a heal, an upgrade
    or a reboot. That gap is where a mistake hides, so the page says so.
    """
    if pid is None:
        return False
    try:
        ini_at = (dir_ / "startup.ini").stat().st_mtime
        started = Path(f"/proc/{pid}").stat().st_mtime
    except OSError:
        return False
    return ini_at > started + 5


def snapshot(conn=None) -> dict:
    """Every terminal, its state, and what the database knows about it."""
    from tradesync.live.copier import fleet

    parked = set()
    try:
        parked = {p.name for p in PARK_DIR.iterdir()}
    except OSError:
        pass

    nodes: dict[str, dict] = {}
    accounts: dict[int, dict] = {}
    if conn is not None:
        for row in conn.execute(
                "SELECT node_id, role, account_id, last_ping FROM node"):
            nodes[row["node_id"]] = dict(row)
        for row in conn.execute(
                "SELECT account_id, label, phase, broker_login, routing_locked "
                "FROM prop_account WHERE closed_at IS NULL"):
            accounts[int(row["account_id"])] = dict(row)

    out = []
    seen_slave_ids: dict[str, str] = {}
    for n in numbers():
        dir_ = DRIVE_C / f"MT5-{n}"
        ini = _ini(dir_ / "startup.ini")
        pid = _running(n)
        expert = ini.get("Expert", "")
        params = ini.get("ExpertParameters", "")
        preset = _preset(dir_, params)
        slave_id = preset.get("SLAVE_ID", "")

        warnings: list[str] = []
        if not (dir_ / "startup.ini").is_file():
            warnings.append("no startup.ini -- it cannot log itself in")
        elif not ini.get("_has_password"):
            warnings.append("no password stored -- set one before starting it")
        if expert and not _expert_installed(dir_, expert):
            warnings.append(
                f"Expert={expert} is not installed on this terminal -- it "
                f"would start and attach NOTHING")
        # **A NAMED PRESET THAT IS NOT THERE READS AS A CONFIGURED ONE, AND
        # THAT IS THE SAME TRAP AS `Expert=`.** Three terminals on this box
        # pointed at `wwa_slave.set`, left behind by a rename; the file was
        # gone, so the EA would have loaded with its SOURCE default SLAVE_ID
        # -- an unknown node id, routed nothing, silently -- while the ini
        # looked perfectly configured. Checking only `if not params` misses
        # it entirely, which is how it survived until someone read the data.
        preset_path = dir_ / "MQL5" / "Presets" / params if params else None
        # **THE MASTER EA HAS NO SLAVE_ID AND MUST NOT BE ASKED FOR ONE.**
        # `Trade_M` takes `MASTER_ID`; the first version of these checks
        # reported `trade_master.set has no SLAVE_ID` against a perfectly
        # configured master terminal. A warning that cries wolf on a healthy
        # row is how an operator learns to stop reading the column, which
        # costs more than the three real findings beside it are worth.
        #
        # Decided from the data rather than from the terminal's number: a box
        # can put its master anywhere, so `n == "M"` is a convention and not
        # a fact. The preset declaring `MASTER_ID`, or the expert's own name
        # ending `_M`, is what actually says which EA this is.
        is_master_ea = bool(preset.get("MASTER_ID")) or \
            expert.replace("/", "\\").rsplit("\\", 1)[-1].endswith("_M")

        # **THE ROLE IS READ OFF THE FILES, AND IT IS ALSO SETTABLE.** Those
        # are not in tension: `set_role` changes the role by changing the
        # files, so what the panel reports is always what the terminal will
        # actually do on its next start. A role stored in a column beside the
        # files would be a second list to keep in step -- the thing `node_of`
        # avoids -- and it would let the panel claim "slave" about a terminal
        # carrying no expert.
        #
        # `ROLES` is the single source for both directions.
        role = _derive_role(expert, preset, slave_id)

        # **DOES THE TERMINAL'S KEY STILL MATCH THE SERVER'S?** A rotation
        # that updates `tradesync.env` and not this preset leaves the master
        # posting a dead key -- and because the preset is only re-read when
        # the EA attaches, typing the new one into the input box looks like
        # it worked right up until the next restart puts the old one back.
        # Only ever a BOOLEAN leaves this function; neither value does.
        key_in_sync = None
        if is_master_ea:
            want = (os.environ.get("TRADESYNC_MASTER_KEY") or "").strip()
            have = (preset.get("MASTER_KEY") or "").strip()
            if want:
                key_in_sync = hmac.compare_digest(have, want)
                if not key_in_sync:
                    warnings.append(
                        "MASTER_KEY in " + (params or "the preset") +
                        " does not match the server -- this terminal's posts "
                        "are refused, and a restart puts the stale key back "
                        "over anything typed into the EA's input box")

        if is_master_ea:
            if not expert:
                warnings.append(
                    "no Expert= line in startup.ini -- the EA is only "
                    "surviving in the chart profile, and a launcher restart "
                    "brings this terminal back with no expert at all")
            if params and preset_path is not None and not preset_path.is_file():
                warnings.append(
                    f"ExpertParameters={params} does not exist on this "
                    f"terminal -- the master EA would start with its source "
                    f"defaults, including an empty API_URL")
        elif expert and not params:
            warnings.append(
                "no ExpertParameters -- the EA falls back to its source "
                "defaults, so a slave reports as Slave_01 and an unknown "
                "node id is routed nothing")
        elif expert and preset_path is not None and not preset_path.is_file():
            warnings.append(
                f"ExpertParameters={params} does not exist on this terminal "
                f"-- the EA would fall back to its source defaults and report "
                f"as Slave_01, which the router has never heard of")
        elif expert and params and not slave_id:
            warnings.append(
                f"{params} has no SLAVE_ID -- the EA would report as Slave_01")
        if slave_id:
            if slave_id in seen_slave_ids:
                warnings.append(
                    f"SLAVE_ID {slave_id} is also on MT5-{seen_slave_ids[slave_id]} "
                    f"-- two terminals on one node id share routing decisions")
            seen_slave_ids[slave_id] = n
        node = nodes.get(slave_id) if slave_id else None
        account = None
        if node and node.get("account_id") is not None:
            account = accounts.get(int(node["account_id"]))
            if account is not None and conn is not None:
                account = dict(account)
                account["open_positions"] = conn.execute(
                    "SELECT COUNT(*) FROM execution WHERE account_id=? "
                    "AND status='open'", (account["account_id"],)).fetchone()[0]
                account["is_factory"] = fleet.is_factory_account(
                    conn, int(account["account_id"]))
                account["seated"] = conn.execute(
                    "SELECT COUNT(*) FROM occupancy WHERE account_id=? "
                    "AND to_seq IS NULL",
                    (account["account_id"],)).fetchone()[0] > 0

        if _ini_newer_than_process(dir_, pid):
            # **IT SAYS WHAT TO DO ABOUT IT, because the first version did
            # not.** "the change applies at the next restart, not now" is a
            # true sentence that leaves the reader with nothing to press, and
            # a warning nobody can act on is a warning they learn to ignore.
            #
            # Note it is not a FAULT: the terminal is running fine on the
            # configuration it booted with, and the edited file is what it
            # will pick up whenever it next restarts anyway -- a heal, an
            # upgrade, a reboot. Restarting is how you choose WHEN that
            # happens rather than being surprised by it.
            held = ((account or {}).get("open_positions") or 0) if account else 0
            warnings.append(
                "startup.ini was edited after this terminal booted, so it is "
                "still running the OLD configuration. Restart it to apply the "
                "new one"
                + (f" -- but its account holds {held} open position(s), so do "
                   f"that when it is flat" if held else
                   " (its account is flat, so now is a safe time)"))

        busy = _busy.get(n)
        if busy and time.time() - busy["since"] > BUSY_TIMEOUT:
            _busy.pop(n, None)
            busy = None

        out.append({
            "n": n,
            "is_master": n == "M",
            "role": role,
            "key_in_sync": key_in_sync,
            "state": ("running" if pid else
                      "parked" if n in parked else "stopped"),
            "pid": pid,
            "login": ini.get("Login", ""),
            "server": ini.get("Server", ""),
            "symbol": ini.get("Symbol", ""),
            "period": ini.get("Period", ""),
            "expert": expert,
            "expert_installed": _expert_installed(dir_, expert),
            "params": params,
            "slave_id": slave_id,
            "has_password": bool(ini.get("_has_password")),
            "node": node,
            "account": account,
            "busy": busy["action"] if busy else None,
            "warnings": warnings,
        })

    try:
        # AttributeError as well as OSError: `getloadavg` does not EXIST on
        # Windows. The control plane is Linux and always will be, but the
        # tests run on the developer's box and a check suite that cannot
        # import this module is a check suite that stops covering it.
        load = os.getloadavg()
    except (OSError, AttributeError):
        load = (0.0, 0.0, 0.0)
    cores = os.cpu_count() or 1
    running = sum(1 for t in out if t["state"] == "running")
    return {
        "terminals": out,
        # **A BUDGET, NOT A COUNT.** Measured on the live box: ~0.35 of load
        # per running terminal on 2 vCPU. Three sit at ~1.05; past ~2.0 they
        # start missing polls, which reads as a copier bug rather than as a
        # full machine. Two per core is the line that comes out of that.
        "load": [round(x, 2) for x in load],
        "cores": cores,
        "running": running,
        "budget": cores * 2,
        "experts_available": sorted({
            str(p.relative_to(DRIVE_C / "MT5-1" / "MQL5" / "Experts")
                ).replace("/", "\\")[:-4]
            for p in (DRIVE_C / "MT5-1" / "MQL5" / "Experts").rglob("Trade_*.ex5")
        }) if (DRIVE_C / "MT5-1").is_dir() else [],
    }


# ---------------------------------------------------------------------------
# acting
# ---------------------------------------------------------------------------

#: A terminal id is `3` or `M`. Everything that reaches a shell is checked
#: against this first -- these values become path components and arguments.
# ---------------------------------------------------------------- roles
#
# **WHAT A TERMINAL IS, AS DATA.** A role is not a label stored beside the
# terminal -- it is a shape its files take, and this table is the only place
# that shape is written down. Both directions read it: `_derive_role` asks
# which entry the files on disk match, and `set_role` makes the files match an
# entry. One table, so the panel can never name a role the setter cannot
# produce, and a FOURTH role is one dict entry rather than a new code path in
# two places.
#
# `expert: None` is the hedge terminal and is a real role, not an absence.
# The hedge is Python driving MT5 over the `MetaTrader5` package, so having no
# expert IS its configuration -- see the 20 Nov 2026 incident in CLAUDE.md,
# where a missing `Expert=` was read as a fault and "fixed".
ROLES: dict[str, dict] = {
    "slave": {
        "label": "slave",
        "note": "copies the master -- reaches the API on loopback",
        "expert": "Trade_S",
        "preset": "trade_slave.set",
        "id_key": "SLAVE_ID",
        "id_flag": "--slave-id",
        "id_label": "node id",
        "id_hint": "the id the router addresses this terminal by, e.g. "
                   "Slave_FN_P2. It travels as X-Node-Id; an unknown one is "
                   "routed nothing.",
        "api_url": "loopback",
        "wants_key": False,
    },
    "master": {
        "label": "master",
        "note": "the signal source -- posts over the public domain",
        "expert": "Trade_M",
        "preset": "trade_master.set",
        "id_key": "MASTER_ID",
        "id_flag": "--master-id",
        "id_label": "master id",
        "id_hint": "a name for the signal source, e.g. Master_01.",
        "api_url": "domain",
        "wants_key": True,
    },
    "hedge": {
        "label": "hedge",
        "note": "carries no expert, which is correct for a hedge",
        "expert": None,
        "preset": None,
        "id_key": None,
        "id_flag": None,
        "id_label": None,
        "id_hint": None,
        "api_url": None,
        "wants_key": False,
    },
}

LOOPBACK_URL = "http://127.0.0.1:8080"


def _role_api_url(role: str) -> tuple[str, str]:
    """Resolve a role's API_URL, or say why it cannot be resolved.

    A slave is LOOPBACK and deliberately not the domain: those endpoints
    never leave the box and Caddy answers 403 from outside, so a slave
    pointed at the domain fails -- loudly, but it still fails.

    A master is off-box, so it needs the real domain. If nothing on the
    server declares one, this REFUSES rather than guessing: a master with a
    wrong API_URL starts, logs in, attaches, and posts nothing anywhere.
    """
    kind = ROLES.get(role, {}).get("api_url")
    if kind == "loopback":
        return LOOPBACK_URL, ""
    if kind == "domain":
        url = (os.environ.get("TRADESYNC_DASHBOARD_URL")
               or os.environ.get("TRADESYNC_PUBLIC_URL") or "").strip()
        if not url:
            return "", ("this server does not declare its public domain "
                        "(TRADESYNC_DASHBOARD_URL), and a master must post to "
                        "the domain rather than to loopback")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return url.rstrip("/"), ""
    return "", ""


def _derive_role(expert: str, preset: dict, slave_id: str) -> str:
    """Which ROLES entry do the files on disk match?

    Decided from the data and never from the terminal's number: a box can put
    its master anywhere, so `n == "M"` is a convention and not a fact.

    The order matters. An identity key in the preset is the strongest signal,
    because it is what the EA actually reports as. The expert's own filename
    suffix is next. No expert at all is the hedge role.
    """
    base = expert.replace("/", "\\").rsplit("\\", 1)[-1]
    stem = base[:-4] if base.lower().endswith(".ex5") else base
    for name, spec in ROLES.items():
        if spec["id_key"] and preset.get(spec["id_key"]):
            return name
    if not expert:
        return "hedge"
    for name, spec in ROLES.items():
        want = spec["expert"]
        if want and stem.endswith(want[-2:]):   # _S / _M
            return name
    if slave_id:
        return "slave"
    return "unknown"


SAFE_N = re.compile(r"^(?:[0-9]{1,3}|M)$")
SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
#: A broker server name is the one field that legitimately holds spaces --
#: "FundedNext-Server 2" is exactly how the terminal spells it, and getting it
#: wrong is a login failure. So it is checked rather than tightened: no shell
#: metacharacters, no quotes, no newlines. Nothing here reaches a shell as a
#: string anyway (`subprocess` takes a list), but a value that ends up in an
#: ini file should still not be able to carry a line break into it.
SAFE_SERVER = re.compile(r"^[A-Za-z0-9 ._\-]{1,64}$")


def _run(args: list[str], stdin: str | None = None, timeout: float = 180.0) -> dict:
    try:
        done = subprocess.run(
            [MT5, *args], input=stdin, capture_output=True, text=True,
            timeout=timeout)
    except FileNotFoundError:
        return {"ok": False, "error": f"{MT5} is not installed on this host"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"mt5 {' '.join(args)} timed out"}
    return {"ok": done.returncode == 0, "code": done.returncode,
            "out": (done.stdout or "") + (done.stderr or "")}


def _mark(n: str, action: str | None) -> None:
    if action is None:
        _busy.pop(n, None)
    else:
        _busy[n] = {"action": action, "since": time.time()}


def run_action(n: str, args: list[str], label: str,
               stdin: str | None = None) -> dict:
    """One `mt5` call, with the terminal marked busy while it runs."""
    if not SAFE_N.match(n):
        return {"ok": False, "error": f"not a terminal id: {n!r}"}
    _mark(n, label)
    try:
        return _run(args, stdin=stdin)
    finally:
        _mark(n, None)


def set_password(n: str, password: str) -> dict:
    """Store a terminal's broker password.

    **IT GOES IN ON STDIN AND NOT AS AN ARGUMENT.** `mt5 setpass` reads it
    with `read -r`, so piping works -- and arguments are visible in `ps` to
    every process on the box, which is the whole reason that command was
    written to prompt in the first place. It lands in a root-owned 0600
    `startup.ini` and is never read back by anything here.

    The value is not logged, not audited, not echoed and not returned. The
    caller must keep it out of its own audit payload too.
    """
    if not SAFE_N.match(n):
        return {"ok": False, "error": f"not a terminal id: {n!r}"}
    if not password:
        return {"ok": False, "error": "no password given"}
    # A trailing newline is what `read -r` waits for.
    return run_action(n, ["setpass", n], "setpass", stdin=password + "\n")


def role_plan(n: str, role: str, ident: str = "") -> dict:
    """What `set_role` WOULD write, without writing it.

    The dialog shows this before it asks, because "make MT5-2 a slave" is
    three file changes on a live trading box and the operator should see them
    spelled out rather than trust a word. It also carries the warning for the
    one transition that has already caused real damage here.
    """
    spec = ROLES.get(role)
    if spec is None:
        return {"ok": False, "error": f"not a role: {role!r}"}
    row = next((r for r in snapshot()["terminals"] if r["n"] == str(n)), None)
    if row is None:
        return {"ok": False, "error": f"no such terminal: MT5-{n}"}

    api_url, why = _role_api_url(role)
    steps: list[str] = []
    if spec["preset"]:
        steps.append(f"write MQL5\\Presets\\{spec['preset']} with "
                     f"{spec['id_key']}={ident or '<id>'} and API_URL={api_url}")
        steps.append(f"point startup.ini at Expert={spec['expert']} and "
                     f"ExpertParameters={spec['preset']}")
    else:
        steps.append("remove Expert= and ExpertParameters= from startup.ini, "
                     "so the terminal attaches no expert at all")
    if spec["wants_key"]:
        steps.append("leave MASTER_KEY empty -- set it with "
                     "“Sync from the server”, which never puts the "
                     "key on a command line")

    # **ATTACHING AN EA WHERE THERE WAS NONE IS THE DANGEROUS DIRECTION.**
    # On 20 Nov 2026 a missing `Expert=` on the hedge broker's terminal was
    # read as a fault and "fixed", which loaded `Trade_S` beside the hedge
    # agent's own XAU positions -- and the slave EA's duplicate-guard ADOPTS
    # positions it believes it opened. It is allowed, because an operator
    # repurposing a box is a real need, but it is never a side effect: the
    # dialog has to carry this sentence and the caller has to confirm it.
    warning = ""
    if row["role"] == "hedge" and spec["expert"]:
        warning = (
            f"MT5-{n} currently carries NO expert, which is how a hedge "
            f"terminal is meant to look -- the hedge is Python driving MT5, "
            f"not an EA on a chart. Attaching {spec['expert']} here is the "
            f"exact change that broke this fleet on 20 Nov 2026: the slave "
            f"EA's duplicate-guard adopts positions it believes it opened, "
            f"and the hedge agent's own positions are sitting on this "
            f"account. Only do this if this terminal is no longer hedging.")
    elif row["role"] != "hedge" and not spec["expert"]:
        warning = (
            f"MT5-{n} will attach no expert at all and stop copying. Its "
            f"account, its seat and its history are untouched -- but nothing "
            f"will be traded on it until it is given a role again.")

    return {"ok": True, "n": str(n), "from": row["role"], "to": role,
            "steps": steps, "warning": warning,
            "needs_ident": bool(spec["id_key"]),
            "ident_label": spec["id_label"], "ident_hint": spec["id_hint"],
            "ident_current": row.get("slave_id") or "",
            "blocked": why, "running": row["state"] == "running"}


def set_role(n: str, role: str, ident: str = "", confirm: bool = False) -> dict:
    """Make a terminal's files match a role.

    **THE ROLE IS THE ACT, NOT A LABEL.** There is no column to set: being a
    slave IS carrying `Trade_S` with a `SLAVE_ID`, and being a hedge IS
    carrying no expert. So this writes the preset and the ini, in that order
    -- `writeini --params` has to name a file that already exists, or the EA
    falls back to its source defaults and reports as `Slave_01`, which the
    router has never heard of and routes nothing to, silently.

    Everything it needs beyond the role comes off the terminal it is already:
    the login, the server, the symbol and the period are preserved, because
    changing what a terminal RUNS is not a reason to log it out.

    Latent by design. A running terminal keeps the configuration it booted
    with, so this takes effect on restart and the result says so.
    """
    if not SAFE_N.match(n):
        return {"ok": False, "error": f"not a terminal id: {n!r}"}
    plan = role_plan(n, role, ident)
    if not plan.get("ok"):
        return plan
    if plan["blocked"]:
        return {"ok": False, "error": plan["blocked"]}
    if plan["warning"] and not confirm:
        return {"ok": False, "needs_confirm": True,
                "warning": plan["warning"], "plan": plan,
                "error": "this change needs to be confirmed"}

    spec = ROLES[role]
    if spec["id_key"] and not ident:
        return {"ok": False,
                "error": f"a {role} needs its {spec['id_label']}"}
    if ident and not SAFE_ID.match(ident):
        return {"ok": False, "error": f"not a usable id: {ident!r}"}

    row = next((r for r in snapshot()["terminals"] if r["n"] == str(n)), None)
    login = (row or {}).get("login", "")
    server = (row or {}).get("server", "")
    if not login or not server:
        return {"ok": False,
                "error": f"MT5-{n} has no login yet -- configure it first, "
                         f"because writing its startup.ini needs one"}
    symbol = (row or {}).get("symbol") or "XAUUSD"
    period = (row or {}).get("period") or "H1"
    api_url, _ = _role_api_url(role)

    steps = []
    if spec["preset"]:
        args = ["preset", str(n), spec["id_flag"], ident,
                "--name", spec["preset"]]
        if api_url:
            args += ["--api-url", api_url]
        got = run_action(str(n), args, "role")
        steps.append({"step": "preset", **got})
        if not got["ok"]:
            # `mt5 preset` refuses an id another terminal already uses, and
            # that refusal must stop the whole thing: writing the ini anyway
            # would point this terminal at somebody else's node.
            return {"ok": False, "steps": steps,
                    "error": got.get("out") or got.get("error")}

    args = ["writeini", str(n), "--login", login, "--server", server,
            "--symbol", symbol, "--period", period]
    if spec["expert"]:
        args += ["--expert", spec["expert"], "--params", spec["preset"]]
    got = run_action(str(n), args, "role")
    steps.append({"step": "writeini", **got})

    return {"ok": got["ok"], "steps": steps, "from": plan["from"],
            "to": role, "latent": plan["running"],
            "out": got.get("out", ""),
            "note": ("This terminal is RUNNING and keeps the role it booted "
                     "with until it is restarted."
                     if plan["running"] else None)}


def set_master_key(n: str, key: str = "", from_server: bool = False) -> dict:
    """Write a master terminal's `MASTER_KEY` into its preset.

    **ON STDIN, NEVER AS AN ARGUMENT**, for the reason `set_password` gives:
    arguments are visible in `ps` to every process on the box.

    `from_server=True` is the path worth using. The server copies its OWN
    `TRADESYNC_MASTER_KEY` into the preset, so the key never reaches the
    browser, never crosses the wire and never sits in a form field -- and it
    cannot be mistyped. A key is only passed in when the operator is setting
    one the server does not have yet.

    Like the password, the value is not logged, not echoed, not returned, and
    must be kept out of the caller's audit payload: `safety.audit` feeds the
    Telegram channel.

    It takes effect when the EA next ATTACHES, which means a restart. That is
    deliberately not done here -- restarting the master drops the signal feed
    for every slave downstream, and that is the operator's call.
    """
    if not SAFE_N.match(n):
        return {"ok": False, "error": f"not a terminal id: {n!r}"}
    if from_server:
        key = (os.environ.get("TRADESYNC_MASTER_KEY") or "").strip()
        if not key:
            return {"ok": False,
                    "error": "TRADESYNC_MASTER_KEY is not set on the server, "
                             "so there is nothing to copy"}
    key = (key or "").strip()
    if not key:
        return {"ok": False, "error": "no key given"}
    if any(c.isspace() for c in key):
        return {"ok": False, "error": "a key cannot contain whitespace"}
    return run_action(n, ["setkey", n], "setkey", stdin=key + "\n")
