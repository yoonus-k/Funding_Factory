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
set -u
export WINEPREFIX=/root/.wine
export WINEDEBUG=-all
ALL='1 2 3 4 5'

current_display() {
    [ -n "${DISPLAY:-}" ] && { echo "$DISPLAY"; return; }
    local sock
    sock=$(ls -t /tmp/.X11-unix/X* 2>/dev/null | head -1)
    [ -n "$sock" ] && echo ":${sock##*/X}"
}

pid_of()     { pgrep -f "MT5-$1.terminal64.exe" | head -1; }
display_of() { tr '\0' '\n' < /proc/$1/environ 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -1; }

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

stop_one() {
    local pid; pid=$(pid_of $1)
    if [ -z "$pid" ]; then echo "MT5-$1  not running"; return 0; fi
    kill $pid 2>/dev/null
    echo "MT5-$1  stopping (pid $pid)"
}

case "${1:-status}" in
  start) for n in ${2:-$ALL}; do start_one $n; sleep 4; done ;;
  stop)  for n in ${2:-$ALL}; do stop_one  $n; done ;;
  restart) $0 stop "${2:-$ALL}"; sleep 5; $0 start "${2:-$ALL}" ;;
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
  *) echo "usage: mt5 {start|stop|restart} [N...]   |   mt5 status" >&2; exit 2 ;;
esac
