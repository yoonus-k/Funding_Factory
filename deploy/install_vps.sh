#!/bin/bash
# The Funding Factory agents on the fleet VPS. Run from the directory holding
# `prop_hedge/`:
#
#     bash deploy/install_vps.sh
#
# Idempotent: run it again after every code change. It never overwrites the
# agent YAML or the secrets file once they exist, because those are the two
# things an operator edits.
#
#
# WHY THE APP LIVES INSIDE THE WINE PREFIX
# ----------------------------------------
# The agents must talk to MetaTrader 5, whose Python package is Windows-only,
# so they run under a Windows Python inside the prefix (`C:\PyFactory`). The
# app therefore sits at `C:\FundingFactory` -- one tree that BOTH interpreters
# can see: the Wine python by its Windows path, and the Linux python (which
# runs the setup window, because Tk and systemctl both work properly there) by
# its unix path. Two trees would drift.
#
# WHY THE SECRETS DO NOT
# ----------------------
# `/opt/prop_hedge/prop_hedge.env` is outside the app tree precisely so that
# redeploying the app cannot touch it. It is 0600 and read by three things:
# systemd's `EnvironmentFile=`, the setup window, and nothing else.
#
# WHY THE TERMINALS ARE NEVER LOGGED IN
# -------------------------------------
# Six MT5 terminals share this prefix and they belong to a copy-trading fleet.
# `mt5.initialize(login=...)` re-logs the TERMINAL, not the caller, so an agent
# with credentials would sign one of them out at boot with nobody watching.
# Every config written here sets `attach_only: true`, which makes the agent
# attach to whatever account the terminal already holds and treat `login` as an
# assertion instead. See `TerminalConfig.attach_only`.
set -euo pipefail

APP=/root/.wine/drive_c/FundingFactory
SECRET_DIR=/opt/prop_hedge
ENV_FILE=$SECRET_DIR/prop_hedge.env
WINE_PY='C:\PyFactory\python.exe'
WINE_PY_UNIX=/root/.wine/drive_c/PyFactory/python.exe
PREFIX=/root/.wine

[ -d src/prop_hedge ] || { echo "!! run from the repo root (the one holding src/prop_hedge/): bash deploy/install_vps.sh" >&2; exit 1; }
# -f, not -x: the interpreter is launched through `wine`, which does not
# care about the unix execute bit, and the NuGet zip it came out of does not
# set one.
[ -f "$WINE_PY_UNIX" ] || { echo "!! no Wine python at $WINE_PY_UNIX" >&2; exit 1; }

echo "[1/8] Staging the app into $APP"
STAGE=$APP.stage
rm -rf "$STAGE" && mkdir -p "$STAGE"
# **SRC IN THE REPO, FLAT ON THE AGENT.** The agent imports `prop_hedge`
# from its working directory rather than from an install, so the layout at
# C:\FundingFactory must not gain a src/ level -- only the repo did.
cp -r src/prop_hedge "$STAGE/"
[ -d tests ] && cp -r tests "$STAGE/" || true
[ -d deploy ] && cp -r deploy "$STAGE/" || true
# ops/ and the .bat are Windows-desktop helpers this host never runs, but two
# tests read them to check the launcher has not drifted. Shipping them is
# cheaper than a suite with two permanent failures nobody reads any more.
#
# This said Tools/ until the capitalised directory was dissolved. Those two
# helpers are in ops/ now, and a `[ -d ]` guard fails SILENTLY -- the stage
# would simply not have them and the tests would fail on the box only.
[ -d ops ] && cp -r ops "$STAGE/" || true
# **THE desktop/ DIRECTORY IS PRESERVED, NOT FLATTENED.** `test_setup_gui`
# reads the launcher at `desktop/Funding Factory.bat` to check it has not
# drifted, so copying it to the stage root would leave the test looking for a
# file that is on the box under a different name.
mkdir -p "$STAGE/desktop"
# The whole directory: the launcher, the icon, AND the two helpers that
# moved here out of ops/. test_setup_gui reads the .ps1 and the .ico by
# path, and a `[ -d ]`-style miss fails silently on the box only.
cp -r desktop/. "$STAGE/desktop/" 2>/dev/null || true
cp pyproject.toml "$STAGE/" 2>/dev/null || true
find "$STAGE" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
# The configs are operator state: carry the existing ones across the swap.
mkdir -p "$STAGE/agents"
if [ -d "$APP/agents" ]; then cp -a "$APP/agents/." "$STAGE/agents/" 2>/dev/null || true; fi
# Stage and SWAP, never copy over the top: a merge leaves deleted modules behind
# and a half-written tree is a running agent's import error.
rm -rf "$APP.old"
[ -d "$APP" ] && mv "$APP" "$APP.old"
mv "$STAGE" "$APP"
mkdir -p "$PREFIX/drive_c/ProgramData/prop_hedge"

echo "[2/8] Secrets at $ENV_FILE"
mkdir -p "$SECRET_DIR"
ln -sfn "$APP" "$SECRET_DIR/app"
if [ ! -f "$ENV_FILE" ]; then
    # The agents authenticate with the MASTER key, which this box already has
    # under its control-plane name. Seeding it here means the install needs no secret
    # typed in, and the dashboard key is deliberately NOT copied: it opens
    # different doors and the two get confused constantly.
    MK=$(sed -n 's/^TRADESYNC_MASTER_KEY=//p' /opt/tradesync/tradesync.env | head -1)
    {
        echo "# Secrets for the Funding Factory agents. Root-only."
        echo "# Read by systemd (EnvironmentFile=) and by the setup window."
        echo "PH_MASTER_KEY=${MK}"
        echo "# The hedge terminal's password. Only needed if attach_only is"
        echo "# ever turned off -- an attaching agent never logs anything in."
        echo "PH_HEDGE_PASSWORD="
        echo "PH_PROP_PASSWORD="
    } > "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"
grep -q '^PH_MASTER_KEY=.\+' "$ENV_FILE" && echo "      PH_MASTER_KEY present" \
    || echo "      !! PH_MASTER_KEY is EMPTY - the agents cannot authenticate"

echo "[3/8] Wine python dependencies"
# numpy is PINNED. 2.x calls ucrtbase.crealf, which Wine 10 does not implement,
# and the MetaTrader5 import dies with an unimplemented-function abort.
WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY_UNIX" -m pip install --quiet \
    "numpy==1.26.4" "MetaTrader5>=5.0.45" PyYAML < /dev/null 2>&1 | tail -2 || true
WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY_UNIX" -c \
    "import MetaTrader5, yaml, numpy; print('      MT5', MetaTrader5.__version__, 'numpy', numpy.__version__)" \
    < /dev/null 2>&1 | grep -v '^wine:' | tail -1

# Substitute a broker login into a config just written, or say loudly that it
# is still 0. **IT WARNS AND CARRIES ON RATHER THAN REFUSING**: the rest of
# this script lays down the Wine prefix, the terminals, systemd and the heal
# timer, and aborting eight steps in over a number that takes ten seconds to
# edit would be the worst trade available. An agent on login 0 cannot attach
# to anything, so the failure is loud at the right moment anyway.
_set_login() {
  local file="$1" login="$2" role="$3" var="$4"
  if [ -n "$login" ]; then
    sed -i "s/^  login: 0$/  login: $login/" "$file"
    echo "      wrote agents/$role.yaml (login $login)"
  else
    echo "      wrote agents/$role.yaml -- !! login is 0 !!"
    echo "         set it:  sed -i 's/login: 0/login: <yours>/' $file"
    echo "         or re-run with $var=<yours> after deleting that file"
  fi
}

echo "[4/8] Agent configs (written once, never overwritten)"
mkdir -p "$APP/agents"
if [ ! -f "$APP/agents/prop.yaml" ]; then
cat > "$APP/agents/prop.yaml" <<'EOF'
# The PROP side: read-only, and read-only twice over. `ReadOnly` raises in this
# process before any write can reach a broker, and `attach_only` means the
# agent never logs the terminal in either.
#
# MT5-1 is the PROP terminal: the firm's evaluation account. Its startup.ini
# attaches `Trade_S` on XAUUSD H1, so the copy fleet's master fills it -- and
# those fills are exactly what this agent watches and the hedge mirrors.
# Whether the copier actually sends anything is NOT decided here: an unbound
# node receives nothing, and `fleet.bind_node` is the switch (it permits a
# slave on a factory account only while the prop agent is watching it).
#
# **THE LOGIN SHIPS AS 0 AND YOU MUST SET IT.** It was a real account number
# baked into this script, so a second operator's install came up pointed at
# somebody else's evaluation. Pass PROP_LOGIN=... to this script, or edit the
# file afterwards -- the block below is written once and never overwritten.
role: prop
node_id: prop-vps-fn-p2
# The control host is on this same box. Loopback skips Caddy, TLS and DNS, so
# the agents keep working if any of those break.
control_url: http://127.0.0.1:8080
dashboard_key_env: PH_MASTER_KEY
bus: direct
poll_interval_ms: 50
lineage_id: auto
state_dir: C:\ProgramData\prop_hedge
log_level: INFO
direct_bind: 127.0.0.1:8772
direct_peer: http://127.0.0.1:8771
watch_symbol: XAUUSD
starting_balance: 100000
# FundedNext 2-Step: 10% total max loss. The DAILY limit is not here on
# purpose -- that one comes from the firm's own row on the control host.
max_loss_pct: 0.10
terminal:
  terminal_path: C:\MT5-1\terminal64.exe
  login: 0
  attach_only: true
EOF
_set_login "$APP/agents/prop.yaml" "${PROP_LOGIN:-}" prop PROP_LOGIN
else
echo "      agents/prop.yaml exists - left alone"
fi

if [ ! -f "$APP/agents/hedge.yaml" ]; then
cat > "$APP/agents/hedge.yaml" <<'EOF'
# The HEDGE side. The only account in this system anything writes to.
#
# MT5-2 is the HEDGE terminal: a REAL retail account at a broker that is not a
# prop firm, which is the only account in this system anything writes to.
#
# **THE LOGIN SHIPS AS 0 AND YOU MUST SET IT** -- pass HEDGE_LOGIN=... or edit
# the file afterwards. Same reason as the prop block above.
role: hedge
node_id: hedge-vps-exness
control_url: http://127.0.0.1:8080
dashboard_key_env: PH_MASTER_KEY
bus: direct
poll_interval_ms: 50
lineage_id: auto
state_dir: C:\ProgramData\prop_hedge
log_level: INFO
direct_bind: 127.0.0.1:8771
execute: true
require_confirm: false
# **THE IDENTITY MAP IS STATED, NOT OMITTED.** An absent map warns that the
# two brokers probably do not name symbols alike -- "Exness usually does not"
# -- and this file used to carry `XAUUSD:XAUUSDr` on exactly that assumption.
# Asked on 11 Nov 2026, the live account answers with six XAU symbols and the
# gold one is plainly `XAUUSD`; there is no XAUUSDr on it, and a map pointing
# at a symbol that does not exist is a hedge that cannot be placed.
#
# What DOES differ is the quote: FundedNext prices gold to 2 decimals, Exness
# to 3. `Session._px` rounds every crossing to the destination's digits.
symbol_map: XAUUSD:XAUUSD
terminal:
  terminal_path: C:\MT5-2\terminal64.exe
  login: 0
  attach_only: true
EOF
_set_login "$APP/agents/hedge.yaml" "${HEDGE_LOGIN:-}" hedge HEDGE_LOGIN
else
echo "      agents/hedge.yaml exists - left alone"
fi

echo "[5/8] systemd units"
for ROLE in prop hedge; do
cat > /etc/systemd/system/prop-hedge-$ROLE.service <<EOF
[Unit]
Description=Funding Factory $ROLE agent
# The terminal has to exist before anything can attach to it. tradesync is
# Wants, not Requires: an agent that starts while the API is down should come
# up and keep retrying, not refuse to exist.
After=mt5-fleet.service tradesync.service
Requires=mt5-fleet.service
Wants=tradesync.service
# on-failure plus a burst limit, not always: a role that cannot start should
# stay down and be VISIBLE. prop-hedge-heal.timer is what picks it back up,
# and it logs when it does.
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory=$APP
Environment=WINEPREFIX=$PREFIX
Environment=WINEDEBUG=-all
Environment=DISPLAY=:20
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/wine $WINE_PY_UNIX -u -m prop_hedge --role $ROLE --config agents/$ROLE.yaml
# SIGTERM and time to use it. The supervisor flushes its outbox on the way out
# and leaves the hedges sitting on their mirrored brackets, so a hard kill is
# the difference between a clean handover and an unaccounted position.
KillSignal=SIGTERM
TimeoutStopSec=45
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
done

# One prop agent per account: `prop-hedge-prop@2` runs agents/prop-2.yaml. The
# dashboard makes the config and enables the instance when a challenge is wired
# to a terminal.
sed -e 's/^Description=.*/Description=Funding Factory prop agent %i/' \
    -e 's#agents/prop.yaml#agents/prop-%i.yaml#' \
    /etc/systemd/system/prop-hedge-prop.service \
    > /etc/systemd/system/prop-hedge-prop@.service

cat > /etc/systemd/system/prop-hedge-heal.service <<'EOF'
[Unit]
# Restart=on-failure gives up after its burst limit, and that is on purpose --
# but a unit that has given up is a unit that is down for good with no human in
# the path. This is the thing that notices. It only ever touches a unit that is
# ENABLED, so an agent deliberately switched off stays off.
Description=Restart a Funding Factory agent that has given up
After=prop-hedge-prop.service prop-hedge-hedge.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/factory heal
EOF

cat > /etc/systemd/system/prop-hedge-heal.timer <<'EOF'
[Unit]
Description=Check every two minutes that both Funding Factory agents are up

[Timer]
# Not at boot: the terminals need time to come up before anything concludes an
# agent has failed to attach to one.
OnBootSec=10min
OnUnitActiveSec=2min
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF

echo "[6/8] /usr/local/bin/factory"
cat > /usr/local/bin/factory <<'EOF'
#!/bin/bash
# The Funding Factory agents: start them, stop them, say why they are not up.
#
# One entry point so that the desktop icons, the heal timer and a human at a
# prompt all go through the same code -- the alternative is three slightly
# different opinions about what "running" means.
set -uo pipefail
APP=/root/.wine/drive_c/FundingFactory
ENV_FILE=/opt/prop_hedge/prop_hedge.env
UNITS=(prop-hedge-prop.service prop-hedge-hedge.service)
# Every further prop account: its config is what says it exists.
for f in "$APP"/agents/prop-[0-9]*.yaml; do
    [ -f "$f" ] || continue
    n=$(basename "$f" .yaml); UNITS+=("prop-hedge-prop@${n#prop-}.service")
done
# unit -> its config's name under agents/
cfg_of() { case "$1" in prop-hedge-hedge.service) echo hedge;;
                        prop-hedge-prop@*) n=${1#prop-hedge-prop@}; echo "prop-${n%.service}";;
                        *) echo prop;; esac; }
export WINEPREFIX=/root/.wine WINEDEBUG=-all DISPLAY=${DISPLAY:-:20}
# The agents get these from systemd's `EnvironmentFile=`. Anything this script
# runs in the FOREGROUND -- doctor's config check, the setup window -- has to
# load them itself, or it reports a missing master key that is not missing.
set -a; . "$ENV_FILE" 2>/dev/null || true; set +a

unit_for() { case "$1" in prop-[0-9]*) echo "prop-hedge-prop@${1#prop-}.service";;
                          prop) echo prop-hedge-prop.service;;
                          hedge) echo prop-hedge-hedge.service;;
                          *) echo "$1";; esac; }

targets() { if [ $# -ge 1 ] && [ -n "$1" ]; then unit_for "$1"; else printf '%s\n' "${UNITS[@]}"; fi; }

case "${1:-status}" in

status)
    for u in "${UNITS[@]}"; do
        # `systemctl is-enabled` PRINTS "disabled" and ALSO exits non-zero, so
        # an `|| echo -` fallback fires as well and the substitution comes back
        # two lines long, which tears the columns apart. Capture, then default.
        en=$(systemctl is-enabled "$u" 2>/dev/null); en=${en:-unknown}
        ac=$(systemctl is-active  "$u" 2>/dev/null); ac=${ac:-unknown}
        st=$(systemctl show "$u" -p ExecMainStatus --value 2>/dev/null)
        printf '%-28s %-9s %-11s exit=%s\n' "$u" "$en" "$ac" "${st:-?}"
    done
    echo
    # MT5-N, not processes: see the same count in `doctor`.
    echo "terminals: $(pgrep -af 'MT5-[0-9M].terminal64.exe' 2>/dev/null                        | grep -o 'MT5-[0-9M]' | sort -u | tr '
' ' ')"
    echo "control  : $(systemctl is-active tradesync)"
    ;;

start|stop|restart)
    verb=$1; shift || true
    for u in $(targets "${1:-}"); do systemctl "$verb" "$u" && echo "$verb $u"; done
    ;;

logs)
    shift || true
    if [ -n "${1:-}" ]; then journalctl -u "$(unit_for "$1")" -n 200 -f --output=cat
    else journalctl -u 'prop-hedge-prop*' -u prop-hedge-hedge -n 200 -f; fi
    ;;

go)
    # The go-live step. Deliberately not done by the installer: enabling these
    # is what makes them start at boot, and that must be a decision someone
    # made rather than a side effect of deploying code.
    /usr/local/bin/factory doctor || { echo; echo "refusing to enable - fix the above first"; exit 1; }
    systemctl enable --now "${UNITS[@]}"
    systemctl enable --now prop-hedge-heal.timer
    echo "enabled and started; they will come back after a reboot"
    ;;

off)
    systemctl disable --now "${UNITS[@]}" 2>/dev/null
    systemctl disable --now prop-hedge-heal.timer 2>/dev/null
    echo "disabled and stopped"
    ;;

heal)
    # ONLY ever touches a unit that is ENABLED: an agent switched off on
    # purpose must stay off.
    #
    # Two different failures, and the second is the dangerous one:
    #
    #   DEAD    the unit is not active. Restart=on-failure has given up after
    #           its burst limit, which is correct and also means nobody is
    #           coming. `reset-failed` first or `start` refuses.
    #
    #   QUIET   the process is alive and has stopped talking to the control
    #           host. Every outward sign reads healthy while nothing is being
    #           hedged -- this is exactly what happened to the terminals on 1
    #           and 2 September, and it is the reason this check exists rather
    #           than just a liveness one.
    DB=${TRADESYNC_DB:-/opt/tradesync/tradesync.db}
    STALE=${FACTORY_STALE_S:-180}
    for u in "${UNITS[@]}"; do
        systemctl is-enabled "$u" >/dev/null 2>&1 || continue
        role=$(cfg_of "$u")

        if ! systemctl is-active "$u" >/dev/null 2>&1; then
            logger -t factory-heal "$u is enabled but not active - restarting"
            echo "healing $u (not active)"
            systemctl reset-failed "$u" 2>/dev/null
            systemctl start "$u"
            continue
        fi

        # Give a freshly started agent longer than STALE to file its first
        # heartbeat, or heal restarts it in a loop it can never win.
        mono=$(systemctl show "$u" -p ActiveEnterTimestampMonotonic --value 2>/dev/null)
        up=$(awk -v m="${mono:-0}" '{printf "%d", $1 - m/1000000}' /proc/uptime)
        [ "${up:-0}" -lt "$((STALE * 2))" ] && continue

        node=$(sed -n 's/^node_id: *//p' "$APP/agents/$role.yaml" | head -1)
        [ -n "$node" ] || continue
        age=$(sqlite3 "$DB" "PRAGMA busy_timeout=5000;
              SELECT CAST((julianday('now') - julianday(MAX(last_ping)))*86400 AS INT)
                FROM factory_heartbeat WHERE node_id='$node';" 2>/dev/null)
        # No row at all means it has never reported; that is a setup problem,
        # not something a restart fixes, so leave it alone and visible.
        case "$age" in ''|*[!0-9]*) continue;; esac
        if [ "$age" -gt "$STALE" ]; then
            logger -t factory-heal "$u is up but silent for ${age}s - restarting"
            echo "healing $u (silent ${age}s)"
            systemctl restart "$u"
        fi
    done
    ;;

doctor)
    # Says what is stopping the agents from running, in the order you would
    # have to fix them. A green tick beside a thing that is not true is how you
    # come to believe you are hedged when you are not, so each line is checked,
    # never assumed.
    bad=0
    chk() { if [ "$1" = ok ]; then printf '  ok    %s\n' "$2"; else printf '  FAIL  %s\n' "$2"; bad=1; fi; }
    [ -f /root/.wine/drive_c/PyFactory/python.exe ] && chk ok "Wine python installed" || chk no "Wine python missing"
    grep -q '^PH_MASTER_KEY=.\+' "$ENV_FILE" 2>/dev/null && chk ok "PH_MASTER_KEY present" || chk no "PH_MASTER_KEY empty in $ENV_FILE"
    [ "$(systemctl is-active tradesync)" = active ] && chk ok "control host up" || chk no "tradesync is not active"
    # ONE TERMINAL IS ONE MT5-N, not one process. `wine` leaves a `start.exe`
    # wrapper beside each terminal it launches, so counting processes reported
    # five on a box running three.
    live=$(pgrep -af 'MT5-[0-9M].terminal64.exe' 2>/dev/null \
           | grep -o 'MT5-[0-9M]' | sort -u | tr '\n' ' ')
    n=$(printf '%s' "$live" | wc -w)
    [ "$n" -ge 2 ] && chk ok "terminals running ($n: $live)" || chk no "fewer than 2 terminals running ($n)"
    for u in "${UNITS[@]}"; do
        r=$(cfg_of "$u")
        # `--check` validates and exits. Never start a prop agent to find out
        # whether it starts: it would attach to a terminal and begin filing
        # events against whichever lineage happens to be live.
        out=$(cd "$APP" && wine /root/.wine/drive_c/PyFactory/python.exe -u                 -m prop_hedge --role "${r%%-*}" --config "agents/$r.yaml" --check                 < /dev/null 2>&1 | grep -v '^wine:' | tail -1)
        case "$out" in OK*) chk ok "$r config: ${out#OK }";;
                       *)   chk no "$r config: $out";; esac
    done
    exit $bad
    ;;

gui)
    # The setup window runs on the LINUX python: native Tk, and it can drive
    # systemd, which a process inside the prefix cannot.
    cd "$APP" || exit 1
    set -a; . "$ENV_FILE" 2>/dev/null; set +a
    exec python3 -m prop_hedge.setup_gui
    ;;

*)
    echo "usage: factory {status|start|stop|restart|logs|go|off|heal|doctor|gui} [prop|hedge]" >&2
    exit 2
    ;;
esac
EOF
chmod +x /usr/local/bin/factory

echo "[7/8] Desktop and menu entries"
mkdir -p /usr/share/applications /root/Desktop
TERM_EMU=$(command -v xfce4-terminal || command -v x-terminal-emulator || echo "")
mk_entry() {   # name, comment, exec, icon, file
cat > "/usr/share/applications/$5.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=$1
Comment=$2
Exec=$3
Icon=$4
Terminal=false
StartupNotify=true
Categories=Office;Finance;
EOF
cp "/usr/share/applications/$5.desktop" "/root/Desktop/$1.desktop"
chmod +x "/root/Desktop/$1.desktop"
}
mk_entry "Funding Factory" "The hedge agents: cockpit, config, start and stop" \
         "/usr/local/bin/factory gui" "utilities-system-monitor" "funding-factory"
if [ -n "$TERM_EMU" ]; then
    mk_entry "Factory Status" "Are both agents up, and why not" \
             "$TERM_EMU --title='Factory status' --hold -e '/usr/local/bin/factory doctor; echo; /usr/local/bin/factory status'" \
             "dialog-information" "funding-factory-status"
    mk_entry "Factory Logs" "Follow both agents' logs" \
             "$TERM_EMU --title='Factory logs' -e '/usr/local/bin/factory logs'" \
             "utilities-terminal" "funding-factory-logs"
fi
update-desktop-database /usr/share/applications 2>/dev/null || true

# **AND START IT WITH THE DESKTOP.** A desktop icon is no use when a maximised
# terminal is covering the desktop, and the taskbar only lists windows that are
# already open -- which is exactly how the terminals are reached. So the window
# runs all the time, like they do. mt5-desktop.service runs `startxfce4`, which
# reads this directory.
mkdir -p /root/.config/autostart
cat > /root/.config/autostart/funding-factory.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=Funding Factory
Comment=The hedge agents: cockpit, config, start and stop
Exec=/usr/local/bin/factory gui
Icon=utilities-system-monitor
Terminal=false
X-GNOME-Autostart-enabled=true
StartupNotify=false
EOF

echo "[8/8] Reloading systemd"
systemctl daemon-reload
echo
echo "installed. The agents are NOT enabled yet - that is the go-live step:"
echo
/usr/local/bin/factory doctor || true
echo
echo "  factory doctor     why they are not ready"
echo "  factory go         enable + start both, and at every boot after"
echo "  factory status     where things stand"
echo "  factory gui        the setup window on :20"
