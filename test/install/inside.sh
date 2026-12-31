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
ss -ltn | grep ':51827 ' >/dev/null || fail "not listening on 51827"
journalctl -u $N | grep 'setup code' >/dev/null || fail "no setup code in the journal"
wait_for bash -c "journalctl -u fake-port | grep -q 'GETLOAD'" || fail "the bridge's commands did not reach the port"

echo "== running it again keeps the config and the pairing"
before=$(cat /opt/$N/config.yaml; python3 -c "import json; print(json.load(open('/var/lib/$N/$N.state'))['private_key'])")
bash /repo/install.sh
sleep 3
bash /repo/install.sh doctor
after=$(cat /opt/$N/config.yaml; python3 -c "import json; print(json.load(open('/var/lib/$N/$N.state'))['private_key'])")
[ "$before" = "$after" ] || fail "config or pairing changed"

echo "== web UI: off by default, then on with a certificate and a login"
[ -z "$(ss -Hltn 'sport = :8443')" ] || fail "the web UI runs without WebPort"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=test -keyout /opt/$N/web.key -out /opt/$N/web.crt 2>/dev/null
chown root:$N /opt/$N/web.key; chmod 640 /opt/$N/web.key
cp /opt/$N/config.yaml /tmp/config.before
printf 'WebPort: 8443\nWebCert: /opt/%s/web.crt\nWebKey: /opt/%s/web.key\nWorkplace.desk-1: Kitchen\n' $N $N >> /opt/$N/config.yaml
bash /repo/install.sh
sleep 3
if bash /repo/install.sh doctor; then fail "doctor missed that there is no login"; fi
word=$(head -c 12 /dev/urandom | base64)          # made up here, for this test only
printf 'tester\n%s\n%s\n' "$word" "$word" | bash /repo/install.sh login desk-1
bash /repo/install.sh doctor
if grep -F "$word" /var/lib/$N/web-logins.json; then fail "the password itself was stored"; fi
python3 - "$word" <<'EOF' || fail "the web UI does not work as a service"
import json, ssl, sys, urllib.error, urllib.request
tls = ssl.create_default_context(cafile='/opt/lights-bridge/web.crt')
tls.check_hostname = False
def ask(path, body=None, cookie=''):
    r = urllib.request.Request('https://127.0.0.1:8443/w/desk-1' + path, json.dumps(body).encode() if body else None,
                               {'Content-Type': 'application/json', 'Cookie': cookie})
    return urllib.request.urlopen(r, context=tls)
assert b'/ui.js' in ask('').read()
try:
    sys.exit(f'without signing in: {ask("/lights").read()}')
except urllib.error.HTTPError as e:
    assert e.code == 401, e.code
cookie = ask('/login', {'username': 'tester', 'password': sys.argv[1]}).headers['Set-Cookie'].split(';')[0]
answer = json.load(ask('/lights/1', {'level': 40}, cookie))
assert answer['lights'] == [{'load': 1, 'name': 'Kitchen', 'level': 40}], answer
EOF
cp /tmp/config.before /opt/$N/config.yaml
bash /repo/install.sh
sleep 3

echo "== doctor notices a stopped service"
systemctl stop $N
if bash /repo/install.sh doctor; then fail "doctor missed it"; fi

echo "== a wrong port is refused and the installed service stays as it was"
systemctl start $N
unit=$(sha256sum /etc/systemd/system/$N.service)
sed -i.bak 's|^Port:.*|Port: /nonexistent/Lights_pico|' /opt/$N/config.yaml
if bash /repo/install.sh; then fail "a wrong port was accepted"; fi
[ "$unit" = "$(sha256sum /etc/systemd/system/$N.service)" ] || fail "the unit changed"
systemctl is-active -q $N || fail "the running service was stopped"
mv /opt/$N/config.yaml.bak /opt/$N/config.yaml
cp -a /opt/$N/venv /opt/remote-serial-pico/venv   # for the takeover below

echo "== uninstall keeps config and pairing"
bash /repo/install.sh uninstall
[ ! -e /etc/systemd/system/$N.service ] || fail "unit left behind"
[ -e /opt/$N/config.yaml ] || fail "config removed"
[ -e /var/lib/$N/$N.state ] || fail "pairing removed"

echo "== takeover: the lights service of remote-serial-pico-v2, same name, already paired"
OLD=/opt/remote-serial-pico
UNIT=/etc/systemd/system/$N.service
pairing() { python3 -c "import json, sys; d = json.load(open(sys.argv[1])); print(d['mac'], d['private_key'], d['paired_clients'])" "$1"; }
rm -r "/opt/${N:?}" "/var/lib/${N:?}"                       # as on a Pi that never had this repository
install -d -o rspico -g rspico -m 755 $OLD/data
install -D -m 644 -t $OLD/app/src/pi /repo/src/*.py
printf 'Port: %s\nStateFile: %s\nLight.Kitchen: 1\n' $PORTS/Lights_pico $OLD/data/$N.state > $OLD/config.yaml
cat > $UNIT <<EOF
[Service]
ExecStart=$OLD/venv/bin/python $OLD/app/src/pi/lights_bridge.py --config $OLD/config.yaml
Restart=always
User=rspico
Group=rspico
UMask=0077
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q --now $N
wait_for test -s $OLD/data/$N.state || fail "the old service wrote no pairing file"
# One paired phone, so that losing it would show.
systemctl stop $N
python3 - $OLD/data/$N.state <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
phone = '00000000-0000-0000-0000-000000000001'
d['paired_clients'] = {phone: '11' * 32}
d['client_properties'] = {phone: {'permissions': 1}}
json.dump(d, open(sys.argv[1], 'w'))
EOF
systemctl start $N
paired=$(pairing $OLD/data/$N.state)
cp -p $UNIT /root/old.service
pid=$(systemctl show -p MainPID --value $N)

bash /repo/install.sh                             # no lights in its config yet
cmp $UNIT /root/old.service || fail "the old unit was touched before the config was ready"
[ "$pid" = "$(systemctl show -p MainPID --value $N)" ] || fail "the old service was restarted"
echo 'Light.Kitchen: 1' >> /opt/$N/config.yaml
systemctl stop $N
install -o $N -g $N -m 600 $OLD/data/$N.state /var/lib/$N/
bash /repo/install.sh
sleep 3
bash /repo/install.sh doctor
[ "$(systemctl show -p User --value $N)" = $N ] || fail "the old service still runs"
[ "$paired" = "$(pairing /var/lib/$N/$N.state)" ] || fail "the pairing did not carry over"
if journalctl -u $N _PID="$(systemctl show -p MainPID --value $N)" | grep 'not paired' >/dev/null; then fail "it asks to be paired again"; fi

echo "== and the way back"
systemctl stop $N
cp -p /root/old.service $UNIT
systemctl daemon-reload
systemctl start $N
sleep 3
systemctl is-active -q $N || fail "the old service does not run"
[ "$(systemctl show -p User --value $N)" = rspico ] || fail "the new service still runs"
[ "$(systemctl show -p NRestarts --value $N)" = 0 ] || fail "the old service restarts by itself"
[ "$paired" = "$(pairing $OLD/data/$N.state)" ] || fail "the old pairing changed"
ss -ltn | grep ':51827 ' >/dev/null || fail "the old service is not listening"
echo "ALL PASS"
