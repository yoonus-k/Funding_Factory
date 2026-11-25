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

        # **THE ROLE IS DERIVED, NEVER STORED.** A column an operator can set
        # independently of the files is a second list to keep in step -- the
        # same reason `node_of()` reads the preset rather than a table here.
        # A terminal IS what its expert and preset make it, so the panel
        # reports that and an edit goes through `writeini`, which is the act
        # that actually changes it.
        #
        # No expert at all is the HEDGE terminal and is correct: the hedge is
        # Python driving MT5 over the `MetaTrader5` package, not an expert on
        # a chart. Reading that as a fault once attached `Trade_S` to the
        # hedge broker's terminal.
        if is_master_ea:
            role = "master"
        elif not expert:
            role = "hedge"
        elif expert.replace("/", "\\").rsplit("\\", 1)[-1].endswith("_S") \
                or slave_id:
            role = "slave"
        else:
            role = "unknown"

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
