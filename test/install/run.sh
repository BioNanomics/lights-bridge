#!/usr/bin/env bash
# Runs install.sh in a Debian trixie container under systemd, a stand-in for a
# fresh Raspberry Pi OS Lite. Needs Docker.  Usage: bash test/install/run.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
C=lights-bridge-install-test
docker build -q -t "$C" test/install
docker rm -f "$C" >/dev/null 2>&1 || true
trap 'docker exec "$C" journalctl --no-pager -u lights-bridge -n 50 || true; docker rm -f "$C" >/dev/null' EXIT
docker run -d --name "$C" --privileged --cgroupns=private --tmpfs /run --tmpfs /tmp -v "$PWD:/repo:ro" "$C" >/dev/null
for _ in $(seq 60); do
    case $(docker exec "$C" systemctl is-system-running 2>/dev/null || true) in running|degraded) break ;; esac
    sleep 1
done
docker exec "$C" bash -c 'umask 022; bash /repo/test/install/inside.sh'
