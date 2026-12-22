#!/usr/bin/env bash
# End-to-end test: real Squid, the real helper, decision engine and list builder, with a
# mock Jev and mock websites, so it needs no internet and no API key. Each check is one
# curl through the proxy (or, where noted, one look at what Squid or the engine recorded).
#
#   sudo e2e/setup.sh     # once per machine: installs Squid, adds test addresses
#   uv sync
#   e2e/run.sh
#
# Squid's config is deploy/squid/squid.conf itself, with only its file paths changed and a
# few lines added at the end; see make_squid_conf below. The run's files (configs, logs,
# lists) stay in $SENTRYPI_E2E_WORK, or a new temporary folder, which is printed at the end.
set -uo pipefail

# Nothing here may go through another proxy, or skip ours because of NO_PROXY.
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY no_proxy NO_PROXY

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
WORK=${SENTRYPI_E2E_WORK:-$(mktemp -d -t sentrypi-e2e.XXXXXX)}
mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)

PI=192.168.4.2          # the Pi in deploy/squid/squid.conf: Squid and the block page
DEVICE=192.168.4.20     # a device on the LAN (curl's source address)
ORIGIN=198.18.0.10      # the mock websites
PROXY=http://$PI:3128
ENGINE=http://127.0.0.1:8080
MOCK_JEV_ADDR=127.0.0.1:18081
MOCK_JEV=http://$MOCK_JEV_ADDR
# The mock DNS server for the engine's lookups: its own loopback address, so port 53 is free.
MOCK_DNS_IP=127.53.0.1
ENGINE_LOG=$WORK/engine.log
DECISIONS=$WORK/decisions.jsonl
SQUID_USER=${SENTRYPI_E2E_SQUID_USER:-proxy}
# Its own service name, so its shared memory never clashes with the system's Squid.
SQUID_SERVICE=sentrypie2e
# Stands in for /etc/squid: the builder writes the lists to sentrypi/.
SQUID_ETC=$WORK/etc-squid
SQUID_LISTS=$SQUID_ETC/sentrypi

# Every domain a test asks for. Squid resolves each through the test hosts file, because
# its private-address rule looks up every destination before the lists are checked.
DOMAINS=(
    allowed.e2e.test allowed2.e2e.test cdn.e2e.test ads.e2e.test malware.e2e.test
    cached.e2e.test slow.e2e.test hang.e2e.test down.e2e.test
    myallow.e2e.test myblock.e2e.test ads.myblock.e2e.test both.e2e.test
    feed.e2e.test www.feed.e2e.test unfeed.e2e.test
    error1.e2e.test error2.e2e.test error3.e2e.test error4.e2e.test error5.e2e.test error6.e2e.test
    ads2.e2e.test query.e2e.test secure.xn--pypal-l0gin-yij.test
    records.e2e.test alias.e2e.test nxdomain.e2e.test dnsdrop.e2e.test
)

PIDS=()
PASSED=0
FAILED=0
KNOWN=0
SKIPPED=0
FAILURES=()

log() { printf '%s\n' "$*"; }
die() { printf 'e2e: %s\n' "$*" >&2; exit 2; }

pass() { PASSED=$((PASSED + 1)); printf '  ok    %s\n' "$1"; }
fail() { FAILED=$((FAILED + 1)); FAILURES+=("$1"); printf '  FAIL  %s\n        %s\n' "$1" "$2"; }

# A group of checks this machine can't run, with the reason. It never fails the run.
skip() { SKIPPED=$((SKIPPED + 1)); printf '  skip  %s\n        %s\n' "$1" "$2"; }

# A check that fails today for a reason already reported, and is kept so the run says so.
# It never fails the run; if it starts passing, the run says to turn it back into a check.
# known NAME NEEDLE HAYSTACK WHY
known() {
    KNOWN=$((KNOWN + 1))
    if [[ "$3" == *"$2"* ]]; then
        printf '  FIXED %s\n        now passes: make it a normal check in e2e/run.sh\n' "$1"
    else
        printf '  known %s\n        %s\n' "$1" "$4"
    fi
}

# check NAME EXPECTED ACTUAL
check() {
    if [[ "$3" == "$2" ]]; then pass "$1"; else fail "$1" "expected '$2', got '$3'"; fi
}

# check_contains NAME NEEDLE HAYSTACK
check_contains() {
    if [[ "$3" == *"$2"* ]]; then pass "$1"; else fail "$1" "expected to find '$2' in: ${3:0:300}"; fi
}

# ---- curl helpers. Everything goes from the LAN device's address unless it says otherwise.

# Status of a plain-HTTP request through the proxy.
http_status() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 --interface "$DEVICE" -x "$PROXY" "$@"; }
# Body of a plain-HTTP request through the proxy.
http_body() { curl -s --max-time 10 --interface "$DEVICE" -x "$PROXY" "$@"; }
# Where Squid redirects a blocked plain-HTTP request.
http_location() { curl -s -o /dev/null -w '%{redirect_url}' --max-time 10 --interface "$DEVICE" -x "$PROXY" "$@"; }
# The page a blocked plain-HTTP request ends on: Squid's redirect, followed straight to the
# Pi as deploy/proxy.pac does (it sends 192.168.* direct).
block_page() { curl -s --max-time 10 --interface "$DEVICE" "$(http_location "$1")"; }
# Squid's answer to CONNECT host:port: 200 = tunnel open, 403 = denied by a rule,
# 307 = denied by a list or Jev (deny_info turns the denial into a redirect).
connect_status() {
    curl -s -o /dev/null -w '%{http_connect}' --max-time 10 --interface "$DEVICE" -x "$PROXY" \
        --proxytunnel "http://$1/"
}
# What came back through a CONNECT tunnel (the mock websites speak plain HTTP on 443).
connect_body() { curl -s --max-time 10 --interface "$DEVICE" -x "$PROXY" --proxytunnel "http://$1/"; }

decide() { curl -s --max-time 5 "$ENGINE/v1/decide?domain=$1"; }

# Squid's bare-IP log, once it holds NEEDLE (waiting up to 5 s, as Squid writes it in batches).
bare_ip_log() {
    local text=""
    for _ in $(seq 1 25); do
        text=$(cat "$WORK/log/bare-ip/bare-ip.log" 2>/dev/null)
        [[ "$text" == *"$1"* ]] && break
        sleep 0.2
    done
    printf '%s' "$text"
}
json() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1], {"json": json, "d": d}))' "$1"; }
jev_calls() { curl -s --max-time 5 "$MOCK_JEV/calls" | json "d.get('$1', 0)"; }

# What Squid's latest start or reload logged about the bare_ip_block ACL's file.
bare_ip_block_load() {
    awk '/Processing Configuration File: .*\(depth 0\)/ { text = "" } /bare-ip-block\.squid/ { text = text $0 "\n" }
        END { printf "%s", text }' "$WORK/squid.log"
}
squid_loads() { grep -c "Accepting HTTP Socket connections" "$WORK/squid.log"; }
# Waits up to 10 s for Squid to finish a reload started after it had logged LOADS loads.
wait_for_reload() {
    for _ in $(seq 1 50); do
        (($(squid_loads) > $1)) && return 0
        sleep 0.2
    done
    return 1
}
squid_reload() {
    local loads
    loads=$(squid_loads)
    "$WORK/bin/squid" -k reconfigure >>"$WORK/squid-parse.log" 2>&1 && wait_for_reload "$loads"
}
squid_parse() { "$WORK/bin/squid" -k parse >>"$WORK/squid-parse.log" 2>&1 && echo ok || echo failed; }

# The tag Squid logged for a domain's newest request, waiting up to 5 s for the log to catch up.
squid_tag() {
    local tag=""
    for _ in $(seq 1 25); do
        tag=$(awk -v d="$1" '$7 == d { t = $8 } END { print t }' "$WORK/log/access.log" 2>/dev/null)
        [[ -n "$tag" ]] && break
        sleep 0.2
    done
    printf '%s' "$tag"
}

# The request ID Squid logged for a domain's newest request: the helper's req_id kv-pair, or "-".
squid_req_id() {
    squid_tag "$1" >/dev/null
    awk -v d="$1" '$7 == d { r = $9 } END { print r }' "$WORK/log/access.log" 2>/dev/null
}
# Every req_id Squid logged for a domain, one per line.
squid_req_ids() { awk -v d="$1" '$7 == d { print $9 }' "$WORK/log/access.log" | sort -u; }
# The helper's JSON log lines (its stderr, which Squid writes to cache.log) for one request ID.
helper_log() { cat "$WORK/log/cache.log" "$WORK/squid.log" 2>/dev/null | grep -F "\"req_id\": \"$1\""; }
# The engine's JSON log lines for one request ID.
engine_log() { grep -F "\"req_id\": \"$1\"" "$ENGINE_LOG"; }
decision_log_req_id() {
    python3 -c 'import json,sys; print(*[d["req_id"] for d in map(json.loads, open(sys.argv[1])) if d["host"] == sys.argv[2]])' \
        "$DECISIONS" "$1"
}
# One host's line in decisions.jsonl, or {}.
decision_line() {
    python3 -c 'import json,sys; print(json.dumps(next((d for d in map(json.loads, open(sys.argv[1])) if d["host"] == sys.argv[2]), {})))' \
        "$DECISIONS" "$1"
}
# The facts a host's decision log line records, as JSON.
decision_facts() { decision_line "$1" | json 'json.dumps(d.get("facts", {}))'; }
# The state the mock Jev was sent about a host, as JSON, or {}.
jev_sent() {
    python3 -c 'import json,sys; print(json.dumps(next((b["state"] for b in map(json.loads, open(sys.argv[1])) if b["state"]["host"] == sys.argv[2]), {})))' \
        "$WORK/mock-jev-requests.jsonl" "$1"
}
# The engine's "jev" log line (one per Jev answer) for one request ID, or {}.
jev_event() {
    engine_log "$1" | python3 -c 'import json,sys; print(json.dumps(next((e for e in map(json.loads, sys.stdin) if e["event"] == "jev"), {})))'
}

# ---- Setup

preflight() {
    command -v squid >/dev/null || die "Squid isn't installed: run 'sudo e2e/setup.sh'"
    squid_version=$(squid -v 2>/dev/null | sed -n 's/^Squid Cache: Version \([0-9][0-9.]*\).*/\1/p')
    [[ $squid_version == 6.* ]] || die "SentryPi needs Squid 6.x, but squid -v reports '${squid_version:-an unknown version}'"
    command -v curl >/dev/null || die "curl isn't installed"
    for addr in "$PI" "$DEVICE" "$ORIGIN"; do
        ip -o addr show | grep -q "inet $addr/" || die "$addr isn't on this machine: run 'sudo e2e/setup.sh'"
    done
    [[ $(sysctl -n net.ipv4.ip_unprivileged_port_start) -le 80 || $(id -u) -eq 0 ]] \
        || die "ports 80 and 443 need root: run 'sudo e2e/setup.sh'"
    [[ -x "$REPO/.venv/bin/sentrypi-squid-enforcer" ]] || die "no .venv: run 'uv sync' first"
    if curl -s -o /dev/null --max-time 1 "http://$PI:3128/" || curl -s -o /dev/null --max-time 1 "$ENGINE/healthz"; then
        die "something already listens on port 3128 or 8080; stop it (sudo e2e/setup.sh stops the system's Squid)"
    fi
    if [[ $(id -u) -eq 0 ]]; then
        # Squid won't run as root: it switches to $SQUID_USER, which must be able to start
        # the helper from .venv and write its logs.
        chmod 755 "$WORK"
        runuser -u "$SQUID_USER" -- "$REPO/.venv/bin/sentrypi-squid-enforcer" --help >/dev/null 2>&1 || die \
            "running as root, Squid switches to '$SQUID_USER', who can't run $REPO/.venv/bin/sentrypi-squid-enforcer
    (or the Python it points to: $(readlink -f "$REPO/.venv/bin/python")).
    Run e2e/run.sh as an ordinary user, or let '$SQUID_USER' reach those folders (for example: chmod o+x /root)."
    fi
}

start() {
    local name=$1; shift
    "$@" >"$WORK/$name.log" 2>&1 &
    PIDS+=($!)
}

wait_for() {
    local what=$1 url=$2
    for _ in $(seq 1 100); do
        curl -s -o /dev/null --max-time 1 "$url" && return 0
        sleep 0.1
    done
    die "$what didn't start; see $WORK/$what.log"
}

cleanup() {
    if [[ -f "$WORK/squid.pid" ]]; then
        squid -n "$SQUID_SERVICE" -f "$WORK/squid.conf" -k shutdown >/dev/null 2>&1
        for _ in $(seq 1 50); do [[ -f "$WORK/squid.pid" ]] || break; sleep 0.1; done
    fi
    for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null; done
    wait 2>/dev/null
}
trap cleanup EXIT

write_lists() {
    mkdir -p "$WORK/lists" "$WORK/state"
    cat >"$WORK/lists/allow.txt" <<'EOF'
# The mock Jev would block myallow.*: the allow list must win without asking it.
myallow.e2e.test
# Also on block.txt: the allow list beats the blocklist.
both.e2e.test
EOF
    cat >"$WORK/lists/block.txt" <<'EOF'
myblock.e2e.test
# Covered by the line above; the builder must drop it or Squid refuses to start.
ads.myblock.e2e.test
both.e2e.test
EOF
    # Stands in for the last good HaGeZi download, so the builder runs with --offline.
    cat >"$WORK/state/feed.txt" <<'EOF'
# HaGeZi-style wildcard domains
feed.e2e.test
unfeed.e2e.test
EOF
}

write_engine_conf() {
    cat >"$WORK/engine.toml" <<EOF
# The decision engine's config for the end-to-end test. Only what differs from the
# defaults (and from deploy/config.example.toml) is here.
[listen]
api = "127.0.0.1:8080"
block_page = "$PI:8080"

[jev]
provider = "mock"

[jev.mock]
base_url = "$MOCK_JEV"
model = "mock/jev-e2e"
key_env = "SENTRYPI_E2E_MOCK_KEY"

[cache]
path = "$WORK/cache.sqlite"

[facts]
# No DNS: nothing in the test may need the internet.
cname_lookup = false

[log]
decisions = "$WORK/decisions.jsonl"

[lists]
source_dir = "$WORK/lists"
output_dir = "$SQUID_LISTS"
state_dir = "$WORK/state"
squid_bin = "$WORK/bin/squid"
change_log = "$WORK/list-changes.jsonl"
EOF
    # The list builder runs "squid -k parse" and "squid -k reconfigure"; point them at the test config.
    mkdir -p "$WORK/bin"
    printf '#!/bin/sh\nexec squid -n "%s" -f "%s" "$@"\n' "$SQUID_SERVICE" "$WORK/squid.conf" >"$WORK/bin/squid"
    chmod +x "$WORK/bin/squid"
}

# The deployed squid.conf with its paths moved into $WORK: /etc/squid/ becomes $SQUID_ETC, which
# holds sentrypi/ once the builder runs. Every
# other line, including the LAN range, the access rules, the helper settings and the block
# page addresses, is the deployed one. The helper's path points at a small recorder in
# $WORK/bin that copies everything Squid sends it to log/helper-stdin.log and passes it on
# unchanged to the real helper, so tests can check exactly what the helper is asked. Lines added at the end:
#   pid_filename, hosts_file  so Squid runs unprivileged and finds the mock websites
#   dns_nameservers 127.0.0.1 so no lookup leaves the machine (the hosts file answers)
#   netdb_filename none       nothing written under /var/spool/squid
#   cache_effective_user      only when run as root
make_squid_conf() {
    local conf="$WORK/squid.conf"
    mkdir -p "$WORK/log/bare-ip"
    [[ $(id -u) -eq 0 ]] && chown "$SQUID_USER" "$WORK/log" "$WORK/log/bare-ip"
    mkdir -p "$WORK/bin"
    printf '#!/bin/sh\ntee -a "%s" | "%s" "$@"\n' \
        "$WORK/log/helper-stdin.log" "$REPO/.venv/bin/sentrypi-squid-enforcer" >"$WORK/bin/sentrypi-squid-enforcer"
    chmod 755 "$WORK/bin/sentrypi-squid-enforcer"
    mkdir -p "$SQUID_ETC"
    sed -e "s#/etc/squid/#$SQUID_ETC/#g" \
        -e "s#/opt/sentrypi/\.venv/bin/sentrypi-squid-enforcer#$WORK/bin/sentrypi-squid-enforcer#g" \
        -e "s#/opt/sentrypi/\.venv/bin/#$REPO/.venv/bin/#g" \
        -e "s#/var/log/squid/#$WORK/log/#g" \
        -e "s#^coredump_dir .*#coredump_dir $WORK#" \
        "$REPO/deploy/squid/squid.conf" >"$conf"
    if grep -vE '^[[:space:]]*#' "$conf" | grep -E '/etc/|/opt/|/var/'; then
        die "deploy/squid/squid.conf has a path make_squid_conf doesn't move (above); update e2e/run.sh"
    fi
    for d in "${DOMAINS[@]}"; do printf '%s %s\n' "$ORIGIN" "$d"; done >"$WORK/hosts"
    {
        echo
        echo "# ---- Added by e2e/run.sh"
        echo "pid_filename $WORK/squid.pid"
        echo "hosts_file $WORK/hosts"
        echo "dns_nameservers 127.0.0.1"
        echo "netdb_filename none"
        [[ $(id -u) -eq 0 ]] && echo "cache_effective_user $SQUID_USER"
    } >>"$conf"
}

build_lists() { "$REPO/.venv/bin/sentrypi-hagezi-normal-updater" --config "$WORK/engine.toml" --offline "$@"; }

setup() {
    preflight
    log "e2e: files in $WORK"
    write_lists
    write_engine_conf
    make_squid_conf

    start origin "$REPO/.venv/bin/python" "$REPO/e2e/origin.py" --address "$ORIGIN" --port 80 --port 443
    start mock-jev "$REPO/.venv/bin/python" "$REPO/e2e/mock_jev.py" --listen "$MOCK_JEV_ADDR" \
        --record "$WORK/mock-jev-requests.jsonl"
    SENTRYPI_E2E_MOCK_KEY=mock-key-not-secret \
        start engine "$REPO/.venv/bin/sentrypi-decision-engine" serve --config "$WORK/engine.toml"
    ENGINE_PID=${PIDS[-1]}
    wait_for origin "http://$ORIGIN/"
    wait_for mock-jev "$MOCK_JEV/calls"
    wait_for engine "$ENGINE/healthz"

    # Squid starts before the list builder has ever run, as on a fresh install: no $SQUID_LISTS yet.
    squid -n "$SQUID_SERVICE" -k parse -f "$WORK/squid.conf" >"$WORK/squid-parse.log" 2>&1 || {
        grep -iE 'error|fatal|warning' "$WORK/squid-parse.log"
        die "squid -k parse rejected the test config; see $WORK/squid-parse.log"
    }
    start squid squid -n "$SQUID_SERVICE" -N -d1 -f "$WORK/squid.conf"
    for _ in $(seq 1 100); do
        [[ $(curl -s -o /dev/null -w '%{http_code}' --max-time 1 --interface "$DEVICE" -x "$PROXY" "http://allowed.e2e.test/") == 200 ]] && return 0
        sleep 0.2
    done
    tail -20 "$WORK/squid.log"
    die "Squid didn't start; see $WORK/squid.log"
}

# ---- Tests

test_fresh_install() {
    log "Before the list builder has run (no sentrypi folder, so no bare-ip-block.squid)"
    check "Squid started with no sentrypi folder" "no" "$([[ -e $SQUID_LISTS ]] && echo yes || echo no)"
    check "squid -k parse accepts the config" ok "$(squid_parse)"
    check_contains "Squid noted the missing bare-ip-block.squid and carried on" \
        "ERROR: Can not open file $SQUID_LISTS/bare-ip-block.squid" "$(bare_ip_block_load)"
    check "an ordinary site is allowed" 200 "$(http_status http://allowed.e2e.test/)"
    check "a bare IP address is let through (log-only mode)" 200 "$(http_status "http://$ORIGIN/")"
    check_contains "and logged" "$DEVICE GET $ORIGIN 80 TCP_MISS/200" "$(bare_ip_log "$DEVICE GET $ORIGIN 80")"
    check "a device outside the LAN range is still refused" 403 \
        "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --interface 127.0.0.1 -x "$PROXY" http://allowed.e2e.test/)"

    local loads
    loads=$(squid_loads)
    if build_lists >"$WORK/lists-build.log" 2>&1 && wait_for_reload "$loads"; then
        pass "the first list build loads the lists into the running Squid"
    else
        fail "the first list build loads the lists into the running Squid" "see $WORK/lists-build.log"
    fi
    check "and Squid now reads bare-ip-block.squid without a complaint" "" "$(bare_ip_block_load)"
    check "which holds the unused placeholder address in log-only mode" "192.0.2.255" "$(cat "$SQUID_LISTS/bare-ip-block.squid")"
}

test_squid_rules() {
    log "Squid's access rules"
    check "a device outside the LAN range is refused" 403 \
        "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --interface 127.0.0.1 -x "$PROXY" http://allowed.e2e.test/)"
    check "CONNECT to a port other than 443 is refused" 403 "$(connect_status allowed.e2e.test:8443)"
    check "plain HTTP to a private address is refused" 403 "$(http_status http://192.168.4.1/)"
    check "an ordinary site is allowed over HTTP" 200 "$(http_status http://allowed.e2e.test/)"
    check_contains "the site's own page comes back" "sentrypi-e2e-origin allowed.e2e.test" "$(http_body http://allowed.e2e.test/)"
    check "an ordinary site is allowed through a CONNECT tunnel" 200 "$(connect_status allowed.e2e.test:443)"
    check_contains "the tunnel reaches the site" "sentrypi-e2e-origin allowed.e2e.test:443" "$(connect_body allowed.e2e.test:443)"
    check_contains "a LAN device reaches the block page on the Pi directly" "This site is blocked on this network" \
        "$(curl -s --max-time 10 --interface "$DEVICE" "http://$PI:8080/blocked/list?d=example.com")"
    check_contains "a device set to use the proxy for everything reaches the block page through it" \
        "This site is blocked on this network" "$(http_body "http://$PI:8080/blocked/list?d=example.com")"
    check "the block page exception covers no other port on the Pi" 403 "$(http_status "http://$PI:8081/")"
    check "nor a CONNECT to the block page's port" 403 "$(connect_status "$PI:8080")"
    check "nor a device outside the LAN range" 403 \
        "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --interface 127.0.0.1 -x "$PROXY" "http://$PI:8080/blocked/list?d=example.com")"
}

test_lists() {
    log "Lists (Squid alone, no helper)"
    local built
    built=$(cat "$SQUID_LISTS/block.squid")
    check_contains "the builder wrote the blocklist" ".myblock.e2e.test" "$built"
    if [[ "$built" != *".ads.myblock.e2e.test"* ]]; then
        pass "the builder dropped the entry its parent covers"
    else
        fail "the builder dropped the entry its parent covers" "block.squid still lists .ads.myblock.e2e.test"
    fi

    check "your blocklist redirects plain HTTP to the list block page" \
        "http://$PI:8080/blocked/list?d=myblock.e2e.test" "$(http_location http://myblock.e2e.test/)"
    check_contains "the list block page explains the block" "on one of the blocklists" "$(block_page http://myblock.e2e.test/)"
    check_contains "and is reached through the proxy too" "on one of the blocklists" "$(http_body -L http://myblock.e2e.test/)"
    check "your blocklist covers subdomains over CONNECT (Squid answers 307)" 307 "$(connect_status ads.myblock.e2e.test:443)"
    check "the feed blocks over CONNECT" 307 "$(connect_status feed.e2e.test:443)"
    check "the feed covers subdomains over plain HTTP" \
        "http://$PI:8080/blocked/list?d=www.feed.e2e.test" "$(http_location http://www.feed.e2e.test/)"
    check "your allow list beats Jev" 200 "$(http_status http://myallow.e2e.test/)"
    check "your allow list beats your blocklist" 200 "$(http_status http://both.e2e.test/)"
    check "listed domains never reach the helper (no tag in Squid's log)" "-" "$(squid_tag myblock.e2e.test)"
    check "nor a request ID" "-" "$(squid_req_id myblock.e2e.test)"
    local asked=0
    for d in myallow.e2e.test myblock.e2e.test ads.myblock.e2e.test both.e2e.test feed.e2e.test www.feed.e2e.test; do
        asked=$((asked + $(jev_calls "$d")))
    done
    check "Jev was never asked about a listed domain" 0 "$asked"

    check "a feed domain is blocked before it goes on the allow list" 307 "$(connect_status unfeed.e2e.test:443)"
    echo "unfeed.e2e.test" >>"$WORK/lists/allow.txt"
    if build_lists >>"$WORK/lists-build.log" 2>&1; then
        pass "the list builder checks the new lists with Squid and reloads it"
    else
        fail "the list builder checks the new lists with Squid and reloads it" "see $WORK/lists-build.log"
    fi
    local code=""
    for _ in $(seq 1 25); do
        code=$(connect_status unfeed.e2e.test:443)
        [[ $code == 200 ]] && break
        sleep 0.2
    done
    check "after the reload, the allow list lets it through" 200 "$code"
}

test_bare_ip() {
    log "Visits by bare IP address"
    local origin_line="$DEVICE GET $ORIGIN 80"
    check "log-only mode is the default: a bare IP address is let through" 200 "$(http_status "http://$ORIGIN/")"
    check "over CONNECT too" 200 "$(connect_status "$ORIGIN:443")"
    check_contains "the engine allows it as before" "ip-literal" "$(squid_tag "$ORIGIN")"
    local logged
    logged=$(bare_ip_log "$DEVICE CONNECT $ORIGIN 443")
    check_contains "the bare-IP log records the visit with device, address and port" "$origin_line TCP_MISS/200" "$logged"
    check_contains "and the CONNECT" "$DEVICE CONNECT $ORIGIN 443 TCP_TUNNEL/200" "$logged"
    check "it records only the bare address: no host names, private addresses or the block page" "$ORIGIN" \
        "$(awk '{ print $4 }' <<<"$logged" | sort -u)"
    check_contains "the report sums it up by address and port" "1 $ORIGIN 443 " \
        "$("$REPO/deploy/bare-ip-report.sh" "$WORK/log/bare-ip/bare-ip.log")"

    echo 'bare_ip = "block"' >>"$WORK/engine.toml"
    build_lists >>"$WORK/lists-build.log" 2>&1 || fail "the list builder switches to blocking" "see $WORK/lists-build.log"
    check "bare_ip = \"block\" makes bare_ip_block match every address" all "$(cat "$SQUID_LISTS/bare-ip-block.squid")"
    local where=""
    for _ in $(seq 1 25); do
        where=$(http_location "http://$ORIGIN/page?x=1")
        [[ -n "$where" ]] && break
        sleep 0.2
    done
    check "after the reload, a bare IP address goes to the IP block page" "http://$PI:8080/blocked/ip?d=$ORIGIN" "$where"
    check_contains "which explains the block" "IP allow list" "$(block_page "http://$ORIGIN/")"
    check "a bare IP address is refused over CONNECT (307)" 307 "$(connect_status "$ORIGIN:443")"
    check "a host name at that same address still works" 200 "$(http_status http://allowed.e2e.test/)"
    check_contains "the bare-IP log records the block" "$DEVICE CONNECT $ORIGIN 443 TCP_DENIED/307" \
        "$(bare_ip_log "$DEVICE CONNECT $ORIGIN 443 TCP_DENIED")"

    test_missing_bare_ip_block_file

    printf '# the mock websites\n198.18.0.0/24\nnot-an-address\n' >"$WORK/lists/allow-ip.txt"
    build_lists >>"$WORK/lists-build.log" 2>&1 || fail "the list builder adds the IP allow list" "see $WORK/lists-build.log"
    check "the builder writes the IP allow list, skipping a bad line" "198.18.0.0/24" "$(cat "$SQUID_LISTS/allow-ip.squid")"
    local code=""
    for _ in $(seq 1 25); do
        code=$(http_status "http://$ORIGIN/")
        [[ $code == 200 ]] && break
        sleep 0.2
    done
    check "an address on the IP allow list is let through while blocking" 200 "$code"
    check "over CONNECT too" 200 "$(connect_status "$ORIGIN:443")"
    check "without asking the helper" "-" "$(squid_tag "$ORIGIN")"
    local before
    before=$(grep -c "$ORIGIN" "$WORK/log/bare-ip/bare-ip.log")
    # 203.0.113.5 is a documentation address: blocked at once, and its line marks where this check's lines would be.
    check "an address not on it is still blocked" "http://$PI:8080/blocked/ip?d=203.0.113.5" "$(http_location http://203.0.113.5/)"
    bare_ip_log "203.0.113.5" >/dev/null
    check "allowed addresses get no line in the bare-IP log" "$before" "$(grep -c "$ORIGIN" "$WORK/log/bare-ip/bare-ip.log")"
}

# While blocking: a deleted bare-ip-block.squid, then a deleted sentrypi folder, mean log-only
# mode until the builder runs again; Squid parses and reloads throughout.
test_missing_bare_ip_block_file() {
    log "A missing bare-ip-block.squid, while blocking"
    local tunnels
    tunnels=$(grep -c "CONNECT $ORIGIN 443 TCP_TUNNEL/200" "$WORK/log/bare-ip/bare-ip.log")
    rm "$SQUID_LISTS/bare-ip-block.squid"
    check "squid -k parse accepts the config without bare-ip-block.squid" ok "$(squid_parse)"
    squid_reload || fail "Squid reloads without bare-ip-block.squid" "see $WORK/squid.log"
    check_contains "Squid noted the missing file and carried on" \
        "ERROR: Can not open file $SQUID_LISTS/bare-ip-block.squid" "$(bare_ip_block_load)"
    check "a bare IP address is let through again (log-only mode)" 200 "$(http_status "http://$ORIGIN/")"
    check "over CONNECT too" 200 "$(connect_status "$ORIGIN:443")"
    local now=""
    for _ in $(seq 1 25); do
        now=$(grep -c "$DEVICE CONNECT $ORIGIN 443 TCP_TUNNEL/200" "$WORK/log/bare-ip/bare-ip.log")
        ((now > tunnels)) && break
        sleep 0.2
    done
    check "and the bare-IP log records the tunnel" $((tunnels + 1)) "$now"
    check "your blocklist still blocks" "http://$PI:8080/blocked/list?d=myblock.e2e.test" "$(http_location http://myblock.e2e.test/)"
    check "the feed still blocks" 307 "$(connect_status feed.e2e.test:443)"
    check "CONNECT to a port other than 443 is still refused" 403 "$(connect_status allowed.e2e.test:8443)"
    check "plain HTTP to a private address is still refused" 403 "$(http_status http://192.168.4.1/)"

    local loads
    loads=$(squid_loads)
    build_lists >>"$WORK/lists-build.log" 2>&1 && wait_for_reload "$loads" \
        || fail "the list builder writes bare-ip-block.squid again" "see $WORK/lists-build.log"
    check "the next list build writes it back, and bare IP addresses are blocked again" \
        "http://$PI:8080/blocked/ip?d=$ORIGIN" "$(http_location "http://$ORIGIN/")"

    log "A missing sentrypi folder, while blocking"
    rm -r "$SQUID_LISTS"
    check "squid -k parse accepts the config without the folder" ok "$(squid_parse)"
    squid_reload || fail "Squid reloads without the folder" "see $WORK/squid.log"
    check_contains "Squid noted the missing file and carried on" \
        "ERROR: Can not open file $SQUID_LISTS/bare-ip-block.squid" "$(bare_ip_block_load)"
    check "a bare IP address is let through (log-only mode)" 200 "$(http_status "http://$ORIGIN/")"
    check "an ordinary site is allowed" 200 "$(http_status http://allowed.e2e.test/)"
    check "a device outside the LAN range is still refused" 403 \
        "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 --interface 127.0.0.1 -x "$PROXY" http://allowed.e2e.test/)"
    check "plain HTTP to a private address is still refused" 403 "$(http_status http://192.168.4.1/)"

    loads=$(squid_loads)
    build_lists >>"$WORK/lists-build.log" 2>&1 && wait_for_reload "$loads" \
        || fail "the list builder makes the folder again" "see $WORK/lists-build.log"
    check "the next list build makes the folder again, and bare IP addresses are blocked again" \
        "http://$PI:8080/blocked/ip?d=$ORIGIN" "$(http_location "http://$ORIGIN/")"
    check "your blocklist blocks again" "http://$PI:8080/blocked/list?d=myblock.e2e.test" "$(http_location http://myblock.e2e.test/)"
}

test_jev() {
    log "Helper and decision engine, with the mock Jev"
    check "Jev's block sends plain HTTP to the AI block page" \
        "http://$PI:8080/blocked/ai?d=ads.e2e.test" "$(http_location http://ads.e2e.test/)"
    check_contains "the AI block page gives Jev's reason" "Advertising or tracking" "$(block_page http://ads.e2e.test/)"
    check_contains "through the proxy too" "Advertising or tracking" "$(http_body -L http://ads.e2e.test/)"
    check_contains "Squid logs the helper's tag" "jev:block:" "$(squid_tag ads.e2e.test)"
    local rid
    rid=$(squid_req_id ads.e2e.test)
    if [[ "$rid" =~ ^[0-9a-f]{16}$ ]]; then
        pass "Squid logs the helper's request ID at the end of the line ($rid)"
    else
        fail "Squid logs the helper's request ID at the end of the line" "got '$rid'"
    fi
    check "repeat visits answered from Squid's helper cache log the same ID" "$rid" "$(squid_req_ids ads.e2e.test)"
    check_contains "the engine logged its decision under that ID" '"domain": "ads.e2e.test"' "$(engine_log "$rid")"
    check "at the default log level, the helper logged nothing for that successful lookup" "" "$(helper_log "$rid")"
    check "nor for any other successful lookup" "" "$(cat "$WORK/log/cache.log" "$WORK/squid.log" 2>/dev/null | grep -F '"event": "lookup"')"
    check "the decision log has Jev's answer under that ID" "$rid" "$(decision_log_req_id ads.e2e.test)"
    check "the engine logged Jev's answer with its telemetry under that ID" \
        "ads.e2e.test block category mock/jev-e2e 100 3 0.0 False True" \
        "$(jev_event "$rid" | json '" ".join(map(str, [d.get("domain"), d.get("verdict"), d.get("rule"), d.get("model"), d.get("input_tokens"), d.get("output_tokens"), d.get("cost"), d.get("late"), isinstance(d.get("latency_ms"), (int, float))]))')"
    check "the decision log records Jev's latency, tokens, cost and that it wasn't late" "block category mock/jev-e2e 100 3 0.0 False" \
        "$(decision_line ads.e2e.test | json '" ".join(map(str, [d.get("verdict"), d.get("rule"), d.get("model"), d.get("input_tokens"), d.get("output_tokens"), d.get("cost"), d.get("late")]))')"
    check "a likely malware site is refused over CONNECT" 307 "$(connect_status malware.e2e.test:443)"
    check "infrastructure is allowed" 200 "$(connect_status cdn.e2e.test:443)"
    check_contains "Squid logs the allow" "jev:allow:" "$(squid_tag cdn.e2e.test)"
}

test_plain_http_urls() {
    log "Plain HTTP URLs with a path and a query string: only the host name is checked or sent on"
    local marker=E2E-QUERY-MARKER
    check "your blocklist blocks a URL with a path" \
        "http://$PI:8080/blocked/list?d=myblock.e2e.test" "$(http_location "http://myblock.e2e.test/secret/page?token=$marker")"
    check "the feed blocks a subdomain's URL with a path" \
        "http://$PI:8080/blocked/list?d=www.feed.e2e.test" "$(http_location "http://www.feed.e2e.test/a/b?token=$marker")"
    check "Jev's block covers a URL with a path" \
        "http://$PI:8080/blocked/ai?d=ads2.e2e.test" "$(http_location "http://ads2.e2e.test/some/page?token=$marker")"
    check_contains "Squid logs it under the host name alone" "jev:block:" "$(squid_tag ads2.e2e.test)"
    check "a URL with a query string and no path is allowed" 200 "$(http_status "http://query.e2e.test?token=$marker")"
    check_contains "and logged under the host name alone" "jev:allow:" "$(squid_tag query.e2e.test)"
    check "the helper was sent the host names alone" "ads2.e2e.test query.e2e.test" \
        "$(awk '$2 ~ /^(ads2|query)\./ { print $2 }' "$WORK/log/helper-stdin.log" | sort -u | paste -sd ' ')"
    check "no line sent to the helper has a path or a query string" "" \
        "$(grep -E '[/?]' "$WORK/log/helper-stdin.log")"
    check "Jev was asked about each host once, by name" "1 1" "$(jev_calls ads2.e2e.test) $(jev_calls query.e2e.test)"
    check_contains "the website itself got the whole URL" "?token=$marker" "$(cat "$WORK/origin.log")"
    check "the query string reached nothing else (helper, engine, Jev, Squid's logs, decision log)" "" \
        "$(grep -rl --exclude=origin.log "$marker" "$WORK")"
}

test_lexical() {
    log "Lexical signals in the facts sent to Jev"
    local host=secure.xn--pypal-l0gin-yij.test
    check "a look-alike punycode site is allowed by the mock Jev" 200 "$(http_status "http://$host/")"
    # Its domain is pаypal-l0gin with a Cyrillic а: 12 characters, p and l twice (3.25 bits
    # each), one digit (1/12) and one hyphen. secure is the only subdomain.
    check "the decision log has every lexical signal, with the right values" \
        "punycode=True subdomain_depth=1 host_length=31 domain_entropy=3.25 max_label_entropy=3.25 domain_digit_ratio=0.08 domain_hyphens=1" \
        "$(decision_facts "$host" | json '" ".join(f"{k}={v}" for k, v in d.get("lexical", {}).items())')"
    check "Jev was sent the same facts" "$(decision_facts "$host")" "$(jev_sent "$host")"
    check "with DNS off, the facts hold no DNS records and an empty CNAME chain" \
        "cname_chain host household_policy lexical registrable_domain tld []" \
        "$(decision_facts "$host" | json '" ".join(sorted(d)) + " " + str(d.get("cname_chain"))')"
}

test_cache() {
    log "Cache"
    check "a new site is allowed" 200 "$(http_status http://cached.e2e.test/)"
    check "and again" 200 "$(http_status http://cached.e2e.test/)"
    check "the engine answers it from its cache" True "$(decide cached.e2e.test | json 'd["cached"]')"
    check "Jev was asked about it once" 1 "$(jev_calls cached.e2e.test)"
}

test_fail_open() {
    log "Failing open"
    local t
    t=$(curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 10 --interface "$DEVICE" -x "$PROXY" http://slow.e2e.test/)
    check "a slow Jev answer lets the site through" 200 "${t% *}"
    check_contains "after the 0.8 s budget" "failopen:timeout" "$(squid_tag slow.e2e.test)"
    if python3 -c "import sys; sys.exit(not float(sys.argv[1]) < 1.4)" "${t#* }"; then
        pass "within the budget, not Jev's 1.5 s (took ${t#* } s)"
    else
        fail "within the budget, not Jev's 1.5 s" "took ${t#* } s"
    fi
    sleep 1.2
    check "the late answer still reaches the cache" "block True" \
        "$(decide slow.e2e.test | json 'd["verdict"] + " " + str(d["cached"])')"
    rid=$(squid_req_id slow.e2e.test)
    check "the late answer is logged as late under the request that asked" "$rid True block" \
        "$(jev_event "$rid" | json '" ".join(map(str, [d.get("req_id"), d.get("late"), d.get("verdict")]))')"
    check "and recorded as late in the decision log" "$rid True" \
        "$(decision_line slow.e2e.test | json '" ".join(map(str, [d.get("req_id"), d.get("late")]))')"

    check "a Jev that never answers lets the site through" 200 "$(http_status http://hang.e2e.test/)"
    check_contains "with a timeout tag" "failopen:timeout" "$(squid_tag hang.e2e.test)"
    rid=$(squid_req_id hang.e2e.test)
    # Let the hung call reach its 3 s timeout, then a good answer resets the breaker's count.
    sleep 2.5
    check_contains "the Jev call that timed out is logged as a late failure under its request ID" '"late": true' \
        "$(engine_log "$rid" | grep -F '"event": "jev failed"')"
    check "a good answer after that" 200 "$(http_status http://allowed2.e2e.test/)"

    log "Circuit breaker"
    local n
    for n in 1 2 3 4 5; do
        check "Jev error $n of 5 lets the site through" 200 "$(http_status "http://error$n.e2e.test/")"
    done
    check_contains "with a failopen tag" "failopen:" "$(squid_tag error5.e2e.test)"
    check "five errors in a row open the breaker" open "$(curl -s "$ENGINE/healthz" | json 'd["breaker"]')"
    check "with the breaker open, a new site is let through" 200 "$(http_status http://error6.e2e.test/)"
    check "without asking Jev" "failopen:breaker 0" "$(squid_tag error6.e2e.test) $(jev_calls error6.e2e.test)"

    log "Decision engine down"
    kill "$ENGINE_PID" 2>/dev/null
    wait "$ENGINE_PID" 2>/dev/null
    check "with the engine stopped, a new site is let through" 200 "$(http_status http://down.e2e.test/)"
    check_contains "with the helper's refused tag" "failopen:refused" "$(squid_tag down.e2e.test)"
    local rid
    rid=$(squid_req_id down.e2e.test)
    check_contains "and a request ID the helper logged with the reason" '"reason": "refused"' "$(helper_log "$rid")"
}

# A second engine with DNS on, in a private mount namespace whose /etc/resolv.conf points at
# e2e/mock_dns.py, so its lookups never leave the machine. The machine's resolv.conf and
# port 53 elsewhere are untouched. Needs root or "sudo -n", for the namespace and so the mock
# DNS server (run as this user, with only the capability to bind port 53) can listen on 53.
test_dns_facts() {
    log "DNS records in the facts sent to Jev (a second engine, with the mock DNS server)"
    local as_root=()
    if [[ $(id -u) -ne 0 ]]; then
        if ! sudo -n true 2>/dev/null; then
            skip "DNS records in the facts" "needs root or passwordless sudo for a private /etc/resolv.conf"
            return
        fi
        as_root=(sudo -n)
    fi
    command -v unshare >/dev/null && command -v setpriv >/dev/null \
        || { skip "DNS records in the facts" "needs unshare and setpriv (util-linux)"; return; }
    local resolv_before
    resolv_before=$(cat /etc/resolv.conf)
    local as_me=(setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups)

    printf 'nameserver %s\n' "$MOCK_DNS_IP" >"$WORK/resolv.conf"
    sed -e "s#$WORK/cache.sqlite#$WORK/cache-dns.sqlite#" -e "s#$WORK/decisions.jsonl#$WORK/decisions-dns.jsonl#" \
        -e '/^# No DNS/d' -e 's#^cname_lookup = false#cname_lookup = true#' "$WORK/engine.toml" >"$WORK/engine-dns.toml"
    ENGINE_LOG=$WORK/engine-dns.log
    DECISIONS=$WORK/decisions-dns.jsonl

    start mock-dns "${as_root[@]}" "${as_me[@]}" --inh-caps=+net_bind_service --ambient-caps=+net_bind_service -- \
        "$REPO/.venv/bin/python" "$REPO/e2e/mock_dns.py" --listen "$MOCK_DNS_IP:53"
    for _ in $(seq 1 50); do grep -q listening "$WORK/mock-dns.log" && break; sleep 0.1; done
    grep -q listening "$WORK/mock-dns.log" || die "the mock DNS server didn't start; see $WORK/mock-dns.log"
    start engine-dns "${as_root[@]}" unshare -m sh -c 'mount --bind "$0" /etc/resolv.conf && exec "$@"' \
        "$WORK/resolv.conf" "${as_me[@]}" -- env SENTRYPI_E2E_MOCK_KEY=mock-key-not-secret \
        "$REPO/.venv/bin/sentrypi-decision-engine" serve --config "$WORK/engine-dns.toml"
    wait_for engine-dns "$ENGINE/healthz"

    local lists='" ".join(k + "=" + ",".join(d.get(k, ["missing"])) for k in ("a_records", "aaaa_records", "ns_records", "cname_chain"))'
    check "a site with A and AAAA records is allowed" 200 "$(http_status http://records.e2e.test/)"
    check "the decision log has its public addresses, sorted and without the private ones, and the domain's NS records" \
        "a_records=11.22.33.44,11.22.33.45 aaaa_records=2a01:4f8::1 ns_records=ns1.e2e.test,ns2.e2e.test cname_chain=" \
        "$(decision_facts records.e2e.test | json "$lists")"
    check "Jev was sent the same facts" "$(decision_facts records.e2e.test)" "$(jev_sent records.e2e.test)"
    check "a site behind a CNAME is allowed" 200 "$(connect_status alias.e2e.test:443)"
    check "the decision log has its CNAME chain and the target's address" \
        "a_records=11.22.33.46 aaaa_records= ns_records=ns1.e2e.test,ns2.e2e.test cname_chain=edge.e2e.test" \
        "$(decision_facts alias.e2e.test | json "$lists")"
    check "a name the resolver says doesn't exist is allowed" 200 "$(http_status http://nxdomain.e2e.test/)"
    check "with no records for the name itself" "a_records= aaaa_records= ns_records=ns1.e2e.test,ns2.e2e.test cname_chain=" \
        "$(decision_facts nxdomain.e2e.test | json "$lists")"
    check "and Jev's answer, with no timeout warning, under its request ID" "jev" \
        "$(engine_log "$(squid_req_id nxdomain.e2e.test)" | grep -oE '"event": "(jev|dns lookup timed out)"' | cut -d'"' -f4)"

    check "a site whose DNS lookups go unanswered is still decided by Jev" 200 "$(http_status http://dnsdrop.e2e.test/)"
    check_contains "within the budget" "jev:allow:" "$(squid_tag dnsdrop.e2e.test)"
    local rid
    rid=$(squid_req_id dnsdrop.e2e.test)
    check "the engine logged a timeout warning for each unanswered lookup under its request ID" \
        "warning dnsdrop.e2e.test A 0.3, warning dnsdrop.e2e.test AAAA 0.3, warning dnsdrop.e2e.test CNAME 0.3" \
        "$(engine_log "$rid" | python3 -c 'import json,sys; print(", ".join(sorted(" ".join(map(str, [e["level"], e["domain"], e["rdtype"], e["timeout"]])) for e in map(json.loads, sys.stdin) if e["event"] == "dns lookup timed out")))')"
    check "the decision log keeps the lookup that was answered" \
        "a_records= aaaa_records= ns_records=ns1.e2e.test,ns2.e2e.test cname_chain=" \
        "$(decision_facts dnsdrop.e2e.test | json "$lists")"
    check "the machine's own resolv.conf is untouched" "$resolv_before" "$(cat /etc/resolv.conf)"
}

setup
test_fresh_install
test_squid_rules
test_lists
test_bare_ip
test_jev
test_lexical
test_plain_http_urls
test_cache
test_fail_open
test_dns_facts

log ""
log "e2e: $PASSED passed, $FAILED failed, $KNOWN known issue(s), $SKIPPED skipped. Logs and configs: $WORK"
if ((FAILED)); then
    printf '  failed: %s\n' "${FAILURES[@]}"
    for f in squid engine engine-dns mock-jev mock-dns; do
        log "---- last lines of $f.log"
        tail -15 "$WORK/$f.log" 2>/dev/null
    done
    log "---- last lines of Squid's access.log"
    tail -15 "$WORK/log/access.log" 2>/dev/null
    exit 1
fi
