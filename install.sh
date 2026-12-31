#!/usr/bin/env bash
# Installs the lights bridge as a systemd service on a Raspberry Pi.
#
#   sudo ./install.sh             install or update; safe to run again
#   sudo ./install.sh doctor      check the installation
#   sudo ./install.sh login NAME  set the username and password of a workplace in the web UI
#   sudo ./install.sh uninstall   remove the service and program, keep config, pairing and logins
set -euo pipefail

NAME=lights-bridge
ROOT=/opt/$NAME                      # root-owned: program, venv, config.yaml
STATE=/var/lib/$NAME                 # owned by the service user: the pairing
UNIT=/etc/systemd/system/$NAME.service
CONFIG=$ROOT/config.yaml
PY=$ROOT/venv/bin/python
MAIN=$ROOT/app/lights_bridge.py
HERE=$(cd "$(dirname "$0")" && pwd)
HAP=$(sed -n 's/^HAP-python==//p' "$HERE/requirements.txt")

say() { echo "$NAME: $*"; }
die() { echo "$NAME: $*" >&2; exit 1; }
hap_version() { "$PY" -c 'from importlib.metadata import version; print(version("HAP-python"))' 2>/dev/null || true; }

# The group that may open the serial port. While the board is offline the port
# does not exist, so its directory answers instead.
port_group() {
    local port=$1 group
    if [ -e "$port" ]; then group=$(stat -Lc %G "$port")
    elif [ -d "$(dirname "$port")" ]; then group=$(stat -Lc %G "$(dirname "$port")")
    else die "$(dirname "$port") does not exist: install remote-serial-pico-v2 first, or correct Port: in $CONFIG"; fi
    case $group in
        root|UNKNOWN) die "group '$group' owns $port: connect the board, or correct Port: in $CONFIG" ;;
    esac
    echo "$group"
}

render_unit() {
    cat <<EOF
[Unit]
Description=Home app bridge for the lights
After=network-online.target ptyserver.service
Wants=network-online.target

[Service]
ExecStart=$PY $MAIN --config $CONFIG
Restart=always
RestartSec=5
User=$NAME
Group=$NAME
SupplementaryGroups=$1
StateDirectory=$NAME
StateDirectoryMode=0700
UMask=0077
Environment=PYTHONDONTWRITEBYTECODE=1
SyslogIdentifier=$NAME

NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
# AF_NETLINK: how zeroconf lists the addresses it announces the bridge on.
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK

[Install]
WantedBy=multi-user.target
EOF
}

do_install() {
    umask 022
    if ! python3 -c 'import ensurepip, venv' 2>/dev/null; then
        say "installing python3-venv"
        apt-get update -q && apt-get install -yq python3-venv
    fi
    id "$NAME" >/dev/null 2>&1 || useradd --system --user-group --no-create-home --home-dir "$STATE" --shell /usr/sbin/nologin "$NAME"
    install -d -o root -g root -m 755 "$ROOT" "$ROOT/app" "$ROOT/app/web"
    install -d -o "$NAME" -g "$NAME" -m 700 "$STATE"
    install -o root -g root -m 644 "$HERE"/src/*.py "$ROOT/app/"
    install -o root -g root -m 644 "$HERE"/src/web/* "$ROOT/app/web/"
    [ -x "$PY" ] || python3 -m venv "$ROOT/venv"
    [ "$(hap_version)" = "$HAP" ] || "$ROOT/venv/bin/pip" install -q -r "$HERE/requirements.txt"
    if [ ! -e "$CONFIG" ]; then
        install -o root -g root -m 644 "$HERE/config.example.yaml" "$CONFIG"
        say "created $CONFIG"
    fi

    local port group
    if ! port=$("$PY" "$MAIN" --config "$CONFIG" --check); then
        say "not started: edit $CONFIG, then run this again"
        return 0
    fi
    group=$(port_group "$port")
    render_unit "$group" > "$UNIT"
    chmod 644 "$UNIT"
    systemctl daemon-reload
    systemctl enable -q "$NAME.service"
    systemctl restart "$NAME.service"
    say "running on $port. To pair: sudo journalctl -u $NAME.service | grep 'setup code'"
}

do_doctor() {
    local bad=0 port v mode web
    ok()  { echo "OK    $*"; }
    nok() { echo "FAIL  $*"; bad=1; }
    v=$(hap_version)
    if [ "$v" = "$HAP" ]; then ok "HAP-python $v"; else nok "HAP-python is '${v:-missing}', expected $HAP: run install again"; fi
    if port=$("$PY" "$MAIN" --config "$CONFIG" --check 2>/dev/null); then
        ok "config $CONFIG"
        if [ -e "$port" ]; then ok "port $port"; else nok "port $port does not exist: is the board connected?"; fi
    else
        nok "config $CONFIG: run  $PY $MAIN --check  to see why"
    fi
    if systemctl is-enabled -q "$NAME.service" 2>/dev/null && systemctl is-active -q "$NAME.service"; then
        ok "service running"
    else
        nok "service not running: sudo journalctl -u $NAME.service -n 30"
    fi
    if [ -e "$STATE/$NAME.state" ]; then
        mode=$(stat -c '%a %U' "$STATE/$NAME.state")
        if [ "$mode" = "600 $NAME" ]; then ok "pairing file private"; else nok "pairing file is '$mode', expected '600 $NAME'"; fi
    fi
    web=$(sed -n 's/^WebPort:[[:space:]]*\([0-9]*\)[[:space:]]*$/\1/p' "$CONFIG" 2>/dev/null || true)
    if [ -n "$web" ]; then
        if [ -n "$(ss -Hltn "sport = :$web")" ]; then ok "web UI on port $web"; else nok "web UI not running on port $web: sudo journalctl -u $NAME.service | grep web"; fi
        if [ -e "$STATE/web-logins.json" ]; then
            mode=$(stat -c '%a %U' "$STATE/web-logins.json")
            if [ "$mode" = "600 $NAME" ]; then ok "web logins private"; else nok "web logins file is '$mode', expected '600 $NAME'"; fi
        else
            nok "web UI has no login yet: sudo ./install.sh login <workplace>"
        fi
    fi
    return $bad
}

# As the service user, so that the service can read what is written.
do_login() {
    [ -n "$1" ] || die "usage: sudo ./install.sh login <workplace>"
    [ -e "$MAIN" ] || die "run sudo ./install.sh first"
    runuser -u "$NAME" -- "$PY" "$MAIN" --config "$CONFIG" --set-login "$1"
}

do_uninstall() {
    systemctl disable -q --now "$NAME.service" 2>/dev/null || true
    rm -f "$UNIT"
    systemctl daemon-reload
    rm -rf "$ROOT/app" "$ROOT/venv"
    say "removed; $CONFIG and $STATE are kept"
}

[ "$(id -u)" = 0 ] || die "run with sudo"
case ${1:-install} in
    install) do_install ;;
    doctor) do_doctor ;;
    login) do_login "${2:-}" ;;
    uninstall) do_uninstall ;;
    *) die "usage: sudo ./install.sh [install|doctor|login <workplace>|uninstall]" ;;
esac
