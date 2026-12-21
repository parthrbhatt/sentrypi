#!/usr/bin/env bash
# One-time machine setup for the end-to-end test (e2e/run.sh). Run it as root, on a CI
# runner or a throwaway machine such as an agent's container, not on your laptop or the Pi:
#
#   sudo e2e/setup.sh
#
# It changes the machine in four ways, all undone by a reboot except the Squid install:
#   1. Installs Squid (and curl and ip, if missing) with apt.
#   2. Stops the system's own Squid service, which the package starts on port 3128.
#   3. Adds three addresses to the loopback interface, so the test can use the deployed
#      squid.conf's LAN addresses unchanged:
#        192.168.4.2   the Pi (Squid and the block page)
#        192.168.4.20  a device on the LAN (curl's source address)
#        198.18.0.10   "the internet": the mock websites (a benchmarking range, not private)
#   4. Lets ordinary users listen on ports 80 and up, so the mock websites can use 80 and
#      443 (the only ports squid.conf allows) without root.
set -euo pipefail

if [[ $(id -u) -ne 0 ]]; then
    echo "e2e/setup.sh: run me as root (sudo e2e/setup.sh)" >&2
    exit 1
fi

missing=()
command -v squid >/dev/null || missing+=(squid)
command -v ip >/dev/null || missing+=(iproute2)
command -v curl >/dev/null || missing+=(curl)
if ((${#missing[@]})); then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi

if command -v systemctl >/dev/null && systemctl is-active --quiet squid 2>/dev/null; then
    systemctl stop squid
fi
# Without systemd (containers), the package may still have started one.
if pgrep -x squid >/dev/null; then
    squid -k shutdown 2>/dev/null || true
    for _ in $(seq 1 20); do pgrep -x squid >/dev/null || break; sleep 0.5; done
    pkill -x squid 2>/dev/null || true
fi

for addr in 192.168.4.2 192.168.4.20 198.18.0.10; do
    ip addr show dev lo | grep -q "inet $addr/" || ip addr add "$addr/32" dev lo
done

sysctl -q -w net.ipv4.ip_unprivileged_port_start=80

echo "e2e/setup.sh: ready ($(squid -v | head -1))"
