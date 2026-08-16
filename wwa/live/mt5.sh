#!/bin/bash
# The five terminals: start them, stop them, say where they are.
#
# Two things this exists to get right.
#
# PORTABLE. Each terminal is its own install at C:\MT5-N with its own Config,
# Profiles, logs and MQL5\Experts\WWA. Started WITHOUT /portable, MT5 keeps its
# data in an AppData folder instead -- a different MQL5 tree, where the EA
# distributed to MT5-N is not.
#
# THE DISPLAY. A terminal draws into whichever X session started it, and cannot
# be moved to another one afterwards. That is how MT5-1 and MT5-2 became
# invisible: they were launched inside an RDP session that a later reconnect
# replaced with a fresh one. This always targets the session you are actually
# sitting in.
#
# THE TASKBAR ORDER. XFCE orders window buttons by when the WINDOW APPEARED, not
# by when the process started -- so a fixed `sleep 4` between launches does not
# order them. Wine plus MT5's splash plus the broker login takes ten to twenty
# seconds and varies per terminal, so the five raced and the taskbar came up in
# whatever order they happened to finish: a row of account numbers in no order
# at all, none of which says which MT5-N it is. `start` now WAITS for each
# window to map before starting the next, and labels it `MT5-N` as it goes.
set -u
export WINEPREFIX=/root/.wine
export WINEDEBUG=-all
ALL='1 2 3 4 5'
WINDOW_TIMEOUT=90          # seconds to wait for a terminal's window to appear

have_wmctrl() { command -v wmctrl >/dev/null 2>&1; }

# The window belonging to terminal N. Matched on _NET_WM_PID rather than on the
# title, because MT5's title is its LOGIN -- the one thing that does not tell you
# which of the five terminals you are looking at.
#
# It takes the instance number and not a pid because `pgrep -f MT5-N.terminal64`
# matches TWO processes -- Wine's launcher and the terminal itself -- and only
# the second owns a window. Taking `head -1`, as `pid_of` does, picked the
# launcher on three of the five terminals here.
window_of() {
    have_wmctrl || return 1
    local pid win
    for pid in $(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null); do
        win=$(wmctrl -lp 2>/dev/null | awk -v p="$pid" '$3==p { print $1; exit }')
        [ -n "$win" ] && { echo "$win"; return 0; }
    done
    return 1
}

title_of() {
    wmctrl -lp 2>/dev/null | awk -v w="$1" \
        '$1==w { $1=""; $2=""; $3=""; $4=""; sub(/^ +/,""); print; exit }'
}

# Put MT5-N in front of the login, so the taskbar answers "which terminal is
# this?" without opening it. Harmless if the terminal later rewrites its own
# title -- run `mt5 label` again.
label_window() {
    local n=$1 win=$2 title
    title=$(title_of "$win")
    case "$title" in
        "MT5-$n"*) return 0 ;;                # already labelled
    esac
    wmctrl -i -r "$win" -N "MT5-$n · ${title:-MetaTrader 5}" 2>/dev/null
}

# Block until this terminal's window is on screen. Returns 1 on timeout -- which
# is worth seeing rather than sleeping through, since a terminal that never draws
# is usually one that failed its login.
wait_for_window() {
    local n=$1 waited=0 win
    if ! have_wmctrl; then
        # No way to detect the window. Fall back to a wait long enough to cover
        # a slow login, and say why it is a guess.
        sleep 20
        return 0
    fi
    while [ $waited -lt $WINDOW_TIMEOUT ]; do
        win=$(window_of "$n")
        if [ -n "$win" ]; then
            label_window "$n" "$win"
            echo "MT5-$n  window up after ${waited}s"
            return 0
        fi
        sleep 2
        waited=$((waited + 2))
    done
    echo "MT5-$n  no window after ${WINDOW_TIMEOUT}s -- check launch.log" >&2
    return 1
}

current_display() {
    [ -n "${DISPLAY:-}" ] && { echo "$DISPLAY"; return; }
    local sock
    sock=$(ls -t /tmp/.X11-unix/X* 2>/dev/null | head -1)
    [ -n "$sock" ] && echo ":${sock##*/X}"
}

pid_of()     { pgrep -f "MT5-$1.terminal64.exe" | head -1; }
display_of() { tr '\0' '\n' < /proc/$1/environ 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -1; }

# wmctrl needs a display and an SSH session has none, so every window lookup
# came back empty and `label` reported five terminals with no windows. Adopt the
# session on the box, which is the same one `start_one` launches into.
: "${DISPLAY:=$(current_display)}"
export DISPLAY

start_one() {
    local n=$1 disp
    if [ -n "$(pid_of $n)" ]; then echo "MT5-$n  already running"; return 0; fi
    disp=$(current_display)
    if [ -z "$disp" ]; then
        echo "MT5-$n  NOT started: no X session. Connect over RDP first." >&2
        return 1
    fi
    # /config: attaches the EA. MT5 saves chart state only on a clean exit, so
    # an EA attached by hand does not survive being killed -- and a terminal
    # that comes back without it looks perfectly healthy while copying nothing.
    DISPLAY=$disp setsid wine "C:\MT5-$n\terminal64.exe" /portable "/config:C:\MT5-$n\startup.ini"         >> /root/.wine/drive_c/MT5-$n/launch.log 2>&1 &
    echo "MT5-$n  starting on $disp"
}

# Kills EVERY process of this instance, not just the first. `pgrep -f` matches
# both Wine's launcher and the terminal, and on three of the five terminals here
# the launcher sorts first -- so killing `head -1` left the terminal running and
# `stop` reported success.
stop_one() {
    local pids; pids=$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null | tr '\n' ' ')
    if [ -z "$pids" ]; then echo "MT5-$1  not running"; return 0; fi
    kill $pids 2>/dev/null
    # Give it a moment to go on its own; MT5 writes chart state on a clean exit
    # and that is where the attached EA is remembered.
    local waited=0
    while [ -n "$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null)" ] && [ $waited -lt 15 ]; do
        sleep 1; waited=$((waited + 1))
    done
    [ -n "$(pgrep -f "MT5-$1.terminal64.exe" 2>/dev/null)" ] && \
        kill -9 $(pgrep -f "MT5-$1.terminal64.exe" | tr '\n' ' ') 2>/dev/null
    echo "MT5-$1  stopped (pids $pids)"
}

case "${1:-status}" in
  start)
    have_wmctrl || echo "note: wmctrl is not installed, so the terminals cannot be" \
                        "ordered or labelled reliably. apt install -y wmctrl" >&2
    # One at a time, each waited for. This is what puts them left to right.
    for n in ${2:-$ALL}; do start_one $n && wait_for_window $n; done ;;
  stop)  for n in ${2:-$ALL}; do stop_one  $n; done ;;
  restart) $0 stop "${2:-$ALL}"; sleep 5; $0 start "${2:-$ALL}" ;;
  label)
    # Re-title the terminals that are already up, without restarting anything.
    # Fixes "which of these five is MT5-3?"; does NOT reorder the taskbar, since
    # the order is when each window appeared and only a restart changes that.
    if ! have_wmctrl; then
        echo "wmctrl is not installed: apt install -y wmctrl" >&2; exit 2
    fi
    for n in ${2:-$ALL}; do
        [ -z "$(pid_of $n)" ] && { echo "MT5-$n  not running"; continue; }
        win=$(window_of $n)
        if [ -z "$win" ]; then echo "MT5-$n  running, no window on this display"; continue; fi
        label_window $n "$win"
        echo "MT5-$n  $(title_of "$win")"
    done ;;
  status)
    echo "X sessions on this box: $(ls /tmp/.X11-unix/ 2>/dev/null | sed 's/^X/:/' | tr '\n' ' ')"
    echo "you are looking at:     $(current_display)"
    echo
    for n in $ALL; do
        pid=$(pid_of $n)
        if [ -n "$pid" ]; then
            d=$(display_of $pid)
            if [ "$d" = "$(current_display)" ] || [ "${d%.0}" = "$(current_display)" ]; then
                echo "MT5-$n  running  pid $pid  on $d  <- visible here"
            else
                echo "MT5-$n  running  pid $pid  on $d  (another session -- you cannot see it)"
            fi
        else
            echo "MT5-$n  stopped"
        fi
    done ;;
  *) echo "usage: mt5 {start|stop|restart|label} [N...]   |   mt5 status" >&2; exit 2 ;;
esac
