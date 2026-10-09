"""Funding Factory — setup and control, as a window.

    python -m prop_hedge.setup_gui

Everything the runbook asked you to do by hand: find the terminals, test both
logins, write the configs, store the passwords, open a lineage, start and stop
the two agents, and watch their logs. tkinter, so there is nothing to install.

WHY EVERY TEST RUNS IN A SUBPROCESS
-----------------------------------
`MetaTrader5.initialize()` binds the CALLING PROCESS to one terminal for its
lifetime. If this window connected to the prop terminal to check it, it could
never then check the hedge terminal -- and worse, it would hold a connection the
agent needs. So every probe is a short-lived `python -c` that connects, answers
one question and exits. The same constraint is why the two agents are two
processes (plan 4.2); here it is why the GUI owns none.

WHAT IT REFUSES TO DO
---------------------
It will not put a password in the YAML. They go to the user's environment, which
is where `config.py` reads them from. A config file with a live trading password
in it ends up in a git history eventually.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

REPO = Path(__file__).resolve().parents[1]
AGENTS = REPO / "agents"
VENV_PY = REPO / ".venv" / "Scripts" / "python.exe"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable

DEFAULT_CONTROL = "https://sync.trading2030.online"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# ---------------------------------------------------------------------------
# Finding terminals
# ---------------------------------------------------------------------------

def find_terminals() -> list[str]:
    """Every terminal64.exe we can find, so nobody has to go hunting.

    MT5 installs land in Program Files, but a SECOND copy -- which the prop side
    needs, because the read-only login must not share a terminal with the one you
    trade -- usually goes somewhere ad hoc. Both are searched.
    """
    found: list[str] = []
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
             Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
             Path(r"C:\\"), Path.home(), Path.home() / "Desktop"]
    # Depth 1 AND 2. A stock install is `Program Files\MetaTrader 5	erminal64.exe`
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
kw = {"path": path}
if login and login != "0":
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
out = {"ok": True, "login": a.login, "balance": a.balance, "equity": a.equity,
       "currency": a.currency, "server": a.server, "trade_allowed": bool(a.trade_allowed),
       "leverage": a.leverage, "positions": len(mt5.positions_get() or ()),
       "symbol": spec}
mt5.shutdown()
print(json.dumps(out))
"""


def probe(path: str, login: str, password: str, server: str,
          symbol: str = "") -> dict:
    try:
        r = subprocess.run([PY, "-c", PROBE, path, login or "0", password or "",
                            server or "", symbol],
                           capture_output=True, text=True, timeout=60,
                           creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timed out — is the terminal running and logged in?"}
    line = (r.stdout or "").strip().splitlines()
    if not line:
        return {"ok": False, "error": (r.stderr or "no output").strip()[:300]}
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        return {"ok": False, "error": line[-1][:300]}


def api(url: str, key: str, path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url.rstrip("/") + path, data=data,
        method="POST" if payload is not None else "GET",
        headers={"Content-Type": "application/json", "X-API-Key": key,
                 "X-Node-Id": "setup-gui"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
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
# Agent processes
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
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _kind = winreg.QueryValueEx(key, name)
            return str(value)
    except (ImportError, OSError):
        return os.environ.get(name, "")


class Agent:
    """One running role, and its log."""

    def __init__(self, role: str, cfg: Path, out: queue.Queue):
        self.role, self.cfg, self.out = role, cfg, out
        self.proc: subprocess.Popen | None = None
        self.stopping = False

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.running:
            return
        # The child inherits THIS process's environment, so the secrets are
        # re-read from the registry and passed explicitly rather than trusted to
        # whatever block the window happened to start with.
        env = dict(os.environ)
        for name in ("PH_MASTER_KEY", "PH_PROP_PASSWORD", "PH_HEDGE_PASSWORD"):
            value = stored_secret(name) or env.get(name, "")
            if value:
                env[name] = value
        self.stopping = False
        self.proc = subprocess.Popen(
            [PY, "-u", "-m", "prop_hedge", "--role", self.role,
             "--config", str(self.cfg)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, creationflags=NO_WINDOW, env=env)
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self.out.put((self.role, line.rstrip()))
        # wait(), not poll(): stdout closes a moment before the process is
        # reaped, so poll() was reporting "exited (None)" on a perfectly normal
        # shutdown. And on Windows terminate() surfaces as 1, which reads like a
        # crash unless it says who asked.
        code = self.proc.wait()
        why = ("stopped" if self.stopping else
               "finished" if code == 0 else f"exited ({code})")
        self.out.put((self.role, f"— {self.role} {why}"))

    def stop(self) -> None:
        if not self.running:
            return
        self.stopping = True
        # Terminate, not kill: the supervisor flushes its outbox on the way out
        # and leaves the hedges on their mirrored brackets. See supervisor._shutdown.
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------

class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Funding Factory — setup")
        self.geometry("1020x760")
        self.minsize(900, 640)

        self.logq: queue.Queue = queue.Queue()
        self.prop_agent = Agent("prop", AGENTS / "prop.yaml", self.logq)
        self.hedge_agent = Agent("hedge", AGENTS / "hedge.yaml", self.logq)
        self.terminals = find_terminals()

        self.v = {k: tk.StringVar() for k in (
            "control", "key", "lineage", "symbol", "p_symbol",
            "p_path", "p_login", "p_pass", "p_server",
            "h_path", "h_login", "h_pass", "h_server")}
        self.v["control"].set(DEFAULT_CONTROL)
        # Mode. These are READ BACK from agents/hedge.yaml on open and written
        # from here on save -- they used to be hardcoded to shadow in _save(),
        # so changing anything else on any tab silently disarmed a live hedge
        # and the only evidence was `execute=False` in the agent's banner.
        self.exec_var = tk.BooleanVar(value=False)
        self.confirm_var = tk.BooleanVar(value=True)

        self.v["symbol"].set("XAUUSD")        # as the HEDGE broker names it
        self.v["p_symbol"].set("XAUUSD")      # as the PROP broker names it
        self.v["key"].set(os.environ.get("PH_MASTER_KEY", ""))

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=10)
        for name, build in (("1 · Control host", self._tab_control),
                            ("2 · Prop account", self._tab_prop),
                            ("3 · Hedge account", self._tab_hedge),
                            ("4 · Run", self._tab_run)):
            f = ttk.Frame(nb, padding=14)
            nb.add(f, text=name)
            build(f)

        self.status = tk.StringVar(value="ready")
        ttk.Label(self, textvariable=self.status, relief="sunken",
                  anchor="w", padding=(8, 4)).pack(fill="x", side="bottom")
        self._load_existing()
        self.after(250, self._drain)
        self.protocol("WM_DELETE_WINDOW", self._close)

    # -- small helpers ----------------------------------------------------
    def _row(self, parent, r, label, var, *, show=None, width=52):
        ttk.Label(parent, text=label).grid(row=r, column=0, sticky="w", pady=4)
        e = ttk.Entry(parent, textvariable=var, width=width, show=show)
        e.grid(row=r, column=1, sticky="we", pady=4, padx=(8, 4))
        parent.columnconfigure(1, weight=1)
        return e

    def _hint(self, parent, r, text):
        ttk.Label(parent, text=text, foreground="#777", wraplength=760,
                  justify="left").grid(row=r, column=0, columnspan=3,
                                       sticky="w", pady=(0, 10))

    def _say(self, msg: str) -> None:
        self.status.set(msg)
        self.update_idletasks()

    # -- tab 1 ------------------------------------------------------------
    def _tab_control(self, f):
        ttk.Label(f, text="Where the ledger and dashboard live",
                  font=("", 11, "bold")).grid(row=0, column=0, columnspan=3,
                                              sticky="w", pady=(0, 8))
        self._row(f, 1, "Dashboard URL", self.v["control"])
        self._row(f, 2, "Master key", self.v["key"], show="•")
        self._hint(f, 3, "The master key authenticates the two agents. It is NOT the "
                         "dashboard key — that one can halt the fleet and reset the "
                         "database. Stored in your user environment, never in a file.")
        ttk.Button(f, text="Test connection", command=self._test_control)\
            .grid(row=4, column=0, sticky="w")
        self.control_out = tk.Text(f, height=10, wrap="word")
        self.control_out.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=10)
        f.rowconfigure(5, weight=1)

        ttk.Label(f, text="Lineage (the challenge being hedged)",
                  font=("", 11, "bold")).grid(row=6, column=0, columnspan=3,
                                              sticky="w", pady=(10, 4))
        self._row(f, 7, "Account id", self.v["lineage"], width=12)
        bar = ttk.Frame(f); bar.grid(row=8, column=0, columnspan=3, sticky="w")
        ttk.Button(bar, text="Use the one that is open",
                   command=self._fetch_lineage).pack(side="left")
        ttk.Button(bar, text="Open a new challenge…",
                   command=self._open_lineage).pack(side="left", padx=6)

    def _test_control(self):
        self._say("testing the control host…")
        url, key = self.v["control"].get(), self.v["key"].get()
        lines = []
        h = api(url, key, "/health")
        lines.append(f"/health          {h.get('status') or h.get('error')}")
        m = api(url, key, "/factory/mandate")
        if m.get("_http") == 401:
            lines.append("/factory/mandate 401 — the master key is wrong")
        elif m.get("mandate"):
            md = m["mandate"]
            lines.append(f"/factory/mandate lineage {md['lineage_id']} · stage "
                         f"{md['stage']} · K {md['k_per_percent']:.2f}")
            lines.append(f"                 execute={md['execute']} "
                         f"confirm={md['require_confirm']} "
                         f"symbols={md.get('symbol_map')}")
        else:
            lines.append(f"/factory/mandate {m.get('reason') or m.get('error')}")
        self.control_out.delete("1.0", "end")
        self.control_out.insert("1.0", "\n".join(lines))
        self._say("control host checked")

    def _fetch_lineage(self):
        st = api(self.v["control"].get(), self.v["key"].get(), "/factory/mandate")
        md = st.get("mandate")
        if md:
            self.v["lineage"].set(str(md["lineage_id"]))
            self._say(f"using lineage {md['lineage_id']}")
        else:
            messagebox.showinfo("No lineage",
                                "Nothing is on the line. Open a challenge first.")

    def _open_lineage(self):
        win = tk.Toplevel(self); win.title("Open a challenge"); win.grab_set()
        firm, fee = tk.StringVar(value="fundednext-100k"), tk.StringVar(value="550")
        ttk.Label(win, text="Firm id").grid(row=0, column=0, padx=8, pady=8, sticky="w")
        ttk.Entry(win, textvariable=firm, width=28).grid(row=0, column=1, padx=8)
        ttk.Label(win, text="Fee you PAID").grid(row=1, column=0, padx=8, sticky="w")
        ttk.Entry(win, textvariable=fee, width=28).grid(row=1, column=1, padx=8)
        ttk.Label(win, text="The firm's numbers ARE the stage parameters.\n"
                            "The fee becomes the sunk cost the hedge must recover.",
                  foreground="#777").grid(row=2, column=0, columnspan=2,
                                          padx=8, pady=8, sticky="w")

        def go():
            r = api(self.v["control"].get(), self.v["key"].get(),
                    "/factory/lineage", {"firm_id": firm.get().strip(),
                                         "fee": float(fee.get() or 0)})
            if not r.get("ok"):
                messagebox.showerror("Refused", r.get("reason") or r.get("error")
                                     or str(r)); return
            self.v["lineage"].set(str(r["account_id"]))
            messagebox.showinfo(
                "Open",
                f"Lineage {r['account_id']}\n\n"
                f"K = {r['k_per_percent']:.2f} per 1%\n"
                f"A full max-loss returns {r['expected_fail_gain']:.2f}\n"
                f"Passing this stage costs {r['expected_pass_cost']:.2f}\n\n"
                f"That the recovery equals the fee IS the model.")
            win.destroy()
        ttk.Button(win, text="Open", command=go).grid(row=3, column=1,
                                                      sticky="e", padx=8, pady=8)

    # -- tabs 2 and 3 -----------------------------------------------------
    def _terminal_picker(self, f, r, var):
        box = ttk.Combobox(f, textvariable=var, values=self.terminals, width=66)
        box.grid(row=r, column=1, sticky="we", pady=4, padx=(8, 4))
        ttk.Button(f, text="Browse…",
                   command=lambda: self._browse(var)).grid(row=r, column=2, padx=4)

    def _browse(self, var):
        p = filedialog.askopenfilename(title="Pick terminal64.exe",
                                       filetypes=[("MT5 terminal", "terminal64.exe")])
        if p:
            var.set(p)

    def _tab_prop(self, f):
        ttk.Label(f, text="The prop account — watched, never traded",
                  font=("", 11, "bold")).grid(row=0, column=0, columnspan=3,
                                              sticky="w", pady=(0, 8))
        ttk.Label(f, text="Terminal").grid(row=1, column=0, sticky="w")
        self._terminal_picker(f, 1, self.v["p_path"])
        self._row(f, 2, "Login", self.v["p_login"], width=20)
        self._row(f, 3, "INVESTOR password", self.v["p_pass"], show="•")
        self._row(f, 4, "Server", self.v["p_server"])
        self._row(f, 5, "Symbol", self.v["p_symbol"], width=20)
        self._hint(f, 6,
                   "Use a SECOND MT5 install for this, not the one you trade in, and log "
                   "it in with the INVESTOR (read-only) password. The agent then cannot "
                   "place an order on the prop account even if something tried — which is "
                   "the compliance argument, and it is structural rather than a promise.\n\n"
                   "The symbol is this broker's own name for the instrument, which is "
                   "usually the plain one. It is what the watcher filters on, so a name "
                   "the prop broker does not list means it sees no trades at all and "
                   "reports nothing wrong.")
        ttk.Button(f, text="Test this account",
                   command=lambda: self._test_mt5("p")).grid(row=7, column=0, sticky="w")
        self.prop_out = tk.Text(f, height=12, wrap="word")
        self.prop_out.grid(row=8, column=0, columnspan=3, sticky="nsew", pady=10)
        f.rowconfigure(8, weight=1)

    def _tab_hedge(self, f):
        ttk.Label(f, text="The personal account — where the mirror is placed",
                  font=("", 11, "bold")).grid(row=0, column=0, columnspan=3,
                                              sticky="w", pady=(0, 8))
        ttk.Label(f, text="Terminal").grid(row=1, column=0, sticky="w")
        self._terminal_picker(f, 1, self.v["h_path"])
        self._row(f, 2, "Login", self.v["h_login"], width=20)
        self._row(f, 3, "Password", self.v["h_pass"], show="•")
        self._row(f, 4, "Server", self.v["h_server"])
        self._row(f, 5, "Symbol here", self.v["symbol"], width=20)
        self._hint(f, 6,
                   "This one needs Algo Trading ON (Tools → Options → Expert Advisors, "
                   "and the toolbar button). The test below checks it, along with the "
                   "leverage — the measured peak hedge is 5 lots of gold, which needs "
                   "1:500 and cannot be placed at 1:200.\n\n"
                   "Symbol here is THIS broker's name, suffix and all — Exness raw "
                   "accounts use XAUUSDr. It does not have to match the prop side; the "
                   "pair of names is exactly what the agent maps between.")
        ttk.Button(f, text="Test this account",
                   command=lambda: self._test_mt5("h")).grid(row=7, column=0, sticky="w")
        self.hedge_out = tk.Text(f, height=12, wrap="word")
        self.hedge_out.grid(row=8, column=0, columnspan=3, sticky="nsew", pady=10)
        f.rowconfigure(8, weight=1)

    def _test_mt5(self, which: str):
        out = self.prop_out if which == "p" else self.hedge_out
        self._say("connecting… (a separate process, so it cannot steal the agent's link)")
        out.delete("1.0", "end"); out.insert("1.0", "connecting…"); self.update()
        r = probe(self.v[f"{which}_path"].get(), self.v[f"{which}_login"].get(),
                  self.v[f"{which}_pass"].get(), self.v[f"{which}_server"].get(),
                  (self.v["symbol"] if which == "h"
                   else self.v["p_symbol"]).get())
        lines = []
        if not r.get("ok"):
            lines.append("COULD NOT CONNECT")
            lines.append(r.get("error", ""))
        else:
            lines.append(f"connected   login {r['login']} on {r['server']}")
            lines.append(f"balance     {r['balance']:,.2f} {r['currency']}"
                         f"   equity {r['equity']:,.2f}")
            lines.append(f"leverage    1:{r['leverage']}")
            lines.append(f"open positions  {r['positions']}")
            lines.append("")
            if which == "p":
                if r["trade_allowed"]:
                    lines.append("WARNING — this login CAN trade.")
                    lines.append("You are using the master password. Use the INVESTOR "
                                 "one: read-only by construction beats read-only by "
                                 "intention. It will still work, but the guarantee is "
                                 "weaker.")
                else:
                    lines.append("read-only — correct. This login cannot place an order.")
            else:
                if not r["trade_allowed"]:
                    lines.append("BLOCKED — trading is not allowed on this terminal.")
                    lines.append("Turn on Algo Trading (Tools → Options → Expert "
                                 "Advisors, and the toolbar button). The agent refuses "
                                 "to start like this rather than run and hedge nothing.")
                else:
                    lines.append("trading allowed — good.")
                if r["leverage"] and r["leverage"] < 500:
                    lines.append(f"WARNING — leverage 1:{r['leverage']}. The measured "
                                 f"peak hedge is 5 lots of gold; that needs 1:500.")
            want = (self.v["symbol"] if which == "h" else self.v["p_symbol"]).get()
            if (sym := r.get("symbol")):
                lines.append("")
                lines.append(f"symbol {sym['name']}: point {sym['point']}, "
                             f"min lot {sym['min_lot']}, step {sym['lot_step']}, "
                             f"${sym['point_value']} per point per lot")
            else:
                lines.append("")
                lines.append(f"SYMBOL {want!r} NOT FOUND on this broker — check the "
                             f"exact name in Market Watch (Exness raw suffixes it, "
                             f"e.g. XAUUSDr).")
        out.delete("1.0", "end"); out.insert("1.0", "\n".join(lines))
        self._say("done")

    # -- tab 4 ------------------------------------------------------------
    def _tab_run(self, f):
        ttk.Button(f, text="Save configuration", command=self._save)\
            .grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="writes agents\\*.yaml and stores the passwords in your "
                          "user environment", foreground="#777")\
            .grid(row=0, column=1, sticky="w", padx=8)

        mode = ttk.LabelFrame(f, text="Mode", padding=10)
        mode.grid(row=1, column=0, columnspan=3, sticky="we", pady=(12, 0))
        ttk.Checkbutton(mode, text="Place real orders (execute)",
                        variable=self.exec_var).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(mode, text="Hold each hedge for a click on the dashboard",
                        variable=self.confirm_var).grid(row=1, column=0, sticky="w")
        ttk.Label(mode, wraplength=820, justify="left", foreground="#777",
                  text="Two independent switches guard each of these, and the "
                       "cautious side wins: a hedge goes out only when THIS host "
                       "and the dashboard both say execute, and either one can "
                       "demand a click. So unticking execute here parks this "
                       "machine in shadow no matter what the dashboard says — "
                       "and ticking it does nothing until the dashboard agrees.")\
            .grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))

        box = ttk.LabelFrame(f, text="Agents", padding=10)
        box.grid(row=2, column=0, columnspan=3, sticky="we", pady=12)
        self.prop_state = tk.StringVar(value="stopped")
        self.hedge_state = tk.StringVar(value="stopped")
        for i, (label, var, agent) in enumerate((
                ("prop  (watches FundedNext)", self.prop_state, self.prop_agent),
                ("hedge (places the mirror)", self.hedge_state, self.hedge_agent))):
            ttk.Label(box, text=label, width=30).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Label(box, textvariable=var, width=10).grid(row=i, column=1)
            ttk.Button(box, text="Start",
                       command=lambda a=agent: self._start(a)).grid(row=i, column=2, padx=4)
            ttk.Button(box, text="Stop",
                       command=lambda a=agent: a.stop()).grid(row=i, column=3, padx=4)

        ttk.Label(f, text="They are two processes on purpose: the MetaTrader5 package "
                          "binds one process to one terminal, so a single process cannot "
                          "watch one account and trade another.",
                  foreground="#777", wraplength=820, justify="left")\
            .grid(row=3, column=0, columnspan=3, sticky="w")

        self.log = tk.Text(f, height=20, wrap="none", bg="#111", fg="#ccc",
                           insertbackground="#ccc")
        self.log.grid(row=4, column=0, columnspan=3, sticky="nsew", pady=10)
        ttk.Scrollbar(f, command=self.log.yview).grid(row=4, column=3, sticky="ns")
        f.rowconfigure(4, weight=1); f.columnconfigure(2, weight=1)

    def _start(self, agent: Agent):
        if not agent.cfg.exists():
            messagebox.showerror("No configuration",
                                 "Save the configuration first (the button above)."); return
        agent.start()
        self._say(f"{agent.role} starting…")

    # -- persistence -------------------------------------------------------
    def _save(self):
        missing = [k for k in ("p_path", "p_login", "p_server",
                               "h_path", "h_login", "h_server")
                   if not self.v[k].get().strip()]
        if missing:
            messagebox.showerror("Incomplete",
                                 "Fill in both accounts first — terminal, login and "
                                 "server for each."); return

        AGENTS.mkdir(exist_ok=True)
        hedge_sym = self.v["symbol"].get().strip() or "XAUUSD"
        prop_sym = self.v["p_symbol"].get().strip() or hedge_sym
        common = (f"control_url: {self.v['control'].get().strip()}\n"
                  f"dashboard_key_env: PH_MASTER_KEY\n"
                  f"bus: http\n"
                  f"poll_interval_ms: 250\n"
                  f"lineage_id: {self.v['lineage'].get().strip() or 'auto'}\n"
                  f"state_dir: {Path(os.environ.get('ProgramData', 'C:/')) / 'prop_hedge'}\n"
                  f"log_level: INFO\n")
        head = "# Written by prop_hedge.setup_gui. Passwords are NOT here — they live\n" \
               "# in your user environment, which is where config.py reads them from.\n"

        (AGENTS / "prop.yaml").write_text(
            head + "role: prop\nnode_id: prop-pc-1\n" + common +
            f"watch_symbol: {prop_sym}\nstarting_balance: 100000\nmax_loss_pct: 0.10\n"
            "terminal:\n"
            f"  terminal_path: {self.v['p_path'].get().strip()}\n"
            f"  login: {self.v['p_login'].get().strip()}\n"
            f"  password_env: PH_PROP_PASSWORD\n"
            f"  server: {self.v['p_server'].get().strip()}\n", encoding="utf-8")

        (AGENTS / "hedge.yaml").write_text(
            head + "role: hedge\nnode_id: hedge-pc-1\n" + common +
            # Whatever the Run tab shows -- which on a first run is shadow, and
            # afterwards is whatever was last chosen. Both the server and this
            # file must say execute before an order goes out, so this is one of
            # two independent switches, not the whole arming.
            f"execute: {str(self.exec_var.get()).lower()}\n"
            f"require_confirm: {str(self.confirm_var.get()).lower()}\n"
            f"symbol_map: {prop_sym}:{hedge_sym}\n"
            "terminal:\n"
            f"  terminal_path: {self.v['h_path'].get().strip()}\n"
            f"  login: {self.v['h_login'].get().strip()}\n"
            f"  password_env: PH_HEDGE_PASSWORD\n"
            f"  server: {self.v['h_server'].get().strip()}\n", encoding="utf-8")

        # User scope, so no admin prompt. setx truncates past 1024 chars, which
        # none of these come close to. A BLANK box leaves the stored value alone
        # -- it means "unchanged", never "erase it", or re-saving after opening
        # the window would wipe the passwords it did not display.
        for name, value in (("PH_MASTER_KEY", self.v["key"].get()),
                            ("PH_PROP_PASSWORD", self.v["p_pass"].get()),
                            ("PH_HEDGE_PASSWORD", self.v["h_pass"].get())):
            if value:
                subprocess.run(["setx", name, value], capture_output=True,
                               creationflags=NO_WINDOW)
                os.environ[name] = value        # so Start works without a restart

        self._remember()
        messagebox.showinfo("Saved",
                            "Configuration written to agents\\prop.yaml and "
                            "agents\\hedge.yaml.\n\nPasswords stored in your user "
                            "environment.\n\nYou can Start the agents now.")
        self._say("configuration saved")

    def _remember(self):
        """Everything except the passwords, so the window reopens where you left it."""
        keep = {k: v.get() for k, v in self.v.items()
                if not k.endswith("pass") and k != "key"}
        (AGENTS / ".setup.json").write_text(json.dumps(keep, indent=2), encoding="utf-8")

    def _load_existing(self):
        # The secrets are not in .setup.json and never will be -- they live in
        # the user environment. Reading them back means they are typed once
        # rather than once per launch, and an empty box now honestly means
        # "nothing is stored" instead of "not reloaded".
        for name, var in (("PH_MASTER_KEY", "key"),
                          ("PH_PROP_PASSWORD", "p_pass"),
                          ("PH_HEDGE_PASSWORD", "h_pass")):
            if (value := stored_secret(name)):
                self.v[var].set(value)
                os.environ[name] = value

        f = AGENTS / ".setup.json"
        if f.exists():
            try:
                for k, val in json.loads(f.read_text(encoding="utf-8")).items():
                    if k in self.v:
                        self.v[k].set(val)
            except Exception:
                pass
        hedge_cfg = AGENTS / "hedge.yaml"
        if hedge_cfg.exists():
            for line in hedge_cfg.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("execute:"):
                    self.exec_var.set(line.split(":", 1)[1].strip() == "true")
                elif line.startswith("require_confirm:"):
                    self.confirm_var.set(line.split(":", 1)[1].strip() == "true")

        for which, cfg in (("p", AGENTS / "prop.yaml"), ("h", AGENTS / "hedge.yaml")):
            if not cfg.exists():
                continue
            for line in cfg.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                for key, var in (("terminal_path:", f"{which}_path"),
                                 ("login:", f"{which}_login"),
                                 ("server:", f"{which}_server")):
                    if line.startswith(key) and not self.v[var].get():
                        self.v[var].set(line.split(":", 1)[1].strip())

    # -- loop --------------------------------------------------------------
    def _drain(self):
        while True:
            try:
                role, line = self.logq.get_nowait()
            except queue.Empty:
                break
            self.log.insert("end", f"[{role}] {line}\n")
            self.log.see("end")
        self.prop_state.set("running" if self.prop_agent.running else "stopped")
        self.hedge_state.set("running" if self.hedge_agent.running else "stopped")
        self.after(300, self._drain)

    def _close(self):
        if (self.prop_agent.running or self.hedge_agent.running) and not messagebox.askyesno(
                "Agents are running",
                "Stop both agents and close?\n\nAny live hedges keep their mirrored "
                "SL/TP and will still exit where the prop trade does — but nothing "
                "will be watching them."):
            return
        self.prop_agent.stop()
        self.hedge_agent.stop()
        self.destroy()


def main() -> int:
    App().mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
