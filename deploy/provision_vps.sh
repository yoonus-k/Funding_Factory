#!/usr/bin/env bash
# provision_vps.sh -- turn a bare Ubuntu box into one install_vps.sh can run on.
#
# **THIS IS THE LAYER THAT HAD NO INSTALLER.** `install_vps.sh` line 48 is:
#
#     [ -f "$WINE_PY_UNIX" ] || { echo "!! no Wine python at ..." >&2; exit 1; }
#
# It checks, and exits. Nothing in this repository created Wine, the Windows
# Python, the MT5 terminals or the display stack -- they were built by hand on
# the one box that exists, which is exactly the knowledge that does not survive
# being handed to someone else.
#
# THE WORKING SET THIS REPRODUCES was read off the live box on 2026-11-22 and
# is the specification, not a suggestion. The combination is version-sensitive:
#
#     Ubuntu 24.04 LTS      wine-10.0        Windows Python 3.11.9
#     numpy 1.26.4          MetaTrader5 5.0.6231
#
# **`numpy 1.26.4` IS A PIN AND IT IS LOAD-BEARING.** numpy 2.x wheels do not
# work under this Wine prefix. Do not relax it because pip offers something
# newer; the agent that fails is the one holding a live hedge.
#
#   bash deploy/provision_vps.sh --doctor          report only, change nothing
#   bash deploy/provision_vps.sh --dry-run         print the plan, change nothing
#   bash deploy/provision_vps.sh --terminals 2     do everything missing
#   bash deploy/provision_vps.sh --step wine       one step
#
# Every step CHECKS BEFORE IT ACTS and says what it found, so an interrupted
# run is resumed by running it again. That is the same promise `deploy.sh` and
# `install_vps.sh` already make, and it is what makes a 40-minute provision
# survivable.
set -eu

PREFIX=/root/.wine
DRIVE_C=$PREFIX/drive_c
WINE_PY_DIR=$DRIVE_C/PyFactory
WINE_PY_UNIX=$WINE_PY_DIR/python.exe
WINE_PY='C:\PyFactory\python.exe'

# The pinned set. Changing any of these is a decision, not an upgrade.
PY_VERSION=3.11.9
NUMPY_PIN=1.26.4
PY_NUGET_URL="https://www.nuget.org/api/v2/package/python/${PY_VERSION}"
MT5_SETUP_URL="${MT5_SETUP_URL:-https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe}"

# **THE MASTER IS IN THE LIST AND IT USED TO BE LEFT OUT.** `mt5.sh` shipped
# with `ALL='1 2 3 4 5'`, so systemd never managed `MT5-M`: a package upgrade
# restarted the five slaves and not the thing that FEEDS them, leaving a fleet
# that read perfectly healthy with nothing to copy. The terminal list is
# generated from `--terminals` plus `M`, so it cannot be written by hand and
# get this wrong.
TERMINALS=2
MODE=run            # run | doctor | dry
ONLY_STEP=""
DISPLAY_NUM=20

while [ $# -gt 0 ]; do
    case "$1" in
        --doctor)    MODE=doctor; shift ;;
        --dry-run)   MODE=dry; shift ;;
        --terminals) TERMINALS=${2:?}; shift 2 ;;
        --step)      ONLY_STEP=${2:?}; shift 2 ;;
        --display)   DISPLAY_NUM=${2:?}; shift 2 ;;
        -h|--help)   sed -n '2,32p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

case "$TERMINALS" in ''|*[!0-9]*) echo "--terminals must be a number" >&2; exit 2 ;; esac
[ "$TERMINALS" -ge 1 ] || { echo "--terminals must be at least 1" >&2; exit 2; }

SLAVES=""; i=1
while [ "$i" -le "$TERMINALS" ]; do SLAVES="$SLAVES $i"; i=$((i + 1)); done
ALL="$SLAVES M"

[ "$(id -u)" = "0" ] || { echo "!! run as root" >&2; exit 1; }

FINDINGS=0
say()  { printf '  %-5s %s\n' "$1" "$2"; }
ok()   { say "ok" "$1"; }
todo() { say "TODO" "$1"; FINDINGS=$((FINDINGS + 1)); }
warn() { say "WARN" "$1"; FINDINGS=$((FINDINGS + 1)); }

# Returns 0 when this run is allowed to change anything.
acting() { [ "$MODE" = run ]; }
wanted() { [ -z "$ONLY_STEP" ] || [ "$ONLY_STEP" = "$1" ]; }

step() {
    wanted "$1" || return 1
    echo
    echo "[$1] $2"
    return 0
}

would() {
    if acting; then return 0; fi
    say "dry" "$1"
    return 1
}

# ---------------------------------------------------------------------------
# 0. SIZING -- a real input, not a detail
# ---------------------------------------------------------------------------
# Measured on the live box: 2 vCPU with only TWO terminals up sat at load ~1.0
# -- half the machine for two of them. Above ~2.0 the terminals start missing
# polls, which reads as a copier bug rather than as a full CPU. So the terminal
# count is a CPU budget and the honest default is 2: one prop, one hedge, which
# is everything the Funding Factory needs. The five-seat ladder is the
# SIMULATOR's default and the copier's capability, not a starting requirement.
if step sizing "CPU budget for $TERMINALS slave terminal(s) + the master"; then
    cores=$(nproc)
    mem=$(awk '/MemTotal/ {printf "%d", $2 / 1024}' /proc/meminfo)
    ok "$cores vCPU, ${mem}MB RAM"
    want=$(( (TERMINALS + 1 + 1) / 2 ))
    [ "$want" -lt 2 ] && want=2
    if [ "$cores" -lt "$want" ]; then
        warn "$((TERMINALS + 1)) terminals on $cores vCPU will miss polls -- two terminals already sit at load ~1.0 on 2 vCPU"
    else
        ok "$((TERMINALS + 1)) terminals is within budget for $cores vCPU"
    fi
    [ "$mem" -lt 3800 ] && warn "under 4GB: Wine plus $((TERMINALS + 1)) terminals will swap"
fi

# ---------------------------------------------------------------------------
# 1. APT -- the base packages
# ---------------------------------------------------------------------------
# **MEASURED AGAINST THE WORKING BOX, NOT COPIED FROM A GUIDE.** The first
# version of this list also carried `xfce4`, `xfce4-terminal`, `cabextract` and
# `p7zip-full`, and `--doctor` against the live box reported all of them
# missing -- on a box that has been running the fleet for weeks. They are not
# required: nothing here uses a cab, the NuGet zip needs plain `unzip`, and a
# desktop environment is only wanted if somebody intends to RDP in and click
# around. Listing them would have had a new operator install several hundred
# megabytes to fix a finding that was not a fault.
#
# A desktop is genuinely optional, so it is named here and not installed:
#   apt-get install -y xfce4 xfce4-terminal    # only if you want an RDP desktop
APT_PKGS="xvfb x11vnc xrdp unzip curl wget ca-certificates sqlite3 ufw"
if step apt "base packages"; then
    missing=""
    for pkg in $APT_PKGS; do
        dpkg -s "$pkg" >/dev/null 2>&1 || missing="$missing $pkg"
    done
    if [ -z "$missing" ]; then
        ok "all present"
    elif [ "$MODE" = doctor ]; then
        todo "missing:$missing"
    elif would "apt-get install -y$missing"; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        # shellcheck disable=SC2086
        apt-get install -y -qq $missing
        say "did" "installed:$missing"
    fi
fi

# ---------------------------------------------------------------------------
# 2. WINE -- and the 64-bit prefix
# ---------------------------------------------------------------------------
if step wine "wine-10.x and the prefix at $PREFIX"; then
    if command -v wine >/dev/null 2>&1; then
        ok "$(wine --version 2>/dev/null)"
    elif [ "$MODE" = doctor ]; then
        todo "wine is not installed"
    elif would "add the WineHQ repository and install winehq-stable"; then
        dpkg --add-architecture i386
        mkdir -pm755 /etc/apt/keyrings
        wget -qO /etc/apt/keyrings/winehq-archive.key https://dl.winehq.org/wine-builds/winehq.key
        codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
        wget -qNP /etc/apt/sources.list.d/ \
            "https://dl.winehq.org/wine-builds/ubuntu/dists/${codename}/winehq-${codename}.sources"
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y -qq --install-recommends winehq-stable
        say "did" "$(wine --version)"
    fi

    # **64-BIT, AND `wineboot` IS WHAT CREATES IT.** A prefix created by
    # accident from a 32-bit invocation cannot run the 64-bit Windows Python,
    # and the failure arrives much later as an import error inside the agent.
    if [ -d "$DRIVE_C" ]; then
        ok "prefix exists at $PREFIX"
    elif [ "$MODE" = doctor ]; then
        todo "no prefix at $PREFIX"
    elif would "WINEARCH=win64 wineboot --init"; then
        WINEPREFIX=$PREFIX WINEARCH=win64 WINEDEBUG=-all wineboot --init >/dev/null 2>&1 || true
        [ -d "$DRIVE_C" ] && say "did" "created $PREFIX" || warn "wineboot did not create $DRIVE_C"
    fi
fi

# ---------------------------------------------------------------------------
# 3. THE WINDOWS PYTHON -- and the two packages that matter
# ---------------------------------------------------------------------------
# **IT IS A *WINDOWS* PYTHON, NOT THE SYSTEM ONE, AND THAT IS NOT NEGOTIABLE.**
# `MetaTrader5` is a Windows-only package that talks to a terminal over a local
# IPC channel, so only a Python running inside the same Wine prefix as the
# terminals can speak to them. The system python3 on this box cannot, and never
# will be able to.
#
# The NuGet "python" package is used because it is a plain zip of an
# unversioned, relocatable CPython -- no installer, no registry, no MSI, which
# is what makes it work under Wine at all.
if step python "Windows Python $PY_VERSION at C:\\PyFactory"; then
    if [ -f "$WINE_PY_UNIX" ]; then
        got=$(WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY" -c \
              "import sys; print(sys.version.split()[0])" 2>/dev/null | tr -d '\r' | tail -1)
        ok "python ${got:-present}"
    elif [ "$MODE" = doctor ]; then
        todo "no Wine python at $WINE_PY_UNIX"
    elif would "fetch CPython $PY_VERSION from NuGet and unpack it to $WINE_PY_DIR"; then
        tmp=$(mktemp -d)
        wget -qO "$tmp/python.zip" "$PY_NUGET_URL"
        unzip -q "$tmp/python.zip" -d "$tmp/pkg"
        mkdir -p "$WINE_PY_DIR"
        # The NuGet layout puts the interpreter under tools/.
        cp -r "$tmp/pkg/tools/." "$WINE_PY_DIR/"
        rm -rf "$tmp"
        [ -f "$WINE_PY_UNIX" ] && say "did" "unpacked to $WINE_PY_DIR" \
            || { warn "unpack did not produce $WINE_PY_UNIX"; }
    fi

    if [ -f "$WINE_PY_UNIX" ]; then
        report=$(WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY" -c \
            "import numpy, MetaTrader5 as m; print(numpy.__version__, m.__version__)" \
            2>/dev/null | tr -d '\r' | tail -1)
        if [ -n "$report" ]; then
            set -- $report
            ok "numpy $1, MetaTrader5 $2"
            [ "$1" = "$NUMPY_PIN" ] || warn "numpy is $1 and the working pin is $NUMPY_PIN -- 2.x does not work in this prefix"
        elif [ "$MODE" = doctor ]; then
            todo "numpy / MetaTrader5 are not importable in the Wine python"
        elif would "pip install MetaTrader5 numpy==$NUMPY_PIN into the Wine python"; then
            WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
            WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY" -m pip install -q --upgrade pip >/dev/null 2>&1 || true
            WINEPREFIX=$PREFIX WINEDEBUG=-all wine "$WINE_PY" -m pip install -q \
                "MetaTrader5" "numpy==$NUMPY_PIN" pyyaml requests >/dev/null 2>&1 \
                && say "did" "MetaTrader5 + numpy==$NUMPY_PIN installed" \
                || warn "pip failed inside the prefix -- run it by hand to see why"
        fi
    fi
fi

# ---------------------------------------------------------------------------
# 4. THE TERMINALS -- portable, and cloned rather than installed N times
# ---------------------------------------------------------------------------
# **PORTABLE IS MANDATORY.** Without `/portable` MT5 keeps its data in an
# AppData tree, and the distributed EA is not there -- so the terminal runs
# with no expert and every outward sign reads healthy. `mt5.sh` launches with
# `/portable "/config:C:\MT5-N\startup.ini"`, which only means anything in a
# portable tree.
#
# **AND THE EXTRA TERMINALS ARE COPIES, NOT FRESH INSTALLS.** A portable tree
# is self-contained by definition, so cloning MT5-1 is both faster and exactly
# reproducible -- six installer runs give six subtly different trees, and the
# difference shows up as one terminal behaving unlike its siblings months later.
if step terminals "$((TERMINALS + 1)) portable terminals: MT5-{$(echo $SLAVES | tr ' ' ',')},M"; then
    have=""; miss=""
    for n in $ALL; do
        if [ -f "$DRIVE_C/MT5-$n/terminal64.exe" ]; then have="$have $n"; else miss="$miss $n"; fi
    done
    [ -n "$have" ] && ok "present:$have"
    if [ -z "$miss" ]; then
        :
    elif [ "$MODE" = doctor ]; then
        todo "missing:$miss"
    else
        first=$(echo $miss | awk '{print $1}')
        # The seed install. Everything else is a copy of it.
        if [ ! -f "$DRIVE_C/MT5-1/terminal64.exe" ]; then
            if would "download mt5setup.exe and install it to C:\\MT5-1 (/auto /portable)"; then
                tmp=$(mktemp -d)
                wget -qO "$tmp/mt5setup.exe" "$MT5_SETUP_URL"
                # It needs an X display even unattended.
                WINEPREFIX=$PREFIX WINEDEBUG=-all DISPLAY=":$DISPLAY_NUM" \
                    wine "$tmp/mt5setup.exe" /auto /portable "/dir:C:\\MT5-1" >/dev/null 2>&1 || true
                rm -rf "$tmp"
                if [ -f "$DRIVE_C/MT5-1/terminal64.exe" ]; then
                    say "did" "installed MT5-1"
                else
                    warn "the installer did not produce C:\\MT5-1\\terminal64.exe"
                    warn "this is the step most likely to need a human -- run it on the desktop once"
                fi
            fi
        fi
        if [ -f "$DRIVE_C/MT5-1/terminal64.exe" ]; then
            for n in $miss; do
                [ "$n" = "1" ] && continue
                if would "copy MT5-1 -> MT5-$n (portable trees are self-contained)"; then
                    cp -a "$DRIVE_C/MT5-1" "$DRIVE_C/MT5-$n"
                    # A clone must not inherit the seed's identity or its
                    # history: its login comes from `mt5 writeini`, and a
                    # copied chart profile would carry the seed's EA with it.
                    rm -f "$DRIVE_C/MT5-$n/startup.ini"
                    rm -rf "$DRIVE_C/MT5-$n/logs" "$DRIVE_C/MT5-$n/MQL5/Logs" \
                           "$DRIVE_C/MT5-$n/MQL5/Profiles/Charts/Default"
                    # **AND THE PRESETS, WHICH THE FIRST VERSION KEPT.**
                    # `MQL5\Presets\*.set` is where the slave EA's SLAVE_ID
                    # lives, so a clone that inherits them is a second
                    # terminal reporting as the FIRST one -- the router hands
                    # both the same decisions and their telemetry overwrites
                    # one node row. Every terminal gets its own with
                    # `mt5 preset N --slave-id ...`, which refuses a
                    # duplicate. Found on the live box, where MT5-3 was
                    # already carrying MT5-1's.
                    rm -rf "$DRIVE_C/MT5-$n/MQL5/Presets"
                    say "did" "cloned MT5-$n"
                fi
            done
        fi
        [ -n "$first" ] && true
    fi

    # Every terminal needs a startup.ini before `setpass` will touch it, and
    # that file is per-account, so it is NOT written here -- `mt5 writeini`
    # takes the login and the server, and `onboard.py` supplies them.
    for n in $ALL; do
        [ -f "$DRIVE_C/MT5-$n/terminal64.exe" ] || continue
        if [ -f "$DRIVE_C/MT5-$n/startup.ini" ]; then
            if grep -q '^Password=.' "$DRIVE_C/MT5-$n/startup.ini" 2>/dev/null; then
                ok "MT5-$n startup.ini present, password set"
            else
                todo "MT5-$n startup.ini present, NO PASSWORD -- mt5 setpass $n"
            fi
        else
            todo "MT5-$n has no startup.ini -- mt5 writeini $n --login L --server S"
        fi
    done
fi

# ---------------------------------------------------------------------------
# 5. THE DISPLAY STACK
# ---------------------------------------------------------------------------
# **A TERMINAL DRAWS INTO THE X SESSION THAT STARTED IT AND CANNOT BE MOVED
# LATER.** So the display has to exist, and be the same one, before any
# terminal is launched -- which is why `mt5-fleet` both `Requires` and is
# `After` `mt5-display`, and why the heal timer launches into the same `:20`.
if step display "Xvfb :$DISPLAY_NUM, VNC on loopback, xrdp"; then
    write_unit() {
        name=$1; body=$2
        if [ -f "/etc/systemd/system/$name" ]; then
            ok "$name exists"
        elif [ "$MODE" = doctor ]; then
            todo "$name is missing"
        elif would "write /etc/systemd/system/$name and enable it"; then
            printf '%s\n' "$body" > "/etc/systemd/system/$name"
            systemctl daemon-reload
            systemctl enable --now "${name%.service}" >/dev/null 2>&1 || true
            say "did" "$name enabled"
        fi
    }

    write_unit mt5-display.service "[Unit]
Description=X display for the MT5 fleet
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/Xvfb :$DISPLAY_NUM -screen 0 1920x1200x24 -nolisten tcp
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target"

    # **`-localhost` IS THE SAFE SHAPE AND IT IS THE DEFAULT HERE.** RDP and
    # VNC open to the internet on a box holding live broker credentials is the
    # largest attack surface this system has, and handing that shape to a new
    # operator would propagate it. Bound to loopback, reached with
    # `ssh -L 5901:localhost:5901 root@<box>`, and `deploy.sh`'s
    # `TRADESYNC_ALLOW_PORTS` then does not need 5900 at all.
    write_unit mt5-view.service "[Unit]
Description=VNC view of the MT5 fleet display
After=mt5-display.service
Requires=mt5-display.service

[Service]
Type=simple
ExecStart=/usr/bin/x11vnc -display :$DISPLAY_NUM -rfbauth /root/.vnc/passwd -rfbport 5901 -localhost -forever -shared -noxdamage
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target"

    if [ -f /root/.vnc/passwd ]; then
        ok "VNC password file present"
    else
        todo "no /root/.vnc/passwd -- run: x11vnc -storepasswd"
    fi

    # `ALL` is generated, so this file cannot be the one that forgets the
    # master. `deploy.sh` installs mt5.sh itself; this only writes the unit.
    write_unit mt5-fleet.service "[Unit]
Description=MT5 terminals
After=mt5-display.service tradesync.service
Requires=mt5-display.service

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=DISPLAY=:$DISPLAY_NUM
ExecStart=/usr/local/bin/mt5 start
ExecStop=/usr/local/bin/mt5 stop
TimeoutStartSec=180

[Install]
WantedBy=multi-user.target"

    if [ -f /usr/local/bin/mt5 ]; then
        got=$(grep -m1 "^ALL=" /usr/local/bin/mt5 || true)
        case "$got" in
            *M*) ok "mt5 launcher present, $got" ;;
            "")  warn "mt5 launcher has no ALL= line" ;;
            *)   warn "mt5 launcher $got has NO MASTER -- a package upgrade will restart the slaves and not the thing that feeds them" ;;
        esac
    else
        todo "no /usr/local/bin/mt5 -- deploy.sh installs it (run push.ps1)"
    fi
fi

# ---------------------------------------------------------------------------
# 6. UFW -- a baseline only
# ---------------------------------------------------------------------------
# `deploy.sh` owns the API and the web ports and runs `ufw delete allow
# 8080/tcp` itself when a domain is in play. All this does is make sure SSH
# survives ufw being turned on, which is the one mistake that locks you out of
# the box you are provisioning.
if step ufw "SSH must survive ufw being enabled"; then
    if command -v ufw >/dev/null 2>&1; then
        if ufw status 2>/dev/null | grep -qE '^22/tcp|^OpenSSH'; then
            ok "SSH is allowed"
        elif [ "$MODE" = doctor ]; then
            todo "ufw has no SSH rule -- enabling it would lock you out"
        elif would "ufw allow OpenSSH"; then
            ufw allow OpenSSH >/dev/null 2>&1 || ufw allow 22/tcp >/dev/null 2>&1
            say "did" "SSH allowed"
        fi
        state=$(ufw status 2>/dev/null | head -1)
        ok "$state"
    else
        todo "ufw is not installed"
    fi
fi

# ---------------------------------------------------------------------------
echo
echo "=============================================================="
case "$MODE" in
    doctor) echo "DOCTOR: $FINDINGS thing(s) still to do."
            [ "$FINDINGS" -eq 0 ] && echo "This box is ready for: bash deploy/install_vps.sh" ;;
    dry)    echo "DRY RUN: nothing above was changed." ;;
    *)      echo "Provisioned. $FINDINGS item(s) still need a human."
            echo
            echo "NEXT, in this order:"
            echo "  1. push.ps1 -VpsHost <ip> -Domain <host>   (deploy.sh: systemd, Caddy, ufw, mt5.sh)"
            echo "  2. mt5 writeini N --login L --server S     per terminal; NO --expert on the hedge one"
            echo "  3. mt5 setpass N                           typed, never echoed, never an argument"
            echo "  4. mt5 install-ea <Trade_S.ex5> <slaves>   the hedge terminal needs none"
            echo "  5. bash deploy/install_vps.sh              the agents"
            echo "  6. tradesync fleetctl bootstrap            the database, policy FIRST"
            echo
            echo "It ends in SHADOW. The factory ships execute=0 and nothing here changes that." ;;
esac
echo "=============================================================="
