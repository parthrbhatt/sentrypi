#!/bin/sh
# Sums up SentryPi's bare-IP log, to build /etc/sentrypi/lists/allow-ip.txt before switching
# [lists] bare_ip to "block". One line per address and port, busiest first:
#
#   visits  address  port  last seen  devices (LAN addresses)  results
#
# Rotated copies (.1, .2.gz and so on) are read too, so a week of log-only mode shows up whole.
#
#   /opt/sentrypi/deploy/bare-ip-report.sh [LOG]     default: /var/log/squid/bare-ip/bare-ip.log
set -eu
log=${1:-/var/log/squid/bare-ip/bare-ip.log}
found=
for f in "$log" "$log".*; do [ -e "$f" ] && found=1; done
[ -n "$found" ] || { echo "bare-ip-report: no log at $log yet" >&2; exit 1; }
# Fields: 1 time, 2 device, 3 method, 4 address, 5 port, 6 result.
for f in "$log" "$log".*; do [ -e "$f" ] && gzip -cdf "$f"; done | awk '
    NF >= 6 {
        k = $4 " " $5
        n[k]++
        if ($1 > last[k]) last[k] = $1
        if (!((k, $2) in seen)) { seen[k, $2] = 1; dev[k] = dev[k] (dev[k] == "" ? "" : ",") $2 }
        split($6, r, "/")
        if (!((k, r[1]) in rs)) { rs[k, r[1]] = 1; res[k] = res[k] (res[k] == "" ? "" : ",") r[1] }
    }
    END { for (k in n) print n[k], k, last[k], dev[k], res[k] }
' | sort -k1,1nr
