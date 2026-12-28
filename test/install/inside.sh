#!/usr/bin/env bash
# The checks run.sh makes inside the container.
set -euo pipefail
N=lights-bridge
PORTS=/opt/remote-serial-pico/ports
fail() { echo "FAIL  $*"; exit 1; }
wait_for() { for _ in $(seq 20); do if "$@"; then return 0; fi; sleep 1; done; return 1; }

echo "== first run: installs, but does not start without a config"
bash /repo/install.sh
[ ! -e /etc/systemd/system/$N.service ] || fail "a unit was written before the config was ready"

echo "== a port as remote-serial-pico-v2 makes it: rspico's, mode 0660"
useradd --system --user-group rspico
install -d -o rspico -g rspico -m 755 $PORTS
systemd-run -q --unit=fake-port bash -c "tail -f /dev/null | python3 -u /repo/test/fake_lmdi.py --pty $PORTS/Lights_pico"
wait_for test -e $PORTS/Lights_pico || fail "no test port"
chown rspico:rspico "$(readlink -f $PORTS/Lights_pico)"
chmod 660 "$(readlink -f $PORTS/Lights_pico)"
echo 'Light.Kitchen: 1' >> /opt/$N/config.yaml

echo "== second run: starts it"
bash /repo/install.sh
wait_for test -e /var/lib/$N/$N.state || fail "no pairing file"
sleep 3
bash /repo/install.sh doctor
[ "$(systemctl show -p NRestarts --value $N)" = 0 ] || fail "the service restarted by itself"
ss -ltn | grep -q ':51827 ' || fail "not listening on 51827"
journalctl -u $N | grep -q 'setup code' || fail "no setup code in the journal"
wait_for bash -c "journalctl -u fake-port | grep -q 'GETLOAD'" || fail "the bridge's commands did not reach the port"

echo "== running it again keeps the config and the pairing"
before=$(cat /opt/$N/config.yaml; python3 -c "import json; print(json.load(open('/var/lib/$N/$N.state'))['private_key'])")
bash /repo/install.sh
sleep 3
bash /repo/install.sh doctor
after=$(cat /opt/$N/config.yaml; python3 -c "import json; print(json.load(open('/var/lib/$N/$N.state'))['private_key'])")
[ "$before" = "$after" ] || fail "config or pairing changed"

echo "== doctor notices a stopped service"
systemctl stop $N
if bash /repo/install.sh doctor; then fail "doctor missed it"; fi

echo "== uninstall keeps config and pairing"
bash /repo/install.sh uninstall
[ ! -e /etc/systemd/system/$N.service ] || fail "unit left behind"
[ -e /opt/$N/config.yaml ] || fail "config removed"
[ -e /var/lib/$N/$N.state ] || fail "pairing removed"
echo "ALL PASS"
