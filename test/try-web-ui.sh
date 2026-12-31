#!/bin/bash
# Try the web UI on this computer (macOS or Linux), with simulated lights only.
#
#   bash test/try-web-ui.sh       stop with Control-C
#
# Asks for a login on the first start. Everything it makes is in .try-web-ui/, which is not
# in git; delete that folder to start over. Nothing can be reached from another device.
cd "$(dirname "$0")/.." || exit 1
umask 077
export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
TRY=$PWD/.try-web-ui
PY=$TRY/venv/bin/python
CONFIG=$TRY/config.yaml
PAGE=http://localhost:8443/w/desk-1
PROGRAMS=()

stop() {
    trap '' INT TERM HUP
    echo
    echo "Stopping..."
    [ ${#PROGRAMS[@]} -gt 0 ] && kill "${PROGRAMS[@]}" 2>/dev/null
    wait 2>/dev/null
    rm -f "$TRY/typed" "$TRY/ports/Lights_sim"
    echo "Everything is stopped. To start again: bash test/try-web-ui.sh"
    exit "${1:-0}"
}
trap 'stop 0' INT TERM HUP
problem() { echo; echo "PROBLEM: $1"; stop 1; }

for port in 8443 51827; do
    if lsof -nP -iTCP:$port -sTCP:LISTEN >/dev/null 2>&1; then
        echo "PROBLEM: something on this computer already uses port $port."
        echo "Is this script already running in another window? Stop it there with Control-C."
        exit 1
    fi
done

echo "=== Lights web UI, with SIMULATED lights. No real light is touched. ==="
if ! "$PY" -c 'import pyhap' 2>/dev/null; then
    echo
    echo "Installing what it needs. This happens only once..."
    { python3 -m venv "$TRY/venv" && "$PY" -m pip install -q -r requirements.txt; } || problem "that did not work, see above."
fi
mkdir -p "$TRY"
cat > "$CONFIG" <<TEXT
Port: $TRY/ports/Lights_sim
StateFile: $TRY/lights-bridge.state
Light.Kitchen: 1
Light.Kitchen Island: 2
Light.Living: 3
WebPort: 8443
Workplace.desk-1: Living, Kitchen Island, Kitchen
TEXT
if [ ! -e "$TRY/web-logins.json" ]; then
    echo
    echo "First choose a login for the page. You need it again in a moment."
    echo "The password needs 10 characters or more. You do not see it while you type."
    echo
    until "$PY" src/lights_bridge.py --config "$CONFIG" --set-login desk-1; do
        echo
        echo "Please try again. (Control-C stops.)"
        echo
    done
fi

echo
echo "Starting..."
rm -f "$TRY/typed"; mkfifo "$TRY/typed"; exec 3<>"$TRY/typed"
"$PY" test/fake_lmdi.py --pty "$TRY/ports/Lights_sim" <&3 >"$TRY/lights.log" 2>&1 &
PROGRAMS+=($!)
for _ in $(seq 50); do [ -e "$TRY/ports/Lights_sim" ] && break; sleep 0.1; done
[ -e "$TRY/ports/Lights_sim" ] || problem "the simulated lights did not start. See .try-web-ui/lights.log"
# The bridge as it is, but not announced on the WiFi: no second "Lights" in anyone's Home app.
cat > "$TRY/bridge.py" <<'PYTHON'
import sys

import lights_bridge
build_driver = lights_bridge.build_driver


def only_here(*args):
    driver, lights = build_driver(*args)
    driver.advertise = False
    driver.http_server._addr_port = ('127.0.0.1', driver.state.port)
    return driver, lights


lights_bridge.build_driver = only_here
sys.exit(lights_bridge.main())
PYTHON
PYTHONPATH=src "$PY" "$TRY/bridge.py" --config "$CONFIG" </dev/null >"$TRY/bridge.log" 2>&1 &
PROGRAMS+=($!)
for _ in $(seq 100); do curl -s -o /dev/null "$PAGE" && break; sleep 0.1; done
curl -s -o /dev/null "$PAGE" || problem "the page did not start. See .try-web-ui/bridge.log"
if command -v open >/dev/null; then open "$PAGE"; elif command -v xdg-open >/dev/null; then xdg-open "$PAGE"; fi

help() {
    cat <<TEXT

  switch 3 40    someone at the wall sets Living to 40 %
                 (1 = Kitchen, 2 = Kitchen Island, 3 = Living; 0 to 100, 0 = off)
  unplug         the Pico loses its power
  plug           the Pico is plugged in again
  help           show this list again
  Control-C      stop everything

TEXT
}
echo
echo "READY. Open this page in your browser, if it is not open yet: $PAGE"
echo "Sign in there with your username and password."
echo
echo "Here in Terminal you play the room. Type one of these and press Enter:"
help
while printf 'room> ' && IFS= read -r line; do
    if ! kill -0 "${PROGRAMS[0]}" 2>/dev/null || ! kill -0 "${PROGRAMS[1]}" 2>/dev/null; then
        problem "a program stopped by itself. See .try-web-ui/bridge.log and .try-web-ui/lights.log"
    fi
    read -r word load level more <<<"$line"
    case $word in
        '') ;;
        switch)
            case $load in 1) name=Kitchen ;; 2) name='Kitchen Island' ;; 3) name=Living ;; *) name='' ;; esac
            if [ -n "$name" ] && [ -z "$more" ] && [[ $level =~ ^[0-9]{1,3}$ ]] && [ "$((10#$level))" -le 100 ]; then
                echo "switch $load $((10#$level))" >&3
                echo "Someone set $name to $((10#$level)) % at the wall. Look at the page."
            else
                echo 'Not understood. Type for example:  switch 3 40'
            fi ;;
        unplug) echo unplug >&3; echo 'The Pico is unplugged. Now tap a light on the page: an error comes after about 3 seconds.' ;;
        plug) echo plug >&3; echo 'The Pico is plugged in again. The lights come back on the page within about 15 seconds.' ;;
        help) help ;;
        *) echo 'Not understood. Type  help  to see what you can type.' ;;
    esac
done
stop 0
