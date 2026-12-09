"""Everything the window talks to: terminals, brokers, the control host, the
two agent processes, and the files on disk.

Lifted out of the window class unchanged in behaviour. The comments here are
the expensive ones -- each records a failure that took a day to find -- so they
travel with the code rather than with the layout.

WHY EVERY PROBE RUNS IN A SUBPROCESS
------------------------------------
`MetaTrader5.initialize()` binds the CALLING PROCESS to one terminal for its
lifetime. If the window connected to the prop terminal to check it, it could
never then check the hedge terminal -- and worse, it would hold a connection the
agent needs. So every probe is a short-lived `python -c` that connects, answers
one question and exits. The same constraint is why the two agents are two
processes (plan 4.2); here it is why the window owns none.

WHAT IT REFUSES TO DO
---------------------
It will not put a password in the YAML. They go to the user's environment,
which is where `config.py` reads them from. A config file with a live trading
password in it ends up in a git history eventually.
"""

from __future__ import annotations

import json
import os
import platform
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

def _app_root(start: Path) -> Path:
    """The directory holding `agents/` -- where the launcher and venv live.

    **COUNTING DIRECTORY LEVELS BROKE THE MOMENT THE LAYOUT CHANGED.** This
    was `parents[2]`, which is right on an edge host -- the package sits
    directly in the FundingFactory folder beside `agents/` -- and became wrong in
    the repository when the packages moved under `src/`, pointing at `src/`
    rather than the root. Searching for the marker answers both, and keeps
    answering if either layout changes again.
    """
    for candidate in (start, *start.parents):
        if (candidate / "agents").is_dir():
            return candidate
    return start


def _can_see(path: Path) -> bool:
    """`path.exists()`, but False when we are not allowed to look.

    **`Path.exists()` SWALLOWS ENOENT AND NOT EACCES.** It ignores a missing
    file, a missing parent and a few others, and lets PermissionError through
    -- so asking about something under `/root` from an ordinary account does
    not answer False, it RAISES. Both callers below run at import time, which
    turns that into an un-importable module.

    Found by CI: `/root` is 0700 on a GitHub runner and the job is not root,
    so merely importing this file raised
    `PermissionError: /root/.wine/drive_c/PyFactory/python.exe` and took the
    whole test session down at COLLECTION. On the VPS the agents run as root,
    which is why it had never been seen. "Is the fleet host's python there"
    is a question whose honest answer is no when the answer is unreachable.
    """
    try:
        return path.exists()
    except OSError:
        return False

REPO = _app_root(Path(__file__).resolve().parents[2])
AGENTS = REPO / "agents"
SETTINGS = AGENTS / ".setup.json"


def settings_file(slot: int = 1) -> Path:
    """Slot 1 keeps `.setup.json`; later slots get their own.

    Sharing one file would make every window remember the last one's
    login and terminal, which is the same clobbering the config files
    were split to avoid.
    """
    return SETTINGS if slot <= 1 else AGENTS / f".setup-{int(slot)}.json"

# Local mode. The hedge role LISTENS (it is the consumer) and the prop role
# pushes to it; only the prop side needs a peer. Loopback only -- the shared
# secret is a guard against a stray request, not an authentication scheme.
HEDGE_PORT, PROP_PORT = 8771, 8772


def prop_config(slot: int = 1) -> Path:
    """Which file a prop SLOT reads and writes.

    **Slot 1 stays `prop.yaml`.** Every launcher, every doc and every
    existing install names that file, and renaming it to `prop-1.yaml`
    would move a running deployment's config out from under it for no
    gain. Slots 2+ are new, so they get the numbered name.
    """
    return AGENTS / ("prop.yaml" if slot <= 1 else f"prop-{int(slot)}.yaml")


def prop_password_env(slot: int = 1) -> str:
    """The env var name a slot's config reads its password from.

    One per account: a shared name would make the last account saved the
    password every agent tries, and the failure is a login that works for
    one terminal and not the others.
    """
    return "PH_PROP_PASSWORD" if slot <= 1 else f"PH_PROP_PASSWORD_{int(slot)}"


def existing_prop_slots() -> list[int]:
    """Which prop accounts this machine is set up for, lowest first.

    Read off the FILES rather than kept in a list somewhere, so a config
    copied in by hand is picked up and a deleted one disappears, with no
    second register to fall out of step. Slot 1 is always offered -- a
    machine with nothing set up yet still needs one account to fill in.
    """
    found = {1}
    if AGENTS.exists():
        for p in AGENTS.glob("prop-*.yaml"):
            stem = p.stem.split("-", 1)[-1]
            if stem.isdigit():
                found.add(int(stem))
    return sorted(found)


def next_prop_slot() -> int:
    """The lowest unused account number -- so removing #2 and adding again
    reuses 2 rather than climbing to 4."""
    used = set(existing_prop_slots())
    n = 1
    while n in used:
        n += 1
    return n


def forget_prop_slot(slot: int) -> None:
    """Remove an account: its config and its remembered fields.

    Deliberately NOT its state database -- that holds the agent's pair
    history, and an account removed from this window by mistake must not
    take the record of what it hedged with it.
    """
    for p in (prop_config(slot), settings_file(slot)):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def this_machine() -> str:
    """A short, stable name for this box, safe to put in a node id."""
    raw = (os.environ.get("COMPUTERNAME")
           or platform.node() or "pc").strip().lower()
    keep = "".join(ch if (ch.isalnum() or ch == "-") else "-" for ch in raw)
    return keep.strip("-")[:20] or "pc"


def prop_node_id(slot: int = 1) -> str:
    """**UNIQUE PER SLOT AND PER MACHINE**, because the dashboard names
    hosts by it.

    Two prop roles sharing a node id are ONE row on the fleet table
    taking turns, and the one you are looking at is whichever reported
    last. That is not hypothetical: the second PC was set up by copying
    the repository, `node_id` is a carried field, and both machines
    arrived calling themselves `prop-pc-1`. The dashboard showed three
    agents for four roles, and the login on the shared row was whichever
    had pinged most recently -- so the second machine's prop account was
    invisible while looking perfectly healthy.

    The machine name is in it, so a copy cannot collide by accident.
    """
    return f"prop-{this_machine()}-{max(1, int(slot))}"


def hedge_node_id() -> str:
    return f"hedge-{this_machine()}"


def prop_bind_port(slot: int = 1) -> int:
    """**ONE PORT PER SLOT.** The direct bus is a `ThreadingHTTPServer`, so
    the HEDGE side accepts every prop role at once -- the fan-in works
    already. What cannot be shared is the port each prop BINDS to answer
    on: a second role on 8772 fails to start, and the message is an
    address-in-use error that says nothing about slots."""
    return PROP_PORT + max(0, int(slot) - 1)
LOCAL_POLL_MS, ONLINE_POLL_MS = 50, 250

VENV_PY = REPO / ".venv" / "Scripts" / "python.exe"
PY = str(VENV_PY) if _can_see(VENV_PY) else sys.executable

# **IT SHIPS EMPTY, AND THAT IS THE POINT.** This held one operator's real
# control host, so a fresh clone's setup window offered somebody else's fleet
# as the default and a new operator who pressed Save without reading it posted
# there. It is only ever the FIRST-RUN value: `App._load` runs after this and
# `read_configs()` overwrites it from `agents/*.yaml`, so an existing install
# still opens on its own host.
#
# Not read from `operator.yaml` either, deliberately: `prop_hedge` must not
# import `tradesync` (they talk over HTTP), and prefilling one text box is not
# worth a second reader of that file.
DEFAULT_CONTROL = ""
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

SECRETS = ("PH_MASTER_KEY", "PH_PROP_PASSWORD", "PH_HEDGE_PASSWORD")


# ---------------------------------------------------------------------------
# WHICH HOST THIS WINDOW IS RUNNING ON
# ---------------------------------------------------------------------------
# Two of them, and the differences are not cosmetic:
#
#   the PC     terminals are native installs; a probe runs in this
#              interpreter's own python; secrets live in HKCU; and the window
#              owns the two agents as its own child processes.
#
#   the VPS    the terminals are six portable MT5 installs inside ONE Wine
#              prefix, SHARED with a copy-trading fleet. Only the Wine python
#              can speak to them. systemd owns the agents, because a window
#              cannot own a process that has to survive a reboot. And there is
#              no registry, so secrets come from a root-only env file.
#
# Every branch below tests for the Wine python being present, never for the
# platform on its own: a Linux box without the prefix is not a fleet host, and
# should keep failing the way it always did rather than half-working.

WINE_PREFIX = Path(os.environ.get("WINEPREFIX") or "/root/.wine")
WINE_PY = WINE_PREFIX / "drive_c" / "PyFactory" / "python.exe"
ENV_FILE = Path("/opt/prop_hedge/prop_hedge.env")
UNITS = {"prop": "prop-hedge-prop.service", "hedge": "prop-hedge-hedge.service"}

ON_FLEET_HOST = os.name != "nt" and _can_see(WINE_PY)


def py_cmd() -> list[str]:
    """The interpreter that can reach a terminal, as a command prefix."""
    return ["wine", str(WINE_PY)] if ON_FLEET_HOST else [PY]


def _env_file() -> dict[str, str]:
    """`KEY=value` lines. Comments and blanks ignored; no shell expansion."""
    out: dict[str, str] = {}
    try:
        text = ENV_FILE.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _sub_env() -> dict:
    """The environment a probe or an agent child needs, secrets included."""
    env = dict(os.environ)
    if ON_FLEET_HOST:
        env.setdefault("WINEPREFIX", str(WINE_PREFIX))
        env.setdefault("WINEDEBUG", "-all")
    # Every account's own password, not only the first one's: an agent started
    # from a window older than the save came up with none.
    names = list(SECRETS) + [prop_password_env(n) for n in existing_prop_slots()]
    for name in dict.fromkeys(names):
        value = stored_secret(name) or env.get(name, "")
        if value:
            env[name] = value
    return env


# ---------------------------------------------------------------------------
# Finding terminals
# ---------------------------------------------------------------------------

def find_terminals() -> list[str]:
    """Every terminal64.exe we can find, so nobody has to go hunting.

    MT5 installs land in Program Files, but a SECOND copy -- which the prop side
    needs, because the read-only login must not share a terminal with the one
    you trade -- usually goes somewhere ad hoc. Both are searched.
    """
    if ON_FLEET_HOST:
        # The fleet's portable installs, spelled the way the WINE side sees
        # them. The agent runs inside the prefix, so `C:\MT5-4\terminal64.exe`
        # is the only form that means anything to it -- handing it the unix
        # path would fail at `initialize` with an unhelpful error.
        return [f"C:\\{p.name}\\terminal64.exe"
                for p in sorted((WINE_PREFIX / "drive_c").glob("MT5-*"))
                if (p / "terminal64.exe").is_file()]

    found: list[str] = []
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
             Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
             Path("C:\\"), Path.home(), Path.home() / "Desktop"]
    # Depth 1 AND 2. A stock install is `Program Files\MetaTrader 5\terminal64.exe`
    # -- one level -- and searching only two levels found nothing at all.
    for root in roots:
        if not root.exists():
            continue
        for depth in (1, 2):
            try:
                for p in root.glob("*/" * depth + "terminal64.exe"):
                    if str(p) not in found:
                        found.append(str(p))
            except (PermissionError, OSError):
                pass
    appdata = Path(os.environ.get("APPDATA", "")) / "MetaQuotes" / "Terminal"
    if appdata.exists():
        for p in appdata.glob("*/terminal64.exe"):
            if str(p) not in found:
                found.append(str(p))
    return found


# ---------------------------------------------------------------------------
# Probes -- each one its own process. See the module docstring.
# ---------------------------------------------------------------------------

PROBE = r"""
import json, sys
try:
    import MetaTrader5 as mt5
except ImportError:
    print(json.dumps({"ok": False, "error": "MetaTrader5 is not installed in this venv"})); raise SystemExit
path, login, password, server = sys.argv[1:5]
attach = len(sys.argv) > 6 and sys.argv[6] == "attach"
kw = {"path": path}
# ATTACH MODE NEVER SENDS CREDENTIALS. `initialize(login=...)` re-logs the
# TERMINAL, not the caller, so on a host whose terminals belong to something
# else a probe would quietly sign one out. See `TerminalConfig.attach_only`.
if login and login != "0" and not attach:
    kw.update(login=int(login), password=password, server=server)
if not mt5.initialize(**kw):
    print(json.dumps({"ok": False, "error": "could not connect: %s" % (mt5.last_error(),)})); raise SystemExit
a = mt5.account_info()
if a is None:
    mt5.shutdown(); print(json.dumps({"ok": False, "error": "connected, but the terminal reports no account"})); raise SystemExit
sym = sys.argv[5] if len(sys.argv) > 5 else ""
spec = None
if sym:
    s = mt5.symbol_info(sym)
    if s is None:
        mt5.symbol_select(sym, True); s = mt5.symbol_info(sym)
    if s is not None:
        ppp = s.trade_tick_value * (s.point / s.trade_tick_size) if s.trade_tick_size else 0.0
        spec = {"name": s.name, "point": s.point, "lot_step": s.volume_step,
                "min_lot": s.volume_min, "point_value": round(ppp, 4)}
out = {"ok": True, "attached": attach,
       "login": a.login, "balance": a.balance, "equity": a.equity,
       "currency": a.currency, "server": a.server, "trade_allowed": bool(a.trade_allowed),
       "leverage": a.leverage, "positions": len(mt5.positions_get() or ()),
       "symbol": spec}
mt5.shutdown()
print(json.dumps(out))
"""


def probe(path: str, login: str, password: str, server: str,
          symbol: str = "", attach: bool | None = None) -> dict:
    """Connect, answer one question, exit. Blocks for up to a minute -- call it
    on a worker, never on the UI thread.

    `attach` defaults to ON on a fleet host, where logging a terminal in would
    disturb an account that belongs to something else.
    """
    if attach is None:
        attach = ON_FLEET_HOST
    try:
        r = subprocess.run(py_cmd() + ["-c", PROBE, path, login or "0",
                                       password or "", server or "", symbol,
                                       "attach" if attach else "login"],
                           capture_output=True, text=True, timeout=60,
                           creationflags=NO_WINDOW, env=_sub_env())
    except subprocess.TimeoutExpired:
        return {"ok": False,
                "error": "timed out \u2014 is the terminal running and logged in?"}
    line = (r.stdout or "").strip().splitlines()
    if not line:
        return {"ok": False, "error": (r.stderr or "no output").strip()[:300]}
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        return {"ok": False, "error": line[-1][:300]}


def api(url: str, key: str, path: str, payload: dict | None = None,
        timeout: int = 20) -> dict:
    """One call to the control host. Also blocking; also worker-only."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url.rstrip("/") + path, data=data,
        method="POST" if payload is not None else "GET",
        headers={"Content-Type": "application/json", "X-API-Key": key,
                 "X-Node-Id": "setup-gui"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
        return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        try:
            return {"_http": e.code, **json.loads(e.read())}
        except Exception:
            return {"_http": e.code, "error": e.reason}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def stored_secret(name: str) -> str:
    """Read a user environment variable the way Windows actually stores it.

    `os.environ` is a SNAPSHOT taken when this process started. `setx` writes to
    HKCU\\Environment and broadcasts a change, but a process that already exists
    -- or one launched from a shell that predates the write -- keeps the old
    block forever. That is how the agents came to report

        config: $PH_MASTER_KEY is not set

    while the variable was sitting in the registry the whole time, and then,
    once the key was re-entered, how an empty password reached MT5 as

        initialize failed: (-2, 'Invalid "password" argument')

    Reading the registry makes the window show what is really saved, whatever
    shell it was started from. Falls back to the snapshot off Windows.
    """
    if ON_FLEET_HOST:
        # No registry -- and nothing a desktop session exported would reach a
        # unit systemd started at boot anyway. The env file is the one place
        # both this window and `EnvironmentFile=` read from.
        return _env_file().get(name, "") or os.environ.get(name, "")
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _kind = winreg.QueryValueEx(key, name)
            return str(value)
    except (ImportError, OSError):
        return os.environ.get(name, "")


def store_secret(name: str, value: str) -> None:
    """User scope, so no admin prompt. setx truncates past 1024 chars, which
    none of these come close to."""
    if not value:
        return
    if ON_FLEET_HOST:
        current = _env_file()
        current[name] = value
        ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
        body = ("# Secrets for the Funding Factory agents. Written by the\n"
                "# setup window, read by systemd (EnvironmentFile=) and by\n"
                "# the window itself. Root-only on purpose.\n"
                + "".join(f"{k}={v}\n" for k, v in sorted(current.items())))
        tmp = ENV_FILE.with_name(ENV_FILE.name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(ENV_FILE)         # atomic: a crash cannot truncate it
        os.environ[name] = value
        return
    subprocess.run(["setx", name, value], capture_output=True,
                   creationflags=NO_WINDOW)
    os.environ[name] = value          # so Start works without a restart


# ---------------------------------------------------------------------------
# Agent processes
# ---------------------------------------------------------------------------

class Agent:
    """One running role, and its log."""

    def __init__(self, role: str, cfg: Path, out: queue.Queue):
        self.role, self.cfg, self.out = role, cfg, out
        self.proc: subprocess.Popen | None = None
        #: An agent an EARLIER window started and left behind. Ours to show
        #: and to stop; its log went with the window that had its pipe.
        self.foreign: int | None = None
        self.stopping = False
        self.started_at: float = 0.0
        self.last_exit: str = ""

    @property
    def running(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return True
        if self.foreign and not pid_alive(self.foreign):
            self.foreign = None
        return self.foreign is not None

    @property
    def tag(self) -> str:
        """Which account, in the log. Two lines both saying `prop` are no
        use when only one of them is in trouble."""
        m = re.search(r"prop-(\d+)$", self.cfg.stem)
        return f"{self.role}{m.group(1)}" if m else self.role

    @property
    def uptime(self) -> str:
        if self.foreign:
            return "left over from an earlier window"
        if not self.running or not self.started_at:
            return ""
        s = int(time.time() - self.started_at)
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m {s % 60}s"
        return f"{s // 3600}h {(s % 3600) // 60}m"

    def start(self) -> None:
        if self.running:
            return
        # The child inherits THIS process's environment, so the secrets are
        # re-read from the registry and passed explicitly rather than trusted to
        # whatever block the window happened to start with.
        env = _sub_env()
        self.stopping = False
        self.last_exit = ""
        self.proc = subprocess.Popen(
            py_cmd() + ["-u", "-m", "prop_hedge", "--role", self.role,
                        "--config", str(self.cfg)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, creationflags=NO_WINDOW, env=env)
        self.started_at = time.time()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self.out.put((self.tag, line.rstrip()))
        # wait(), not poll(): stdout closes a moment before the process is
        # reaped, so poll() was reporting "exited (None)" on a perfectly normal
        # shutdown. And on Windows terminate() surfaces as 1, which reads like a
        # crash unless it says who asked.
        code = self.proc.wait()
        why = ("stopped" if self.stopping else
               "finished" if code == 0 else f"exited ({code})")
        self.last_exit = why
        self.started_at = 0.0
        self.out.put((self.tag, f"\u2014 {self.tag} {why}"))

    def stop(self) -> None:
        if not self.running:
            return
        self.stopping = True
        if self.foreign:
            pid, self.foreign = self.foreign, None
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError as exc:
                self.out.put((self.tag, f"\u2014 could not stop process {pid}: "
                                        f"{exc}"))
            for _ in range(50):
                if not pid_alive(pid):
                    break
                time.sleep(0.1)
            else:
                self.foreign = pid        # still there: go on saying so
            self.last_exit = "" if self.foreign else "stopped"
            return
        # Terminate, not kill: the supervisor flushes its outbox on the way out
        # and leaves the hedges on their mirrored brackets. See
        # supervisor._shutdown.
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def pid_alive(pid: int) -> bool:
    """`os.kill(pid, 0)` TERMINATES the process on Windows, so it is asked
    properly there."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, int(pid))      # QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return code.value == 259                        # STILL_ACTIVE


def find_leftovers() -> dict[str, int]:
    """Agents already running from this folder's configs: {config: pid}.

    **A WINDOW THAT CLOSED WITHOUT STOPPING THEM LEFT AGENTS NOBODY COULD
    SEE.** Read off the process list rather than a file, so it also finds
    ones started by a build that never wrote a file.
    """
    if os.name != "nt":
        return {}
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%'\" | "
             "Select-Object ProcessId,ParentProcessId,CommandLine | "
             "ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=20, encoding="utf-8",
            errors="replace", creationflags=NO_WINDOW)
        got = json.loads(r.stdout or "[]")
    except Exception:
        return {}
    got = got if isinstance(got, list) else [got]
    return match_leftovers(got)


def match_leftovers(procs: list[dict]) -> dict[str, int]:
    hits: dict[int, tuple[int, str]] = {}
    for p in procs:
        line = str(p.get("CommandLine") or "")
        m = re.search(r'-m prop_hedge .*--config\s+(?:"([^"]+)"|(\S+))', line)
        if not m:
            continue
        cfg = Path(m.group(1) or m.group(2))
        if os.path.normcase(str(cfg.parent)) == os.path.normcase(str(AGENTS)):
            hits[int(p["ProcessId"])] = (int(p.get("ParentProcessId") or 0),
                                         cfg.name)
    # A venv's python is a launcher with a child on the same command line.
    # The parent is the one to hold: its job takes the child with it.
    return {name: pid for pid, (parent, name) in hits.items()
            if parent not in hits}


class SystemdAgent:
    """The same three verbs as `Agent`, answered by systemd instead.

    **A WINDOW CANNOT OWN A PROCESS THAT HAS TO SURVIVE A REBOOT.** That is the
    whole reason this class exists. `Agent` holds its role as a child process,
    which is right on a PC you are sitting at and wrong on a box whose entire
    job is to keep hedging while nobody is logged in: closing the window, or
    the VNC session dropping, would take the hedge down with it.

    So on the fleet host the agents are units. Start and Stop here are
    `systemctl`, uptime comes off the unit rather than off a timestamp this
    window happened to record, and the log pane follows journald rather than a
    pipe. Closing the window now changes nothing, which is the point.

    It deliberately presents the identical surface -- `role`, `cfg`, `running`,
    `uptime`, `last_exit`, `start()`, `stop()` -- so the window needs no idea
    which kind it is holding. See `make_agent`.
    """

    #: **ONE ANSWER, REUSED.** The window reads `running`, `uptime` and
    #: `last_exit` on every tick, for both agents. One `systemctl show` per
    #: property meant six subprocesses a tick -- and each one makes systemd
    #: load its whole unit tree and then garbage-collect it again.
    #:
    #: Measured on the VPS, 540 units: PID 1 at 31% of a core, 510 UnitNew
    #: plus 510 UnitRemoved plus 1,224 PropertiesChanged every ten seconds.
    #: That is a third of a 2-vCPU box spent asking whether two services are
    #: up, and it ran for a day before the host capped the machine. Batched
    #: into one call behind this TTL, PID 1 measures 0%.
    TTL_SECONDS = 2.0

    #: Everything the window needs, fetched together.
    _PROPS = ("ActiveState", "ActiveEnterTimestampMonotonic",
              "ExecMainStatus", "Result")

    def __init__(self, role: str, cfg: Path, out: queue.Queue):
        self.role, self.cfg, self.out = role, cfg, out
        self.unit = unit_for(role, cfg)
        m = re.search(r"prop-(\d+)$", cfg.stem)
        self.tag, self.foreign = (f"{role}{m.group(1)}" if m else role), None
        self.stopping = False
        self._tail: subprocess.Popen | None = None
        self._cache: dict[str, str] = {}
        self._cache_at = 0.0
        self._follow()

    # -- asking systemd ---------------------------------------------------
    def _props(self) -> dict[str, str]:
        now = time.monotonic()
        if self._cache and now - self._cache_at < self.TTL_SECONDS:
            return self._cache
        argv = ["systemctl", "show", self.unit]
        for p in self._PROPS:
            argv += ["-p", p]
        out: dict[str, str] = {}
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
            for line in (r.stdout or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
        except (OSError, subprocess.SubprocessError):
            out = {}
        self._cache, self._cache_at = out, now
        return out

    def _show(self, prop: str) -> str:
        return self._props().get(prop, "")

    def _do(self, verb: str) -> None:
        # The cached answer is about to be wrong, and the window repaints
        # immediately after a button press.
        self._cache, self._cache_at = {}, 0.0
        try:
            r = subprocess.run(["systemctl", verb, self.unit],
                               capture_output=True, text=True, timeout=30)
            if r.returncode:
                self.out.put((self.role,
                              f"\u2014 systemctl {verb} {self.unit}: "
                              f"{(r.stderr or r.stdout or '').strip()[:200]}"))
        except (OSError, subprocess.SubprocessError) as exc:
            self.out.put((self.role, f"\u2014 systemctl {verb} failed: {exc}"))

    # -- the surface the window uses --------------------------------------
    @property
    def running(self) -> bool:
        return self._show("ActiveState") == "active"

    @property
    def uptime(self) -> str:
        # The MONOTONIC timestamp, not the wall-clock one: it is an integer of
        # microseconds since boot and needs no date parsing and no locale.
        raw = self._show("ActiveEnterTimestampMonotonic")
        try:
            since = int(raw) / 1_000_000.0
            with open("/proc/uptime", encoding="ascii") as fh:
                now = float(fh.read().split()[0])
        except (ValueError, OSError, IndexError):
            return ""
        s = int(now - since)
        if s < 0:
            return ""
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m {s % 60}s"
        return f"{s // 3600}h {(s % 3600) // 60}m"

    @property
    def last_exit(self) -> str:
        """Empty while it is up. The window styles on this, so the words
        matter: it tests `startswith("exited")` to decide red versus grey."""
        if self.running:
            return ""
        if self.stopping or self._show("Result") == "success":
            return "stopped"
        code = self._show("ExecMainStatus")
        if code and code != "0":
            return f"exited ({code})"
        result = self._show("Result")
        return f"exited ({result})" if result else "stopped"

    def start(self) -> None:
        self.stopping = False
        self._do("start")

    def stop(self) -> None:
        # `systemctl stop` sends SIGTERM, which is what the supervisor needs to
        # flush its outbox and leave the hedges on their mirrored brackets --
        # the same signal `Agent.stop` sends. See supervisor._shutdown.
        self.stopping = True
        self._do("stop")

    # -- the log pane -----------------------------------------------------
    def _follow(self) -> None:
        """Tail journald for this unit, for as long as the window lives.

        Started at construction rather than at Start, because on this host the
        agent is very often ALREADY running when the window opens -- that is
        the normal case, not the exception, and a log pane that stayed empty
        until you pressed a button would be reporting the wrong thing.
        """
        def run() -> None:
            try:
                p = subprocess.Popen(
                    ["journalctl", "-u", self.unit, "-n", "40", "-f",
                     "--output=cat", "--no-pager"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1)
            except OSError as exc:
                self.out.put((self.role, f"\u2014 cannot read the journal: {exc}"))
                return
            self._tail = p
            for line in p.stdout:
                self.out.put((self.role, line.rstrip()))

        threading.Thread(target=run, daemon=True).start()


def unit_for(role: str, cfg: Path) -> str:
    """Slot N's agent is an instance of the template, named by its config."""
    m = re.search(r"prop-(\d+)$", cfg.stem)
    return f"prop-hedge-prop@{m.group(1)}.service" if m else UNITS[role]


def make_agent(role: str, cfg: Path, out: queue.Queue):
    """`Agent` on a PC; `SystemdAgent` where a unit owns the role.

    Both tests have to pass. A fleet host whose units have not been installed
    yet should still be able to start an agent from the window -- that is how
    the thing is brought up the first time -- and a unit file lying around on a
    machine with no Wine prefix means nothing at all.
    """
    if ON_FLEET_HOST and Path(
            "/etc/systemd/system",
            re.sub(r"@\d+", "@", unit_for(role, cfg))).exists():
        return SystemdAgent(role, cfg, out)
    return Agent(role, cfg, out)


# ---------------------------------------------------------------------------
# The files on disk
# ---------------------------------------------------------------------------

HEAD = ("# Written by prop_hedge.setup_gui. Passwords are NOT here \u2014 they live\n"
        "# in your user environment, which is where config.py reads them from.\n")

#: (field, label) for the things a save cannot do without.
REQUIRED_PROP = (("p_path", "prop terminal"), ("p_login", "prop login"),
                 ("p_server", "prop server"))
REQUIRED_HEDGE = (("h_path", "hedge terminal"), ("h_login", "hedge login"),
                  ("h_server", "hedge server"))
REQUIRED = REQUIRED_PROP + REQUIRED_HEDGE


def missing_fields(v: dict[str, str],
                   *, has_hedge: bool = True) -> list[tuple[str, str]]:
    """What still has to be filled in before this machine can be saved.

    **`has_hedge=False` IS A WHOLE MACHINE WITHOUT A FLOAT**, not a
    half-finished one. There is one hedge account for the entire factory,
    and multi-hedge spreads prop accounts across several boxes -- so every
    machine except the one holding the float runs prop roles only, and
    asking it for a hedge terminal asks for a thing that does not exist.
    It refused to save, which made the second machine unconfigurable.
    """
    required = REQUIRED_PROP + (REQUIRED_HEDGE if has_hedge else ())
    return [(k, lbl) for k, lbl in required if not (v.get(k) or "").strip()]


def slot_conflict(slots: dict[int, dict[str, str]],
                  hedge: dict[str, str] | None = None) -> str:
    """Why these accounts cannot run side by side, or ''.

    Two agents on one terminal log each other out, and two on one login or
    one name are one account reported twice -- and neither says so.
    """
    seen: dict[tuple[str, str], str] = {}
    what = {"p_path": "terminal", "p_login": "login", "p_node": "agent name"}

    def norm(v) -> str:
        return os.path.normcase(str(v or "").strip()).lower()

    rows = [(f"account {n}", v) for n, v in sorted(slots.items())]
    if hedge is not None:
        rows.insert(0, ("the hedge", {"p_path": hedge.get("h_path"),
                                      "p_login": hedge.get("h_login")}))
    for who, v in rows:
        for k, word in what.items():
            got = norm(v.get(k))
            if not got:
                continue
            if (k, got) in seen:
                return (f"{who} and {seen[(k, got)]} have the same {word} "
                        f"({v.get(k)}). Each account needs its own.")
            seen[(k, got)] = who
    for who, v in rows[1 if hedge is not None else 0:]:
        for k, word in (("p_path", "terminal"), ("p_login", "login"),
                        ("p_server", "server")):
            if not str(v.get(k) or "").strip():
                return f"{who} has no {word}"
    return ""


def machine_has_hedge() -> bool:
    """Whether this machine is the one holding the shared float.

    Read off the FILE rather than a setting, so it cannot disagree with
    what is actually deployed: `hedge.yaml` exists on the float's machine
    and nowhere else. A first run has neither, and the default is yes --
    the common case is one machine running both, and a box that turns out
    to be prop-only says so with one click.
    """
    return not (AGENTS / ".no-hedge").exists()


def set_machine_has_hedge(yes: bool) -> None:
    """A marker file, not a line in a config, because it describes the
    MACHINE and every config here belongs to one role on it."""
    AGENTS.mkdir(exist_ok=True)
    marker = AGENTS / ".no-hedge"
    if yes:
        marker.unlink(missing_ok=True)
        return
    marker.write_text(
        "This machine runs prop accounts only; the hedge role and the "
        "shared float live elsewhere. Delete this file to run a hedge "
        "here.\n", encoding="utf-8")
    # The config goes with it: a hedge.yaml left behind is a role the
    # Cockpit would go on trying to start.
    (AGENTS / "hedge.yaml").unlink(missing_ok=True)


#: Keys this window does NOT own, carried across a save.
#:
#: **11 November 2026, 18:57.** Saving from this window on the fleet host
#: rewrote both configs into their PC shape: `node_id: prop-pc-1`, a state dir
#: of `C:/prop_hedge`, and -- the one that cost an account -- `password_env`
#: and `server` in place of `attach_only: true`. The agent then handed
#: credentials to `mt5.initialize`, which does not authenticate a caller, it
#: **re-logs the terminal**; and the server it was given, "FundedNext-Server2",
#: is not the name that terminal knows ("FundedNext-Server 2", with a space).
#: Every agent start logged a live prop account out of its broker.
#:
#: A field this window has no input for is a field it has no business
#: overwriting. It reads them back off disk and writes them again.
_CARRIED = ("node_id", "state_dir", "written_on")


def _carried(cfg: Path) -> dict[str, str]:
    """Top-level `key: value` lines worth preserving, plus attach_only."""
    out: dict[str, str] = {}
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        if line.startswith(" ") or line.startswith("#") or ":" not in line:
            # `attach_only` is INDENTED -- it lives under `terminal:` -- so it
            # is read here rather than skipped with the rest of the block.
            if line.strip().startswith("attach_only:"):
                out["attach_only"] = line.split(":", 1)[1].strip()
            continue
        key, _, value = line.partition(":")
        if key.strip() in _CARRIED:
            out[key.strip()] = value.strip()
    return out


def _terminal_block(prefix: str, v: dict[str, str], carried: dict[str, str],
                    env_name: str) -> str:
    """The `terminal:` block, with or without credentials.

    With `attach_only` the agent attaches to a terminal somebody else logged
    in, so a password and a server name are not merely unused -- handing them
    to `initialize` is the act that logs the terminal out.
    """
    block = ("terminal:\n"
             f"  terminal_path: {(v.get(prefix + '_path') or '').strip()}\n"
             f"  login: {(v.get(prefix + '_login') or '').strip()}\n")
    if carried.get("attach_only") == "true":
        return block + "  attach_only: true\n"
    return block + (f"  password_env: {env_name}\n"
                    f"  server: {(v.get(prefix + '_server') or '').strip()}\n")


def write_configs(v: dict[str, str], *, execute: bool, confirm: bool,
                  local: bool, slot: int = 1, prop_only: bool = False) -> None:
    """The prop slot's config, and the hedge's unless `prop_only`.

    **ONE HEDGE, N PROPS.** The hedge role is the fan-in -- it holds one
    mandate per lineage and sizes each fill from the lineage that fill is
    on -- so a machine adding a second or third prop account writes only
    its own prop file and leaves the hedge alone. Writing it from every
    slot would make the LAST window saved the one that decides whether
    the hedge executes.
    """
    AGENTS.mkdir(exist_ok=True)
    # Local means "the hedge is on this machine". Where it is not, the prop
    # roles would post every fill to a port nothing listens on.
    local = local and machine_has_hedge()
    keep_p = _carried(prop_config(slot))
    keep_h = _carried(AGENTS / "hedge.yaml")

    # **A CONFIG THAT CAME FROM ANOTHER MACHINE KEEPS EVERYTHING EXCEPT
    # ITS NAME.** `node_id` is carried so this window cannot rename a
    # node it did not create -- which is right when the file belongs to
    # this box, and wrong the moment the repository is copied to the next
    # one. `written_on` records which machine wrote it; when that is not
    # this machine, the carried name is dropped and a fresh one generated
    # with this machine's name in it.
    here = this_machine()
    for keep in (keep_p, keep_h):
        if keep.get("written_on") and keep.get("written_on") != here:
            keep.pop("node_id", None)
    hedge_sym = (v.get("symbol") or "").strip() or "XAUUSD"
    # **BLANK MEANS EVERY INSTRUMENT, and it used to mean "copy the hedge
    # symbol".** `PropRole.symbol` is `None watches every symbol` and has
    # been since it was written; the only thing stopping a factory from
    # hedging EURUSD and GBPUSD alongside gold was this line quietly
    # filling the field in. A watcher pinned to one name sees no trades at
    # all on any other and reports nothing wrong.
    prop_sym = (v.get("p_symbol") or "").strip()
    common = (f"control_url: {(v.get('control') or '').strip()}\n"
              f"dashboard_key_env: PH_MASTER_KEY\n"
              f"bus: {'direct' if local else 'http'}\n"
              f"poll_interval_ms: {LOCAL_POLL_MS if local else ONLINE_POLL_MS}\n")
    # The challenge belongs to the PROP account. The hedge serves all of them,
    # and used to be pinned to whichever account was on screen at Save.
    lin = f"lineage_id: {(v.get('lineage') or '').strip() or 'auto'}\n"

    def tail(keep: dict[str, str]) -> str:
        state = keep.get("state_dir") or str(
            Path(os.environ.get("ProgramData", "C:/")) / "prop_hedge")
        # `written_on` is how a copied config is recognised as copied.
        return (f"state_dir: {state}\nlog_level: INFO\n"
                f"written_on: {here}\n")

    # Only the prop side gets a peer: the hedge role is the consumer and
    # listens. Blank in online mode so a stale address cannot be used.
    prop_direct = (f"direct_bind: 127.0.0.1:{prop_bind_port(slot)}\n"
                   f"direct_peer: http://127.0.0.1:{HEDGE_PORT}\n") if local else ""
    hedge_direct = f"direct_bind: 127.0.0.1:{HEDGE_PORT}\n" if local else ""

    # An empty `watch_symbol` is written as an empty value, which the
    # config reads as None -- every symbol. Omitting the KEY would work
    # too and is worse: a file with no mention of the thing is a file you
    # cannot tell from one written before the setting existed.
    prop_pass_env = prop_password_env(slot)
    prop_config(slot).write_text(
        HEAD + f"role: prop\nnode_id: {(v.get('p_node') or '').strip() or keep_p.get('node_id') or prop_node_id(slot)}\n"
        + common + lin + tail(keep_p) + prop_direct +
        f"watch_symbol: {prop_sym}\nstarting_balance: 100000\nmax_loss_pct: 0.10\n"
        + _terminal_block("p", v, keep_p, prop_pass_env), encoding="utf-8")
    if prop_only or not machine_has_hedge():
        return

    (AGENTS / "hedge.yaml").write_text(
        HEAD + f"role: hedge\nnode_id: {keep_h.get('node_id') or hedge_node_id()}\n"
        + common + "lineage_id: auto\n" + tail(keep_h) + hedge_direct +
        # Whatever the Cockpit shows -- which on a first run is shadow, and
        # afterwards is whatever was last chosen. Both the server and this file
        # must say execute before an order goes out, so this is one of two
        # independent switches, not the whole arming.
        f"execute: {str(execute).lower()}\n"
        f"require_confirm: {str(confirm).lower()}\n"
        # A blank prop symbol (watch everything) has no name to map FROM,
        # and ":XAUUSDm" mapped the empty string -- every fill refused. Leave
        # the map to the control host's Factory policy, which replaces it.
        f"symbol_map: {prop_sym + ':' + hedge_sym if prop_sym else ''}\n"
        + _terminal_block("h", v, keep_h, "PH_HEDGE_PASSWORD"), encoding="utf-8")


def read_configs(slot: int = 1) -> dict:
    """What is on disk right now: the remembered fields, the mode flags, and
    anything the YAML knows that `.setup.json` does not."""
    out: dict = {"values": {}, "execute": False, "confirm": False,
                 "local": False, "geometry": ""}
    _f = settings_file(slot)
    if _f.exists():
        try:
            saved = json.loads(_f.read_text(encoding="utf-8"))
            out["geometry"] = saved.pop("_geometry", "")
            out["values"].update({k: v for k, v in saved.items()
                                  if isinstance(v, str)})
        except Exception:
            pass

    hedge_cfg = AGENTS / "hedge.yaml"
    if hedge_cfg.exists():
        for line in hedge_cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("bus:"):
                out["local"] = line.split(":", 1)[1].strip() == "direct"
            elif line.startswith("execute:"):
                out["execute"] = line.split(":", 1)[1].strip() == "true"
            elif line.startswith("require_confirm:"):
                out["confirm"] = line.split(":", 1)[1].strip() == "true"

    # **THIS SLOT'S FILE, not slot 1's.** It read `prop.yaml` by name, so
    # every account past the first fell back to the first one's terminal,
    # login and server whenever its own remembered values were empty.
    for which, cfg in (("p", prop_config(slot)), ("h", AGENTS / "hedge.yaml")):
        if not cfg.exists():
            continue
        for line in cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if which == "p" and line.startswith("lineage_id:"):
                out["values"]["lineage"] = (
                    line.split(":", 1)[1].strip().strip("'\"") or "auto")
            if which == "p" and line.startswith("node_id:"):
                # The name this account reports under, so the box shows
                # what is in force rather than an empty field that would
                # read as "there isn't one".
                out["values"]["p_node"] = line.split(":", 1)[1].strip()
            for key, var in (("terminal_path:", f"{which}_path"),
                             ("login:", f"{which}_login"),
                             ("server:", f"{which}_server")):
                if line.startswith(key) and not out["values"].get(var):
                    out["values"][var] = line.split(":", 1)[1].strip()
    return out


def remember(v: dict[str, str], geometry: str = "", slot: int = 1) -> None:
    """Everything except the passwords, so the window reopens where you left
    it -- including the window itself."""
    keep = {k: val for k, val in v.items()
            if not k.endswith("pass") and k != "key"}
    if geometry:
        keep["_geometry"] = geometry
    AGENTS.mkdir(exist_ok=True)
    settings_file(slot).write_text(json.dumps(keep, indent=2),
                                   encoding="utf-8")
