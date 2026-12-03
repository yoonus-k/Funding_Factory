r"""Make the box agree with the database.

A factory lineage names ONE broker account, and four places have to say the
same thing about it:

    prop_account.broker_login    the database -- the only one the operator
                                 edits, from the dashboard
    C:\MT5-N\startup.ini         what the terminal logs ITSELF into
    agents/prop.yaml             the login the prop agent asserts it attached to
    agents/.setup.json           what the setup window writes back on its next
                                 save

Three of those were edited by hand, over SSH, by a developer -- every time an
account was swapped, which in a system whose whole purpose is to run account
after account is a permanent tax on the one operation it exists to perform.
This module writes them from the one the operator actually controls.

**THE INI IS THE ONE PEOPLE FORGET.** `/usr/local/bin/mt5 start` launches every
terminal as

    wine "C:\MT5-N\terminal64.exe" /portable "/config:C:\MT5-N\startup.ini"

so the credentials in that file are not a convenience for the first launch:
they are the account the terminal **will be on after the next restart**, every
restart, for ever. Logging a terminal in by hand over VNC therefore holds until
something restarts it and then silently reverts -- and `tradesync-heal`
restarts terminals unattended, at night, with nobody watching.

**NOTHING HERE REGENERATES A FILE.** Every write is a line-for-line
substitution of the named keys, leaving comments, ordering, indentation and
every other key exactly as they were. That is not fastidiousness, it is the
lesson of `agents/prop.yaml.clobbered-1857`, still on the VPS: on 11 November a
writer rebuilt that file from the fields one window happened to know about and
dropped `attach_only: true` doing it. The agent then passed credentials to
`mt5.initialize`, which does not authenticate a caller -- it **re-logs the
terminal** -- so every agent start logged a live prop account out of its
broker. A substitution cannot lose a key it was not told about.

**THE PASSWORD IS USED AND DROPPED.** It is written into one root-only file and
held nowhere else: not in the database, not in an audit row, not in a return
value, not in a log line, not in an exception message. `terminals()` reads
`Login=` and `Server=` out of those same inis and deliberately does not read
the line between them -- it reports only WHETHER a password is set.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from tradesync.live.db import now

__all__ = ["on_fleet_host", "terminals", "wire_from_account",
           "FleetHostError", "WiringRefused"]

#: The Wine prefix the fleet lives in. The agents run INSIDE it, so every path
#: they are given has to be spelled the way Windows sees it -- `C:\MT5-1\...`
#: and not the unix path -- while everything in this module is doing ordinary
#: file IO from the Linux side. Both spellings appear below on purpose.
WINE_C = Path("/root/.wine/drive_c")
AGENTS = WINE_C / "FundingFactory" / "agents"
MT5_CLI = Path("/usr/local/bin/mt5")

UNITS = {"prop": "prop-hedge-prop.service", "hedge": "prop-hedge-hedge.service"}

#: How long to wait for a restarted terminal to come up ON THE NEW ACCOUNT.
#:
#: Wine plus MT5's splash plus a broker login takes ten to twenty seconds -- the
#: `mt5` script itself allows ninety for the window to map -- and then the agent
#: has to attach, assert the login and heartbeat. So this is bounded rather than
#: generous: the caller is a button press on a dialog, and "not confirmed yet,
#: watch the status row" beats a request that hangs until a proxy kills it.
VERIFY_BUDGET_SECONDS = 40.0
VERIFY_EVERY_SECONDS = 2.5

#: Long enough for `mt5 restart N`, which stops the terminal, sleeps 5, starts
#: it and then WAITS for the window to map (WINDOW_TIMEOUT=90 in that script).
MT5_TIMEOUT_SECONDS = 180
SYSTEMCTL_TIMEOUT_SECONDS = 60


class FleetHostError(RuntimeError):
    """This is not the fleet VPS, so there is nothing here to wire."""


class WiringRefused(RuntimeError):
    """A precondition failed. The message is written to be shown to a person."""


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_LOGIN = re.compile(r"^Login=(.*)$", re.MULTILINE)
_SERVER = re.compile(r"^Server=(.*)$", re.MULTILINE)
_PASSWORD = re.compile(r"^Password=(.*)$", re.MULTILINE)
_EXPERT = re.compile(r"^Expert=(.*)$", re.MULTILINE)


def on_fleet_host() -> bool:
    """True on the VPS that holds the terminals.

    Everything in this module is a no-op anywhere else, and the dashboard runs
    on the operator's PC against a copy of the database as well -- where the
    buttons must be absent rather than broken.
    """
    return WINE_C.is_dir() and AGENTS.is_dir() and MT5_CLI.exists()


def _ini(name: str) -> Path:
    return WINE_C / name / "startup.ini"


def _squash(name: str) -> str:
    """A server name with its spacing and case thrown away."""
    return re.sub(r"\s+", "", (name or "")).casefold()


def known_servers() -> list[str]:
    """Every broker server name a terminal on this box is actually using.

    **THE SPELLING OF THIS STRING HAS NOW COST TWO INCIDENTS.** MT5 looks a
    server up by exact name; `FundedNext-Server2` is not `FundedNext-Server 2`,
    and a name it cannot find produces no error it can report -- it cannot
    resolve an access point, so it never attempts a login and simply sits on
    the dialog. The terminal log shows a clean startup and no login line at
    all, which reads like a hung terminal rather than a typo.

    11 Nov: the setup window wrote the unspaced form into prop.yaml and every
    agent start logged a live prop account out of its broker. 17 Nov: the same
    string was typed into the purchase dialog for account 2, so the terminal
    restarted, came up, loaded its EA and never logged in.

    The box already knows the right spellings -- they are in the inis of the
    terminals that are working. So this is the correction table, and
    `wire_from_account` uses it rather than warning in a hint and hoping.
    """
    seen: dict[str, str] = {}
    for t in terminals():
        if t["server"]:
            seen.setdefault(_squash(t["server"]), t["server"])
    return sorted(seen.values())


def resolve_server(name: str) -> tuple[str, str]:
    """`(spelling_to_use, note)`.

    An exact match passes through. A match once spaces and case are ignored is
    CORRECTED to the spelling the terminal knows, because there is no other
    thing the operator could have meant. A name nothing on the box uses is left
    alone -- a genuinely new broker has to be possible -- but it is said out
    loud in the step list, because "no terminal here has ever used this name"
    is the one sentence that would have explained both incidents in seconds.
    """
    want = (name or "").strip()
    table = {_squash(s): s for s in known_servers()}
    exact = {s for s in table.values()}
    if want in exact:
        return want, ""
    fixed = table.get(_squash(want))
    if fixed:
        return fixed, (f"server name corrected to {fixed!r} -- the spelling "
                       f"{want!r} is not the one MT5 resolves, and a name it "
                       f"cannot find means it never attempts a login")
    return want, (f"no terminal on this box uses the server name {want!r} "
                  f"(they use: {', '.join(sorted(exact)) or 'none'}). If that "
                  f"is a new broker it is fine; if it is a typo the terminal "
                  f"will come up and never log in")


def _one(pattern: re.Pattern[str], text: str) -> str:
    found = pattern.search(text)
    return (found.group(1) or "").strip() if found else ""


def terminals() -> list[dict]:
    """Every MT5-N on this box and what it is logged into.

    The dropdown behind the purchase dialog. Deliberately includes the ones
    carrying other people's accounts: picking a terminal that is already
    running an FTMO slave is a mistake worth being able to SEE rather than one
    to be protected from, since the operator is the only one who knows which
    of these is spare.

    Reads `Login=` and `Server=`, and reports the password only as a yes/no.
    """
    if not on_fleet_host():
        return []
    out: list[dict] = []
    for folder in sorted(WINE_C.glob("MT5-*")):
        ini = folder / "startup.ini"
        if not (folder / "terminal64.exe").is_file():
            continue
        text = ""
        try:
            text = ini.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        expert = _one(_EXPERT, text)
        out.append({
            "terminal": folder.name,
            # **THE MASTER IS A SIGNAL SOURCE, NOT A DESTINATION**, and it is
            # on this box: `MT5-M` carries `the reference architecture\Trade_M` and registers as
            # `Master_VPS`. Pointing the factory at it would log the thing that
            # produces every signal out of its own broker, unattended, and the
            # fleet would sit perfectly healthy with nothing to copy. Reported
            # so the picker can say so, and refused in `wire_from_account` --
            # the same two-places treatment `fleet.bind_node` gives the same
            # mistake.
            "is_master": expert.endswith("Trade_M") or folder.name == "MT5-M",
            # The Windows spelling, because this value goes into prop.yaml and
            # is read by a process running inside the prefix.
            "path": f"C:\\{folder.name}\\terminal64.exe",
            "login": _one(_LOGIN, text),
            "server": _one(_SERVER, text),
            # Which EA this terminal comes back carrying. `[StartUp]` attaches
            # exactly one, so this is the whole answer.
            "expert": expert,
            "has_password": bool(_one(_PASSWORD, text)),
            "has_ini": ini.is_file(),
        })
    return out


# ---------------------------------------------------------------------------
# Writing -- substitution only, never regeneration
# ---------------------------------------------------------------------------

def _replace_atomically(path: Path, text: str, mode: int = 0o600) -> None:
    """Write `text` over `path` without ever leaving it half-written.

    A terminal reading a truncated startup.ini comes up logged into nothing,
    and the agent then asserts against a file that no longer says what it said
    a moment ago. Same directory for the temp file, so `os.replace` is atomic
    rather than a copy across filesystems.
    """
    tmp = path.with_suffix(path.suffix + ".new")
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _sub_or_raise(pattern: re.Pattern[str], build, text: str,
                  what: str, where: Path) -> str:
    """Substitute exactly one line, or refuse.

    `build` is a FUNCTION of the match, not a replacement string, and that is
    not a style choice: these replacements carry Windows paths
    (`C:\\MT5-1\\terminal64.exe`) and the yaml ones need a backreference for the
    indentation. In a template string every one of those backslashes is an
    escape waiting to be misread -- and a path that happened to contain `\\1`
    would expand to a capture group. A function's return value is taken
    literally, so there is nothing to escape and nothing to get wrong.

    `re.sub` answering "0 replacements" is how a config write silently does
    nothing, which is worse than failing: the operator would be told the
    account moved while the file still said otherwise.
    """
    new, count = pattern.subn(build, text, count=1)
    if count != 1:
        raise WiringRefused(
            f"{where.name} has no {what} line to change -- it is not the file "
            f"this expects, so nothing was written. Check {where}")
    return new


def write_startup_ini(name: str, login: str, server: str,
                      password: str | None) -> str:
    """Point a terminal's own auto-login at an account.

    `password` of None leaves the stored one alone, which is what a
    re-wire wants: the credentials have not changed, only which terminal or
    which login the factory is using.
    """
    ini = _ini(name)
    if not ini.is_file():
        raise WiringRefused(
            f"{name} has no startup.ini, so it does not log itself in and "
            f"this cannot point it anywhere. Run the fleet installer for it.")
    text = ini.read_text(encoding="utf-8", errors="replace")
    if "[Common]" not in text:
        raise WiringRefused(f"{name}/startup.ini has no [Common] block")
    text = _sub_or_raise(_LOGIN, lambda _m: f"Login={login}", text,
                         "Login=", ini)
    text = _sub_or_raise(_SERVER, lambda _m: f"Server={server}", text,
                         "Server=", ini)
    if password:
        text = _sub_or_raise(_PASSWORD, lambda _m: f"Password={password}",
                             text, "Password=", ini)
    _replace_atomically(ini, text)
    return str(ini)


#: `  terminal_path:` and `  login:`, INDENTED -- they live under `terminal:`.
#: Anchored on the two spaces so a top-level key of the same name could never
#: be hit by accident.
_YAML_PATH = re.compile(r"^(\s+)terminal_path:[^\n]*$", re.MULTILINE)
_YAML_LOGIN = re.compile(r"^(\s+)login:[^\n]*$", re.MULTILINE)


def set_agent_terminal(role: str, terminal_path: str, login: str) -> str:
    """Move the agent's attach assertion to a new terminal and login.

    **The assertion is the point and it is kept.** `session.connect()` refuses
    to open at all when the terminal is holding a different account from the
    one configured, which is what stops an agent reporting healthy while
    watching yesterday's demo. Making it `auto` would have removed this
    function and the safety with it; writing it from the database removes only
    the SSH session.
    """
    cfg = AGENTS / f"{role}.yaml"
    if not cfg.is_file():
        raise WiringRefused(f"no agents/{role}.yaml on this box")
    text = cfg.read_text(encoding="utf-8")
    text = _sub_or_raise(
        _YAML_PATH, lambda m: f"{m.group(1)}terminal_path: {terminal_path}",
        text, "terminal_path:", cfg)
    text = _sub_or_raise(
        _YAML_LOGIN, lambda m: f"{m.group(1)}login: {login}",
        text, "login:", cfg)
    _replace_atomically(cfg, text, mode=0o644)
    return str(cfg)


def sync_setup_json(prefix: str, terminal_path: str, login: str,
                    server: str) -> str | None:
    """Keep the setup window's remembered fields in step.

    **THE SECOND WRITER HAS TO BE TOLD.** `agents/.setup.json` is what that
    window reopens with, and Save writes those values back into the yaml -- so
    a swap done here and not recorded here leaves a loaded gun: open the
    window for anything at all, press Save, and the agent is pointed back at
    the previous account.

    Measured on this box while building this: `.setup.json` held
    `p_server: FundedNext-Server2` -- no space -- which is the exact string
    from the 11 November clobber, still sitting there ready to be saved again.

    Best-effort: a missing or unreadable file is not a reason to fail a swap
    that has already succeeded everywhere that matters.
    """
    state = AGENTS / ".setup.json"
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
    except (OSError, ValueError):
        return None
    data[f"{prefix}_path"] = terminal_path
    data[f"{prefix}_login"] = str(login)
    data[f"{prefix}_server"] = server
    try:
        _replace_atomically(state, json.dumps(data, indent=2) + "\n", mode=0o600)
    except OSError:
        return None
    return str(state)


# ---------------------------------------------------------------------------
# Restarting
# ---------------------------------------------------------------------------

def _run(argv: list[str], timeout: int) -> tuple[bool, str]:
    """Run a command and return (ok, last useful line).

    Never raises on a non-zero exit: every caller here wants to report the
    failure as a step that did not happen, in a list of steps, rather than
    abandon a half-wired box with a traceback.
    """
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    except OSError as error:
        return False, str(error)
    blob = ((done.stdout or "") + "\n" + (done.stderr or "")).strip()
    tail = [line for line in blob.splitlines() if line.strip()][-1:] or [""]
    return done.returncode == 0, tail[0][:300]


def _terminal_running(name: str) -> bool:
    """Is this terminal's process actually up right now?

    The success signal for a restart, instead of the launcher's exit code.
    `systemd-run --wait` reports the exit of the wrapper, the script backgrounds
    the terminal and waits for its window, and a terminal can be running while
    some later step of that script grumbles. What the caller asked was "is it
    up", so that is what gets measured.
    """
    ok, _ = _run(["pgrep", "-f", rf"{name}\\terminal64\.exe"], 15)
    return ok


def restart_terminal(name: str) -> tuple[bool, str]:
    r"""`mt5 restart N`, in a transient unit of its own.

    **A TERMINAL STARTED FROM THIS PROCESS INHERITS THIS PROCESS'S CGROUP, AND
    DIES WITH IT.** This runs inside `tradesync.service`, so the first version
    of this function put MT5-1 in `/system.slice/tradesync.service` -- and
    `systemctl restart tradesync`, which every single deploy does, kills that
    cgroup entire. Measured on 17 Nov 2026: the terminal was wired to account
    2, authorised on FundedNext-Server 2 at 16:54:49, trading enabled, hedging
    mode, 97 symbols. The deploy eight minutes later stopped tradesync at
    16:57:09 and took the terminal with it, leaving no shutdown line in the
    terminal's own log and an agent retrying against a terminal that was simply
    gone. `setsid` does not help: it detaches a session, not a cgroup.

    So systemd starts it instead, in `mt5-wire-N-<stamp>.service`, with
    `KillMode=process` -- when that transient unit finishes, only the wrapper
    is signalled and the terminal it left behind is not. Verified by restarting
    tradesync afterwards: same pid, agent still attached.

    The unit name carries a timestamp because an inactive unit of the same name
    that has not been garbage-collected yet makes `systemd-run` refuse outright.

    DISPLAY is left unset on purpose. That script discovers the live X session
    itself -- `current_display()`, with an explicit branch for being called from
    a session that has none -- and a DISPLAY we guessed would override the one
    it found. A terminal draws into whichever session started it and cannot be
    moved afterwards, so getting this wrong strands the window where nobody can
    see it.
    """
    number = name.split("-", 1)[-1]
    argv = [str(MT5_CLI), "restart", number]
    if Path("/usr/bin/systemd-run").exists():
        argv = [
            "systemd-run", "--collect", "--wait", "--quiet",
            f"--unit=mt5-wire-{number}-{int(time.time())}",
            "--property=Type=oneshot",
            "--property=KillMode=process",
            f"--property=TimeoutStartSec={MT5_TIMEOUT_SECONDS}",
        ] + argv
    _, said = _run(argv, MT5_TIMEOUT_SECONDS + 30)
    # The process, not the exit code. See `_terminal_running`.
    if _terminal_running(name):
        return True, said or f"{name} is running"
    return False, said or f"{name} did not come up"


def restart_agent(role: str = "prop") -> tuple[bool, str]:
    """The yaml is read at startup only, so the assertion moves on a restart."""
    return _run(["systemctl", "restart", UNITS[role]],
                SYSTEMCTL_TIMEOUT_SECONDS)


# ---------------------------------------------------------------------------
# Verifying
# ---------------------------------------------------------------------------

def _seen_login(conn: sqlite3.Connection, want="") -> tuple[str, bool]:
    """What the prop agent says it is attached to, and whether its session is up."""
    rows = conn.execute(
        "SELECT session_alive, facts FROM factory_heartbeat WHERE role='prop' "
        "ORDER BY last_ping DESC").fetchall()
    if not rows:
        return "", False
    # Several prop agents report; the one on the login we asked for is the
    # answer, and only failing that whoever spoke last.
    row = next((r for r in rows if want and
                f'"broker_login": {want}' in (r["facts"] or "")
                or want and f'"broker_login": "{want}"' in (r["facts"] or "")),
               rows[0])
    try:
        facts = json.loads(row["facts"] or "{}")
    except (ValueError, TypeError):
        facts = {}
    return str(facts.get("broker_login") or "").strip(), bool(row["session_alive"])


def _verify(open_conn, want: str) -> dict:
    """Wait for the agent to report the account we just pointed it at.

    `open_conn` is a zero-argument callable returning a context-managed
    connection, and it is called FRESH on every poll for the reason that
    matters here: this function sleeps for up to forty seconds, and holding a
    SQLite connection across that would keep a transaction -- and on a write
    connection, a lock -- open while the agents are trying to heartbeat into
    the same file.
    """
    deadline = time.monotonic() + VERIFY_BUDGET_SECONDS
    saw, alive = "", False
    while time.monotonic() < deadline:
        time.sleep(VERIFY_EVERY_SECONDS)
        try:
            with open_conn() as conn:
                saw, alive = _seen_login(conn, want)
        except Exception:                                  # noqa: BLE001
            continue
        if alive and saw == str(want):
            return {"verified": True, "saw": saw,
                    "why": f"the prop agent is attached to {saw}"}
    if saw and saw != str(want):
        why = (f"the terminal came back on {saw}, not {want}. If that is the "
               f"account it was on before, the login or the password in the "
               f"ini is being refused by the broker -- re-enter them")
    elif not alive:
        why = ("the agent is running but its terminal session is not open. A "
               "terminal sitting on a login dialog is what a wrong password "
               "looks like from here -- re-enter it")
    else:
        why = ("no heartbeat reported the new login inside "
               f"{VERIFY_BUDGET_SECONDS:.0f}s. It may still be coming up; the "
               f"Factory tab shows the live answer")
    return {"verified": False, "saw": saw, "why": why}


# ---------------------------------------------------------------------------
# The whole phase
# ---------------------------------------------------------------------------

def _open_pairs(conn: sqlite3.Connection) -> int:
    """Hedge pairs still open on any live factory account.

    **THE ONE REASON TO REFUSE.** Everything below restarts a terminal and an
    agent. Doing that while a pair is open drops the prop leg's watcher and the
    hedge's mirror mid-flight, which is the single state the pairing invariant
    exists to forbid. A freshly bought lineage has none, so the operator will
    never meet this on a purchase -- it is here for the pass case and the retry
    button.
    """
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM hedge_position p "
            "  JOIN prop_account a USING (account_id) "
            " WHERE p.closed_at IS NULL AND a.closed_at IS NULL").fetchone()[0])
    except sqlite3.Error:
        return 0


def wire_from_account(open_conn, account_id: int, *,
                      terminal: str, password: str | None = None,
                      role: str = "prop", force: bool = False) -> dict:
    """Point `terminal` at this account's broker login, and restart into it.

    The login and the server come off `prop_account` -- the database is the
    source of truth and this function never takes them as arguments, so the
    four places cannot be given four different answers. Only the password,
    which is nowhere in the database by design, is passed in.

    **NO CALLER'S CONNECTION, ON PURPOSE.** `open_conn` is a zero-argument
    callable returning a context-managed connection, and every read here opens
    a short one of its own. This function restarts a terminal and then waits up
    to forty seconds for a heartbeat: borrowing the caller's connection would
    hold a transaction -- on a write connection, a lock on the database file --
    across the whole wait, while the agents whose heartbeat it is waiting for
    are trying to write to it. That is a deadlock with a timeout for a
    disguise.

    Returns a step list rather than raising, because by the time this runs the
    purchase is COMMITTED: the fee really left the card and the lineage really
    exists. A half-wired box is recoverable and is reported as such; an
    exception that loses which of five steps succeeded is not.
    """
    if not on_fleet_host():
        raise FleetHostError(
            "this dashboard is not running on the fleet VPS, so there are no "
            "terminals here to point at an account")

    with open_conn() as conn:
        row = conn.execute(
            "SELECT broker_login, broker_server FROM prop_account "
            "WHERE account_id=?", (account_id,)).fetchone()
        pairs = 0 if force else _open_pairs(conn)
    if row is None:
        raise WiringRefused(f"no account {account_id}")
    login = str(row["broker_login"] or "").strip()
    server = str(row["broker_server"] or "").strip()
    if not login or login.startswith("pending-"):
        raise WiringRefused(
            f"account {account_id} has no broker login on file yet. The "
            f"terminal would be pointed at a placeholder.")
    if not server:
        raise WiringRefused(
            f"account {account_id} has no broker server on file. MT5 needs the "
            f"name exactly as the terminal spells it, spaces and all.")

    known = {t["terminal"]: t for t in terminals()}
    if terminal not in known:
        raise WiringRefused(
            f"no terminal called {terminal!r} on this box. "
            f"Available: {', '.join(sorted(known)) or 'none'}")
    if known[terminal].get("is_master"):
        raise WiringRefused(
            f"{terminal} is the master -- the signal source every copied trade "
            f"comes from, and it carries Trade_M rather than Trade_S. Pointing "
            f"a prop account at it would log the master out of its own broker "
            f"and leave the whole fleet healthy with nothing to copy. Pick a "
            f"slave terminal.")
    if not password and not known[terminal]["has_password"]:
        raise WiringRefused(
            f"{terminal} has no stored password and none was given, so it "
            f"would come back sitting on a login dialog.")

    if pairs:
        raise WiringRefused(
            f"{pairs} hedge pair(s) are still open. Restarting the terminal "
            f"now would drop a leg mid-flight -- settle or close them first.")

    steps: list[dict] = []

    def step(what: str, ok: bool, detail: str) -> bool:
        steps.append({"step": what, "ok": bool(ok), "detail": detail})
        return bool(ok)

    # 0. **THE SERVER NAME, AGAINST THE ONES THAT ACTUALLY WORK HERE.** See
    #    `resolve_server`. The correction is written BACK TO THE ACCOUNT ROW as
    #    well, because this module exists to keep the four places saying one
    #    thing -- fixing only the ini would leave the database holding a name
    #    that cannot log a terminal in, ready for the next re-wire to put it
    #    back, and nothing compares servers the way `prop_is_watching`
    #    compares logins, so it would stay invisible.
    server, note = resolve_server(server)
    if note:
        step("server name", True, note)
        if server != str(row["broker_server"] or "").strip():
            with open_conn() as conn:
                conn.execute(
                    "UPDATE prop_account SET broker_server=?, updated_at=? "
                    "WHERE account_id=?",
                    (server, now(), int(account_id)))
                conn.commit()

    # 1. The terminal's own auto-login. First, because it is the one that
    #    decides what the account IS after every future restart.
    try:
        write_startup_ini(terminal, login, server, password)
        step("startup.ini", True,
             f"{terminal} will log into {login} on {server}"
             + (" (password updated)" if password else " (stored password kept)"))
    except WiringRefused as error:
        step("startup.ini", False, str(error))
        return {"ok": False, "steps": steps, "terminal": terminal,
                "login": login, "server": server, "verified": False}

    # 2. The agent's assertion. Before the restarts, so the agent comes back
    #    expecting what the terminal will be holding.
    try:
        set_agent_terminal(role, known[terminal]["path"], login)
        step("prop.yaml", True,
             f"agent asserts {login} on {known[terminal]['path']}")
    except WiringRefused as error:
        step("prop.yaml", False, str(error))
        return {"ok": False, "steps": steps, "terminal": terminal,
                "login": login, "server": server, "verified": False}

    # 3. And the window that would otherwise write step 2 back. Best-effort.
    where = sync_setup_json("p" if role == "prop" else "h",
                            known[terminal]["path"], login, server)
    step("setup window", True,
         "remembered fields updated" if where else
         "no .setup.json to update (nothing will overwrite the yaml)")

    # 4. Into the new account. The terminal first: the agent attaches to it and
    #    refuses to open against the wrong login, so restarting the agent
    #    before the terminal is up just burns a start.
    ok, said = restart_terminal(terminal)
    if not step(f"restart {terminal}", ok, said or "restarted"):
        return {"ok": False, "steps": steps, "terminal": terminal,
                "login": login, "server": server, "verified": False}

    ok, said = restart_agent(role)
    if not step(f"restart {role} agent", ok, said or "restarted"):
        return {"ok": False, "steps": steps, "terminal": terminal,
                "login": login, "server": server, "verified": False}

    # 5. Did it actually happen. The only answer worth printing.
    checked = _verify(open_conn, login)
    step("verify", checked["verified"], checked["why"])
    return {"ok": True, "steps": steps, "terminal": terminal, "login": login,
            "server": server, **checked}
