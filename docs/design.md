# SentryPi: phase one design

This is the source of truth for what SentryPi is and how phase one works. It started as Parth's design doc of 11 and 12 December 2026 and moved into the repo so every agent and contributor sees the whole picture. If you change how SentryPi works, update this file in the same pull request.

Changes since the original doc: the `gateway`/`gatewayd` names became `sentrypi`, with the code split into separate projects (the decision engine, the Squid enforcer and the HaGeZi Normal updater job, each with its own command, plus shared code; see Code layout below), and paths under `/opt/sentrypi`, `/etc/sentrypi`, `/var/lib/sentrypi` and `/var/log/sentrypi`; comments in the Squid config and systemd units moved onto their own lines, because neither format allows a comment at the end of a line; and the async TypeSafe client's settings were checked against the `typesafe-sdk` 0.7.6 source.

Phase one is a Raspberry Pi running Squid as an explicit forward proxy that blocks known ad, tracker and malware domains from lists, and asks a small local decision engine, backed by Jev, about every other domain. It decides on the domain only, never decrypts HTTPS, and fails open: if the decision engine or Jev is slow or down, traffic goes through.

## Overview

**Goals for phase one**

- Block ads, trackers and known-bad domains from lists enforced in Squid, and use Jev to decide the domains no list covers.
- Run on a Raspberry Pi 4 or 5 with most of its memory and CPU still free.
- Keep the proxy and the decision engine separate, so Squid can be swapped later (Envoy, a DNS resolver, a WireGuard gateway) without touching the decision logic.
- Never break browsing because the AI side is slow or unreachable.
- Log every decision with enough detail to tune thresholds, build a training set and write the blog post.

**Non-goals for phase one**

- HTTPS decryption (SSL bump). The decision uses the CONNECT host or the Host header only.
- Transparent interception. The Eero can't redirect traffic, so clients are configured to use the proxy.
- Page caching. Squid passes traffic through and caches nothing.
- Per-user policy, authentication or a web dashboard.
- Running a model on the Pi. Jev is a hosted service.

## Architecture

```mermaid
flowchart LR
    D[Devices on the LAN] -->|proxy :3128| S[Squid<br/>allow list, own blocklist,<br/>HaGeZi Normal]
    S -->|unlisted domain| H[sentrypi-squid-enforcer]
    H -->|GET /v1/decide| SVC[sentrypi-decision-engine<br/>decision engine + cache]
    SVC -->|new domain only| J[(Jev via OpenRouter)]
    S -->|allowed| W[Websites]
    S -.->|blocked plain HTTP: redirect| B[Block page on the Pi :8080]
```

A device sends every request to Squid, which checks its allow list and blocklists first. Only a domain no list covers goes to the helper, which asks the decision engine; the engine answers from its cache and calls Jev only for a domain it hasn't seen. Allowed requests go straight out to the website. A blocked plain-HTTP request is redirected to the engine's block page (dashed line).

## Deployment models

The decision engine doesn't care how traffic reaches it, so each deployment model is a different enforcer on the same engine. Phase one builds the explicit proxy only; the rest are listed so the API isn't designed into a corner.

| Feature | Explicit proxy (phase one) | Transparent proxy on a router | DNS steering | WireGuard to the Pi |
|---|---|---|---|---|
| Needs client setup | Yes: proxy settings or a PAC file per device | No | Point DNS at the Pi | Install a VPN profile |
| Works with the Eero | Yes | No: the Eero can't redirect traffic | Yes, by setting the Pi as the DNS server | Yes |
| Domain the decision sees | CONNECT host or Host header | SNI or Host header | Queried name | SNI or Host header, via a proxy on the tunnel |
| Catches apps that ignore proxy settings | No | Yes | Yes, unless the app uses encrypted DNS | Yes |
| Custom block page | Plain HTTP only | Plain HTTP only | No | Plain HTTP only |
| Knows which device asked | Source IP | Source IP | Source IP | Peer key |

Encrypted DNS (DoH, DoT) doesn't matter for the explicit proxy, because the browser still tells Squid the host name in CONNECT. It matters a lot for DNS steering, where it bypasses the Pi entirely.

## Squid configuration

The whole phase one config is below, written for Squid 6 (Raspberry Pi OS Trixie, Debian 13 and Ubuntu 24.04 ship Squid 6 through `apt`, whose security updates keep flowing). The key design choice: the AI rule is a **deny** rule whose ACL matches when the helper answers OK, meaning "block". Anything that stops Squid getting an answer, such as an ERR from the helper, a full queue or a dead helper, leaves that ACL unmatched, so the request falls through to allow. That is what makes the gateway fail open.

```
# /etc/squid/squid.conf  (phase one: explicit proxy, no caching, blocklists, AI decision per domain)

visible_hostname sentrypi
http_port 3128

# ---- Who may use the proxy (check your Eero's LAN range in the Eero app)
acl localnet src 192.168.4.0/22
acl localnet src fd00::/8
# Link-local IPv6 never crosses the router. Macs and iPhones often reach sentrypi.local this way.
acl localnet src fe80::/10

# ---- Ports and methods
acl SSL_ports port 443
acl Safe_ports port 80
acl Safe_ports port 443
acl CONNECT method CONNECT

# ---- Destinations the proxy must never reach (router admin, other LAN devices, cloud metadata)
acl private_dst dst 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 127.0.0.0/8
acl private_dst dst 169.254.0.0/16 100.64.0.0/10 ::1 fc00::/7 fe80::/10

# ---- SentryPi's own block page, served by the decision engine on the Pi
# 192.168.4.2 is the address reserved for the Pi in the router: change it to yours
acl sentrypi_ui dst 192.168.4.2
acl sentrypi_ui_port port 8080

# ---- Blocklists, enforced by Squid before the AI check
# Built by `sentrypi-hagezi-normal-updater` from /etc/sentrypi/lists/; never edit these by hand.
# A leading dot matches the domain and every subdomain. -n: no reverse DNS for IP addresses.
acl my_allow   dstdomain -n "/etc/squid/sentrypi/allow.squid"
acl my_block   dstdomain -n "/etc/squid/sentrypi/block.squid"
acl feed_block dstdomain -n "/etc/squid/sentrypi/feed.squid"

# ---- Visits by bare IP address, such as http://203.0.113.7/, which no list or Jev can judge
# ip_literal: the request's host is an IPv4 or IPv6 address, not a name.
acl ip_literal dstdom_regex -n -i ^[0-9]+(\.[0-9]+){3}$ ^\[?[0-9a-f.]*:[0-9a-f:.]*\]?$
# Your IP allow list, built from /etc/sentrypi/lists/allow-ip.txt.
acl my_allow_ip dst "/etc/squid/sentrypi/allow-ip.squid"
# Bare IP addresses to block, built from [lists] bare_ip in /etc/sentrypi/config.toml: "all"
# while blocking, only the unused address 192.0.2.255 in log-only mode. If the file or its folder
# is missing, Squid logs an error and starts anyway, in log-only mode until the builder runs.
acl bare_ip_block dst "/etc/squid/sentrypi/bare-ip-block.squid"

# ---- AI decision: helper answers OK = block, ERR = allow
external_acl_type ai_gate ttl=600 negative_ttl=30 grace=50 \
    children-max=2 children-startup=1 children-idle=1 \
    concurrency=64 queue-size=256 cache=8192 \
    %>rd /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080
acl ai_blocked external ai_gate

# ---- Access rules, first match wins
http_access deny CONNECT !SSL_ports
# SentryPi's block page on the Pi's port 8080, for devices that send everything through the proxy:
# plain HTTP from the LAN to that one address and port, before the port rule would refuse it
http_access allow localnet sentrypi_ui sentrypi_ui_port
http_access deny !Safe_ports
http_access allow localhost manager
http_access deny manager
http_access deny private_dst
http_access deny !localnet
# your exceptions beat every list and Jev
http_access allow localnet my_allow
# bare IP addresses on your IP allow list
http_access allow localnet ip_literal my_allow_ip
# any other bare IP address, while blocking
http_access deny ip_literal bare_ip_block
# your own blocklist
http_access deny my_block
# public ad, tracker and malware list
http_access deny feed_block
# Jev, only for domains no list covers
http_access deny ai_blocked
http_access allow localnet
http_access deny all

# ---- Block pages for plain HTTP (browsers never show a proxy page for HTTPS)
deny_info http://192.168.4.2:8080/blocked/list?d=%H my_block
deny_info http://192.168.4.2:8080/blocked/list?d=%H feed_block
deny_info http://192.168.4.2:8080/blocked/ai?d=%H ai_blocked
deny_info http://192.168.4.2:8080/blocked/ip?d=%H bare_ip_block

# ---- No page caching
cache deny all
cache_mem 8 MB
# no cache_dir line, so nothing is written to disk

# ---- Privacy toward websites
forwarded_for delete
via off

# ---- Logging: one line per request, with the helper's decision tag and request ID
# req_id is the helper's kv-pair, also in the helper's and the engine's logs; "-" if no helper was asked.
logformat gw %ts.%03tu %6tr %>a %Ss/%03>Hs %<st %rm %>rd %ea %note{req_id}
access_log daemon:/var/log/squid/access.log logformat=gw
# Every visit by a bare IP address that isn't on your IP allow list, whether or not it was
# blocked: time, device, method, address, port, result. Build allow-ip.txt from it before
# switching bare_ip to "block". deploy/bare-ip-report.sh sums it up.
logformat bare_ip %{%Y-%m-%dT%H:%M:%S%z}tl %>a %rm %>rd %>rP %Ss/%03>Hs
access_log daemon:/var/log/squid/bare-ip/bare-ip.log logformat=bare_ip ip_literal !my_allow_ip !private_dst
cache_log /var/log/squid/cache.log

shutdown_lifetime 3 seconds
coredump_dir /var/spool/squid
```

**Why each part is there**

- **LAN only:** `deny !localnet` comes before the AI rule, so strangers can't use the proxy and can't run up Jev calls. 192.168.4.0/22 is the Eero default, and 192.168.4.2 is an example of the fixed address you reserve for the Pi in the Eero app. Squid matches and redirects by address, so that address is written in squid.conf (the `sentrypi_ui` line and the four `deny_info` lines) and in the engine's `block_page` setting; Squid itself listens on port 3128 on every address the Pi has. Devices find the Pi by name, as `sentrypi.local`, which the Pi announces on the network once its hostname is `sentrypi`. Many Android devices can't look up `.local` names; they use the reserved address instead. Macs and iPhones often reach `sentrypi.local` over link-local IPv6 (fe80::), so `localnet` includes fe80::/10; those addresses only work on the same network and are never routed from outside.
- **Safe ports and CONNECT to 443 only:** stops the proxy being used to tunnel SSH, SMTP or anything else.
- **Block page before the port rule:** a device that sends everything through the proxy, such as the Chrome profile in the test plan, fetches the block page through Squid too. Port 8080 isn't a safe port, so the block page rule comes before `deny !Safe_ports`, and after `deny CONNECT !SSL_ports`. It lets through only plain HTTP from the LAN to the Pi's address on port 8080, where the engine serves nothing but `/blocked/*`; every other port, a CONNECT to 8080 and clients outside the LAN are still refused. Devices using `deploy/proxy.pac` go to the Pi directly and never reach this rule.
- **No CONNECT or HTTP to private addresses:** stops a web page, or a compromised device, using the Pi to reach the Eero's admin page or other home devices. The one exception is SentryPi's own block page on port 8080.
- **%>rd:** the request's domain. For CONNECT it is the host in `CONNECT host:443`; for plain HTTP it is the host in the URL, without the path, query string, port or any user name, lowercased and without a trailing dot, so a URL's path and query string never reach the helper, the engine, Jev or the decision log. The end-to-end test checks this on every pull request. It replaces the older `%DST` code, which still works in some versions but is deprecated. A client that connects by IP address sends an IP, which the decision engine handles as its own case.
- **ttl and negative_ttl:** Squid's own cache is the second layer. Blocks (OK) are kept 10 minutes. Allows (ERR) are kept only 30 seconds, because a fail-open answer is also an ERR and shouldn't stick. The real cache, with longer TTLs, lives in the decision engine.
- **grace=50:** when a cached answer is past half its life, Squid answers from cache and refreshes in the background.
- **concurrency=64 with two children:** one helper process handles many lookups at once, so a slow Jev call never holds up other sites. `queue-size=256` leaves room for bursts; if the queue ever overflows, Squid skips the ACL and the request is allowed.
- **deny_info:** blocked plain-HTTP requests are redirected to a page on the Pi that says why. Blocked HTTPS requests just fail, because browsers refuse to show a proxy's page for CONNECT; Chrome shows ERR_TUNNEL_CONNECTION_FAILED.
- **cache deny all:** Squid only passes traffic through, which keeps memory in the tens of megabytes and nothing on the SD card but logs.
- **forwarded_for delete and via off:** websites don't learn the device's LAN address or that a proxy is in use.
- **Bare IP addresses:** a request whose host is an IP address, such as `http://203.0.113.7/` or `CONNECT 203.0.113.7:443`, matches no domain list, and Jev can't judge a number. See "Visits by bare IP address" below.
- **%ea in the log:** the helper returns a short tag such as `log=jev:block:0.91` so every Squid log line says why it was decided.
- **%note{req_id} at the end of the log line:** the request ID the helper returned as `req_id=` (see "Request IDs" below), so a Squid line leads to the helper's and the engine's log lines for the same lookup. It's last so the fields before it keep their positions. Requests Squid decides itself (your lists, the feed, bare IP addresses) never reach the helper and log `-`.

Two things to confirm on the real Pi: that `%>rd` gives the bare host for CONNECT on the installed Squid version, and that a full helper queue really allows rather than denies. Both are in the test plan below.

### Blocklists in Squid

Known domains are blocked by Squid itself, ahead of the AI check, so they cost no helper call, no Jev call and keep working when the decision engine is down. Ads and tracking are blocked this way, using a public list, with Jev as a second net for ad domains the list misses.

| Squid ACL | Source file in `/etc/sentrypi/lists/` | What it holds |
|---|---|---|
| `my_allow` | `allow.txt` | Your exceptions, for a site a list or Jev blocks by mistake. Checked first. |
| `my_block` | `block.txt` | Domains you block yourself |
| `feed_block` | downloaded | A public ad, tracker and malware list, refreshed daily |

**How Squid matches.** `dstdomain` compares the host of the request: the host in `CONNECT host:443` for HTTPS, the host in the URL for plain HTTP. An entry with a leading dot, `.doubleclick.net`, matches that domain and every subdomain; without the dot it matches only that exact name. The `-n` flag stops Squid doing a reverse DNS lookup when a client connects by IP address, which would otherwise slow those requests down.

**The one trap: overlapping entries stop Squid.** If one file holds both `.example.com` and `.ads.example.com`, Squid 3.5 through 6.x refuses to start ("is a subdomain of", then FATAL). Squid's developers fixed this only in the version 7 code. So Squid never reads the raw files; a small script builds clean ones.

**The list builder** (`sentrypi-hagezi-normal-updater`, run daily by a systemd timer and by hand after editing your files):

1. Download the feed over HTTPS to a temporary file.
2. Reject the download if it's suspiciously small or large (fewer than 50,000 or more than 500,000 lines) or more than 0.1% of its lines aren't valid domain names; keep the last good copy (in `/var/lib/sentrypi/feed.txt`) in that case. A handful of bad lines in an otherwise good feed are skipped rather than costing a day's update. All three limits are settings under `[lists]`. Lines in your own files that aren't domain names are skipped with a warning.
3. Lowercase, strip comments and blanks, convert to punycode, add the leading dot, sort, remove duplicates and remove any entry already covered by a parent domain.
4. Write `allow.squid`, `block.squid` and `feed.squid` next to the live files in `/etc/squid/sentrypi/`. An empty list gets the single entry `.invalid`, so Squid never sees an empty ACL. Also write `allow-ip.squid` from `allow-ip.txt` (overlapping ranges merged; an empty list gets the documentation address 192.0.2.255, which is never on the internet) and `bare-ip-block.squid` from `[lists] bare_ip` (see "Visits by bare IP address" below).
5. Swap the new files in, run `squid -k parse`; if it fails, put the old files back and stop.
6. Run `squid -k reconfigure`. No cache needs clearing, because Squid checks the lists before it asks the helper.

A reconfigure restarts the helpers, so lookups in flight at that moment fail open; that's harmless once a day. If `squid -k reconfigure` fails, the builder falls back to `systemctl restart squid`; `reload = "restart"` under `[lists]` makes it always restart. Each run also writes what was added to or removed from your allow, block and IP allow files to `/var/log/sentrypi/list-changes.jsonl`.

### Visits by bare IP address

A device that connects to an IP address instead of a name skips every domain list, and Jev has nothing to judge but a number. Normal browsing almost never does this; malware, phishing kits and some apps, games, video calls, smart-home gear and update services do. So SentryPi blocks visits by bare IP address unless the address is on your IP allow list, and starts in log-only mode so that list can be built from what the household really uses before anything breaks.

- **`ip_literal`** matches a request whose host is an IPv4 address (four dotted numbers) or an IPv6 address (it has a colon, which no host name can). Private and loopback addresses are already refused by `private_dst`, and SentryPi's own block page is allowed before this, so only public addresses reach these rules.
- **`my_allow_ip`** is built from `/etc/sentrypi/lists/allow-ip.txt`: single addresses or ranges such as `203.0.113.7`, `198.51.100.0/24` or `2001:db8::/32`, one per line. `http_access allow localnet ip_literal my_allow_ip` comes right after your domain allow list. An allowed address goes straight out, without the helper.
- **The switch** is `bare_ip` under `[lists]` in `/etc/sentrypi/config.toml`, `"log"` (the default) or `"block"`. The list builder turns it into `/etc/squid/sentrypi/bare-ip-block.squid`, the file behind `acl bare_ip_block dst`: `all` (Squid's word for every IPv4 and IPv6 address) when blocking, and only the unused documentation address 192.0.2.255 in log-only mode, so Squid never sees an empty ACL. `http_access deny ip_literal bare_ip_block` comes right after the IP allow rule; `ip_literal` comes first, so a request for a host name never evaluates `bare_ip_block`, and a `dst` match on an address needs no DNS lookup. If the file is missing (the builder hasn't run yet, or the file or the whole `/etc/squid/sentrypi/` folder was deleted), Squid logs `ERROR: Can not open file` and `WARNING: empty ACL`, as it does for the other built lists, and still starts, parses and reconfigures, in log-only mode: the empty ACL matches nothing, so bare-IP visits are let through and logged, and every other rule is unchanged. A deleted `bare-ip-block.squid` in blocking mode therefore means log-only until the builder runs again, which writes it back (the daily timer at the latest); the bare-IP log shows it, with `TCP_MISS` or `TCP_TUNNEL` where `TCP_DENIED` would be. A change takes effect when the builder next runs (`sudo sentrypi-hagezi-normal-updater`, or the daily timer). In log-only mode a bare-IP visit carries on to the helper, and the engine allows it with the tag `ip-literal`, as before.
- **The log.** Every bare-IP visit not on the IP allow list, blocked or not, gets a line in `/var/log/squid/bare-ip/bare-ip.log`: time, device address, method, IP address, port and Squid's result (`TCP_DENIED` when blocked). It has its own folder because the Squid package rotates `/var/log/squid/*.log` daily and keeps two days; SentryPi's logrotate file keeps this one for eight weeks, rotating it weekly with `copytruncate`. `deploy/bare-ip-report.sh` sums it up, rotated copies included: one line per address and port, busiest first, with the last time seen, the devices and the results.
- **Block page.** A blocked plain-HTTP visit is redirected to `/blocked/ip?d=<address>`, which says the site was visited by its address and that unblocking means adding it to the IP allow list. A blocked CONNECT fails like any other (307).
- **The plan:** run in log-only mode for a week, read the report, put on `allow-ip.txt` what should keep working, then set `bare_ip = "block"` and run the builder. The IP allow list covers addresses only, not ports, so allowing an address allows every port Squid allows (80 and 443).

**Which feed.** [HaGeZi's DNS blocklists](https://github.com/hagezi/dns-blocklists) suit this well: they come in a plain "wildcard domains" format that maps directly onto `dstdomain`, in several sizes, at the time of reading:

| HaGeZi list | Entries | Covers |
|---|---|---|
| Light | about 81,000 | Ads, trackers, telemetry, some malware |
| Normal | about 180,000 | Adds phishing, malware, scams and cryptojacking |
| Pro | about 231,000 | Same as Normal, more aggressive; the author's own recommendation |

Start with Normal: it blocks ads and tracking plus known-bad domains, with fewer broken sites than Pro. Switching is one line in the builder's config. The lists are GPL-3.0, which matters if the gateway is ever sold with a list built in; downloading it on the customer's device avoids redistributing it.

**Memory.** Squid holds every entry in memory and searches it quickly, but I couldn't find a published measurement for lists this size. Expect tens of megabytes for 180,000 entries; the test plan measures Squid's memory before and after loading the feed, and Light is the fallback if a 1 GB Pi is tight.

## Helper protocol

The helper is a thin adapter: it turns Squid's line protocol into an HTTP call to the decision engine and always answers, within 1.5 seconds, with either OK (block) or ERR (allow). It holds no policy and no cache of its own.

**What Squid sends and expects**, per Squid's [external_acl_type documentation](https://kinkie.github.io/squid-cfgman.github.io/v7/external_acl_type.html):

```
# Squid -> helper, one line per lookup: channel ID, then the URL-escaped FORMAT values
7 www.example.com
8 ads.tracker.example

# helper -> Squid: same channel ID, a result, optional key=value pairs; any order
8 OK log=jev:block:0.93 message="Ad%20tracker" req_id=3f9a0c1e7b2d4a65
7 ERR log=jev:allow:0.90 req_id=0d4c8e2f9a1b3c57
```

| Result | Meaning to Squid | When the helper sends it |
|---|---|---|
| OK | `ai_blocked` matches, so the request is denied | The decision engine said block |
| ERR | `ai_blocked` doesn't match, so the request is allowed | The engine said allow, or anything went wrong (timeout, service down, bad reply) |
| BH | Helper failure | Never. Squid 4 and 5 retry BH answers, and older releases could crash after too many retries, so failure is reported as ERR plus a `log=failopen:...` tag instead |

`log=` ends up in the access log as `%ea`; `message=` is available to error pages as `%o`; `req_id=` is stored as a transaction annotation and logged with `%note{req_id}`. Values must be URL-escaped or quoted.

**Helper behaviour**

1. Read a line from stdin, split it into channel ID and domain, URL-unescape the domain.
2. Start an asyncio task for that line, so answers can go back out of order.
3. Make a new request ID, then call `GET http://127.0.0.1:8080/v1/decide?domain=<domain>` with it in `X-Request-ID` and a 1.5 second deadline.
4. Write `<id> OK ... req_id=<request ID>` or `<id> ERR ... req_id=<request ID>` through a single writer and flush after every line.
5. On timeout, connection refused or a malformed reply, write `<id> ERR log=failopen:<reason> req_id=<request ID>`.
6. On stdin EOF, exit; Squid restarts helpers itself.

**Request IDs.** Each lookup gets 16 random hex characters. The helper sends the ID to the engine as `X-Request-ID`, puts it on its own log line (the lookup line at `DEBUG`, fail-opens at `WARNING`), and returns it to Squid as `req_id=` on every OK and ERR, fail-open ones too. The ID only ever travels back to Squid, never into the external ACL's input: Squid keys its helper cache on that input, so a per-request value there would make every request a cache miss. Squid caches the kv-pairs with the answer, so a request answered from Squid's cache logs the ID of the lookup that made the decision.

**Logs.** The helper writes JSON lines to stderr, which Squid puts in `cache.log`. A successful lookup is a `DEBUG` line (`req_id`, `domain`, `verdict`, `tag`, `source`, `cached`, HTTP `status` and `latency_ms`), so at the default `INFO` level it isn't written; a fail-open is a `WARNING` line (`event: failopen`, its `reason` and `req_id`), which always is. `--log-level debug` on the helper command in `squid.conf`, followed by `squid -k reconfigure`, turns the lookup lines on. Stdout carries protocol lines only.

Squid passes only the domain (`%>rd`), not the client address. Adding `%>a` would let the engine decide per device, but it also makes Squid cache per device, so it waits for phase two.

**Sketch in Python**

```python
"""Squid external ACL helper: OK = block, ERR = allow. Never answers BH."""
import asyncio, sys, urllib.parse
import aiohttp

def reply(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()

async def answer(session, service, chan, raw):
    try:
        domain = urllib.parse.unquote(raw)
        async with session.get(f"{service}/v1/decide", params={"domain": domain}) as r:
            d = await r.json()
        if d["verdict"] == "block":
            reply(f'{chan} OK log={d["tag"]} message={urllib.parse.quote(d["reason"])}')
        else:
            reply(f'{chan} ERR log={d["tag"]}')
    except Exception as e:              # timeout, refused, bad reply: fail open
        reply(f"{chan} ERR log=failopen:{type(e).__name__}")

async def main(service: str) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    timeout = aiohttp.ClientTimeout(total=1.5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        tasks = set()
        while line := await reader.readline():   # empty at EOF: Squid closed us
            chan, _, raw = line.decode().strip().partition(" ")
            t = asyncio.create_task(answer(session, service, chan, raw))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
```

## Decision engine

The decision engine, `sentrypi-decision-engine serve`, is one Python 3.14 program on the Pi that answers "allow or block this domain?" for every domain Squid's lists don't cover: from its cache, then Jev, and answers allow whenever Jev can't reply in time. Every enforcer (Squid now, DNS or WireGuard later) calls the same API, so the cache and the logs are shared.

### Language and libraries: Python 3.14

The decision engine, the helper and the list builder are all Python 3.14. The work is waiting on the network, not computing, so one asyncio event loop handles every helper request and every in-flight Jev call, and the Pi's CPU is never the limit at home traffic levels. The standard build is the right one; the free-threaded build adds nothing when everything runs on one event loop.

| Package | Used for | Why this one |
|---|---|---|
| aiohttp | The decision engine's HTTP server | It's built on asyncio, and it ships prebuilt wheels for Python 3.14 on 64-bit Arm, so nothing compiles on the Pi |
| typesafe-sdk | Jev calls, to any provider | TypeSafe's own client, so the provider is one setting. It's pure Python, and its one compiled dependency, pydantic-core, has Python 3.14 wheels for 64-bit Arm. It brings pydantic and its own HTTP library, an estimated 10 to 20 MB more for the engine |
| dnspython | CNAME chain, A, AAAA and NS records for the Jev facts | Async DNS queries; the standard library can't read CNAME or NS records |
| publicsuffixlist | Registrable domain (eTLD+1) | Bundles the public suffix list, so nothing is fetched at startup |
| idna | Punycode | Follows the current IDNA rules; Python's built-in codec implements the older 2003 rules |
| click | Every command's options and help text | Commands document themselves; it's small and pure Python, so the Squid helper can load it quickly |
| structlog | JSON logs from the engine and the helper, standard `logging` records included | Request IDs bound once per request with context variables. Pure Python with no dependencies; it adds about 10 ms to helper startup |
| Standard library | The Squid helper's HTTP client (asyncio streams), cache (`OrderedDict`), cache file (`sqlite3`), config (`tomllib`), decision log (`json`) | No further dependencies |

Starlette with uvicorn and httpx would also work, but that's three packages and more memory for the same job.

**Memory.** These are estimates I couldn't confirm against a published Pi measurement: about 30 to 50 MB for the engine, roughly twice what Go would use, and less for each helper process, which loads only the standard library, click and structlog. With two helpers that's under 100 MB, which a 1 GB Pi handles beside Squid. The test plan measures the real figure, and the helper can drop to one process (`children-max=1`) if memory is tight.

**Latency.** A cache hit through the localhost hop takes a few milliseconds in Python rather than well under one, which is invisible next to page loads; Squid's own cache answers repeat visits without asking at all. The 800 ms Jev budget and the helper's 1.5 second deadline stay the same. A Python helper takes a moment to start, which is why it imports so little, and Squid restarts helpers at each daily list reload, so a handful of lookups wait that long once a day.

### How a domain is decided

1. **Normalise:** lowercase, strip the port and trailing dot, convert to punycode, and work out the registrable domain (eTLD+1) from the public suffix list. A bare IP address is allowed with the tag `ip-literal` without asking Jev; it only gets this far in log-only mode or from an enforcer without Squid's rules, because Squid handles bare-IP visits itself (see "Visits by bare IP address").
2. **Lists:** Squid enforces your allow list, your blocklist and the ad and tracker feed before it asks the helper, so in phase one the engine never sees a listed domain. It loads the same built files only for enforcers that have no lists of their own, such as a DNS enforcer in phase two. Entries match the domain and all its subdomains, so `example.com` covers `cdn.example.com`. Lists never call Jev.
3. **Cache:** an in-memory LRU keyed by full host name. A hit answers in microseconds.
4. **Jev:** on a miss, one call per domain; concurrent requests for the same domain wait on the same asyncio task instead of each calling Jev. The answer gets an 800 ms budget.
5. **Fail open:** on timeout, error or an unreadable answer, reply allow with tag `failopen:<reason>`, cache that for 30 seconds only, and let the Jev call carry on for up to 3 seconds, so a late answer still reaches the cache for the next visit.
6. **Circuit breaker:** after 5 failures in a row, skip Jev for 60 seconds and fail open at once, so pages don't each wait 800 ms while Jev is down.

### API

| Endpoint | Who calls it | What it does |
|---|---|---|
| `GET /v1/decide?domain=…` | Helper (loopback only) | Returns the decision as JSON, example below |
| `GET /blocked/list?d=…`, `GET /blocked/ai?d=…` and `GET /blocked/ip?d=…` | Browsers on the LAN, via Squid's redirect | A plain block page with the domain, the reason and how to ask for it to be unblocked; it has no unblock button |
| `POST /v1/forget?domain=…` | You, on the Pi (loopback only) | Clears the cached decision for a domain, so Jev is asked again |
| `GET /healthz` | systemd, monitoring | Says whether the engine is up and whether the circuit breaker is open |
| `GET /metrics` | Prometheus, or curl | Decisions by source, cache hit rate, Jev latency, fail-open count |

The engine listens on 127.0.0.1:8080 for `/v1/*` and on the Pi's LAN address only for `/blocked/*`. The API address, `[listen] api`, is checked when the config loads: it must be a loopback address (127.0.0.0/8 or ::1), or `localhost` if every address that name resolves to is loopback. Anything else, including 0.0.0.0, :: and LAN addresses, is a config error and the engine refuses to start, so the API can only ever be reached from the Pi itself. The block page address, `[listen] block_page`, isn't checked this way, because it must stay reachable from the LAN.

```json
{
  "domain": "ads.tracker.example",
  "verdict": "block",
  "source": "jev",
  "reason": "Ad tracker",
  "tag": "jev:block:0.93",
  "ttl_seconds": 604800,
  "rule": "category",
  "cached": false,
  "req_id": "3f9a0c1e7b2d4a65"
}
```

Every API request has a request ID: the caller's `X-Request-ID` if it is 1 to 64 characters of `A-Z a-z 0-9 . _ -`, otherwise a new one, so a bad header can't reach the logs. The engine returns it as `X-Request-ID`, adds `req_id` to the `/v1/decide` JSON, and binds it to every log line written while the request runs. A Jev call carries the ID of the request that started it, even when its answer arrives after that request has failed open. The engine writes one JSON line per decision to stderr (the systemd journal): `req_id`, `domain`, `verdict`, `source`, `tag`, `cached`, `rule`, `status` and `latency_ms`, at warning level when it failed open.

### Cache and TTLs

| Outcome | TTL | Why |
|---|---|---|
| List match | Not cached | Lists are already instant |
| Jev allow, confident | 24 hours | Most traffic is to a few hundred domains that rarely change |
| Jev block, confident | 7 days | A bad domain rarely turns good, and a long TTL keeps Jev calls down |
| Jev uncertain | 1 hour | Allowed for now, logged for review, asked again soon |
| Fail open | 30 seconds | Short, so a real answer replaces it quickly |

The cache holds up to 50,000 entries in memory (a few megabytes) and is saved to a small file every 10 minutes and at shutdown, so a restart doesn't re-ask Jev about everything. Writing rarely spares the SD card.

### Jev request

Phase one sends Jev only what's free to know without decrypting anything: the host name, its registrable domain and TLD, lexical signals worked out from the name, and DNS records the engine looks up itself. The household's policy goes into the instructions, so it can be changed in config without new code.

**Lexical signals** (`lexical`) are numbers a language model can't reliably count or compute from the name itself, worked out locally in microseconds. "Domain" here is the label the owner registered (`paypa1-account` in `login-secure.paypa1-account.com`, `my-blog` in `my-blog.github.io`); punycode labels are measured in their Unicode form.

| Key | Type | Meaning |
|---|---|---|
| `punycode` | bool | Any label starts with `xn--`: an international name, a common look-alike trick |
| `subdomain_depth` | int | Labels left of the registrable domain: 1 for `www.example.co.uk` |
| `host_length` | int | Characters in the host name; long names are typical of phishing |
| `domain_entropy` | float, 2 places | Shannon entropy of the domain in bits per character; random-looking (DGA) names score high |
| `max_label_entropy` | float, 2 places | The highest entropy of any label left of the public suffix, which catches random subdomains under an ordinary domain |
| `domain_digit_ratio` | float, 2 places | Share of the domain's characters that are digits (`paypa1`) |
| `domain_hyphens` | int | Hyphens in the domain (`secure-login-verify`) |

**DNS records** come from lookups that run at the same time, all within `[facts] dns_timeout` (0.3 s) of the moment they start, inside the 0.8 s budget. Each lookup gives up on its own at that deadline, so a slow or failing one leaves an empty list and never costs the others their answers or fails the request. A lookup that times out, whether at that deadline or at dnspython's own lifetime, logs a `dns lookup timed out` warning with the queried `domain`, `rdtype` and `timeout`; ordinary misses (NXDOMAIN, no answer, no name servers) log nothing, and any other error logs `dns lookup failed` at debug:

- `cname_chain`: the host's CNAME chain, up to 8 hops; a chain cut short by the deadline keeps the hops found.
- `a_records` and `aaaa_records`: the host's addresses (following any CNAME), public addresses only, because a private one could be a device on the LAN and Squid refuses private destinations anyway.
- `ns_records`: the name servers of the registrable domain, where the zone's NS records normally live; a host like `www.example.com` usually has none of its own. SentryPi deliberately doesn't look up NS for a delegated subdomain, one served by its own name servers.

Lists are lower-case, without trailing dots, de-duplicated, sorted (addresses numerically) and capped at 4 entries, so an answer is deterministic and small. `cname_lookup = false` turns off every lookup and leaves `cname_chain` empty; `dns_records = false` keeps the CNAME chain and drops the three record lists from the facts, rather than sending empty lists Jev might read as a dead domain.

Three questions are asked in one call:

- **category** (`choice`): what kind of site this is.
- **risk** (`score`): how likely it is to be malicious, from 0 (well-known and benign) to 3 (likely malware or phishing).
- **block** (`noul`): whether this household's policy says to block it.

This is TypeSafe's request shape, which every provider in the Jev provider setting below accepts at `<base URL>/v1/systemone`. The engine sends it through TypeSafe's Python SDK; the model shown is OpenRouter's name for Jev.

```json
{
  "model": "typesafe/jev-1.14",
  "state": {
    "host": "login-secure.paypa1-account.com",
    "registrable_domain": "paypa1-account.com",
    "tld": "com",
    "lexical": {
      "punycode": false,
      "subdomain_depth": 1,
      "host_length": 31,
      "domain_entropy": 3.18,
      "max_label_entropy": 3.42,
      "domain_digit_ratio": 0.07,
      "domain_hyphens": 1
    },
    "cname_chain": ["paypa1-account.com"],
    "a_records": ["93.184.215.14"],
    "aaaa_records": [],
    "ns_records": ["ns1.cheap-dns.example", "ns2.cheap-dns.example"],
    "household_policy": "Family home with children. Block malware, phishing, ads and tracking, adult and gambling sites. Never block operating system updates, app stores, CDNs, login providers or APIs that apps depend on."
  },
  "questions": {
    "category": {
      "type": "choice",
      "instructions": "What kind of service is this host most likely part of?",
      "criteria": {
        "general": "Ordinary websites: news, shopping, social, education, work",
        "infrastructure": "CDNs, OS and app updates, APIs, login and identity providers, time and certificate services",
        "ads_tracking": "Advertising, analytics and tracking",
        "malware_phishing": "Malware delivery, phishing, scams, look-alike domains",
        "adult": "Sexual or explicit content",
        "gambling": "Betting and casino sites"
      }
    },
    "risk": {
      "type": "score",
      "instructions": "How likely is this host to be malicious?",
      "criteria": [
        "Well-known, reputable service",
        "Unknown but nothing suspicious",
        "Suspicious: look-alike spelling, throwaway TLD or random-looking labels",
        "Very likely malware, phishing or a scam"
      ]
    },
    "block": {
      "type": "noul",
      "instructions": "Should this household's network block this host under its policy?",
      "criteria": {
        "true": "The host falls in a category the policy blocks, or is likely malicious",
        "false": "The host is allowed by the policy, or blocking it would break apps or updates"
      }
    }
  }
}
```

The SDK returns typed answers, `response.choices["category"]`, `response.scores["risk"]` and `response.nouls["block"]`, each with a probability for every option or level, plus the model that answered and token `usage`. The thresholds below read those probabilities.

At about 400 input tokens a call and TypeSafe's $0.042 per million input tokens, 10,000 new domains a month would cost about 17 cents. OpenRouter's guide doesn't give its Jev price, but each answer reports its cost, so the decision log will show the real figure.

### Thresholds

Start strict about blocking, because a wrongly blocked update or login domain breaks apps in ways that are hard to trace at home.

| Rule | Result |
|---|---|
| P(infrastructure) ≥ 0.5 and P(risk 3) < 0.9 | Allow, whatever else Jev says |
| P(risk 3) ≥ 0.7 | Block |
| P(category in a blocked category) ≥ 0.8 | Block |
| block noul ≥ 0.85 | Block |
| block noul between 0.5 and 0.85 | Allow, tag `jev:uncertain`, cache 1 hour |
| Anything else | Allow |

The blocked categories are malware_phishing, ads_tracking, adult and gambling. They, the thresholds and the TTLs live in `/etc/sentrypi/config.toml`, with a `policy_version` number written into every log line, so later analysis knows which rules made each decision.

```python
async def decide(self, host: str) -> Decision:
    try:
        h = normalise(host)
    except ValueError:
        return allow("failopen:badhost", ttl=30)
    if d := self.lists.match(h):        # enforcers without their own lists
        return d
    if d := self.cache.get(h):
        return d
    if self.breaker.is_open():
        return allow("failopen:breaker", ttl=30)
    task = self.inflight.get(h)
    if task is None:                    # one Jev call per domain at a time
        task = asyncio.create_task(self.ask_and_store(h))
        self.inflight[h] = task
        task.add_done_callback(lambda _: self.inflight.pop(h, None))
    try:
        async with asyncio.timeout(0.8):
            return await asyncio.shield(task)  # a late answer still lands in the cache
    except TimeoutError:
        return allow("failopen:timeout", ttl=30)
    except Exception as e:
        return allow(f"failopen:{type(e).__name__}", ttl=30)

async def ask_and_store(self, h: str) -> Decision:
    try:
        async with asyncio.timeout(3):
            answer = await self.jev.ask(self.facts(h))  # category, risk, block
    except Exception:
        self.breaker.fail()
        raise
    self.breaker.ok()
    d = self.policy.apply(answer)       # thresholds table
    self.cache.put(h, d)
    self.log.decision(h, answer, d)
    return d
```

### Jev provider setting

The engine calls Jev through TypeSafe's own Python SDK (`typesafe-sdk`), whose client takes a base URL. Vercel's AI Gateway and OpenRouter both accept TypeSafe's request at their own address, so changing provider means changing `config.toml` and the API key, with no code change.

| Provider | Base URL | Model | Key variable | Notes |
|---|---|---|---|---|
| OpenRouter (default) | `https://openrouter.ai/api` | `typesafe/jev-1.14` | `OPENROUTER_API_KEY` | Your existing account. Billed per input token, output free, and each answer reports its cost. Base URL from OpenRouter's guide for the TypeSafe SDK. Listing models through the SDK doesn't work here, so the model name comes from OpenRouter's site |
| Vercel AI Gateway | `https://ai-gateway.vercel.sh/typesafe` | `typesafe-ai/jev` | `AI_GATEWAY_API_KEY` | No markup on TypeSafe's price. The free monthly credit covers only some models and is rate limited, so whether Jev is included needs checking |
| TypeSafe direct | the SDK's default | from TypeSafe's model list | `TYPESAFE_API_KEY` | Same price as Vercel; new sign-ups were reported paused |

```toml
# /etc/sentrypi/config.toml (Jev part)
[jev]
# openrouter, vercel or typesafe
provider = "openrouter"
# seconds per call; the 0.8 s answer budget is separate
timeout = 3.0

[jev.vercel]
base_url = "https://ai-gateway.vercel.sh/typesafe"
model = "typesafe-ai/jev"
key_env = "AI_GATEWAY_API_KEY"

[jev.openrouter]
base_url = "https://openrouter.ai/api"
model = "typesafe/jev-1.14"
key_env = "OPENROUTER_API_KEY"

[jev.typesafe]
# empty: the SDK's own default
base_url = ""
# fill in from client.models.list() before first use
model = ""
key_env = "TYPESAFE_API_KEY"
```

```python
import os
from typesafe_sdk import AsyncTypeSafeClient, RetryPolicy

def make_jev_client(cfg: dict) -> AsyncTypeSafeClient:
    p = cfg["jev"][cfg["jev"]["provider"]]
    return AsyncTypeSafeClient(
        api_key=os.environ[p["key_env"]],
        base_url=p["base_url"] or None,
        model=p["model"] or None,
        timeout=cfg["jev"]["timeout"],
        retry=RetryPolicy(max_retries=0),  # the engine has its own budget and breaker
    )

# in JevClient.ask(): await client.system_one(state=facts, questions=QUESTIONS)
```

To switch, change `provider`, put that provider's key in `/etc/sentrypi/secrets.env` and run `sudo systemctl restart sentrypi-decision-engine`. The saved cache survives the restart, so domains already decided aren't asked again. Every decision log line records the provider and the model that answered, so providers can be compared later. Retries are off because a retry would land after the 0.8 second budget; the circuit breaker covers a provider that is down.

The client settings were checked against TypeSafe's reference for the synchronous client, and the async client's against the `typesafe-sdk` 0.7.6 source: it takes the same `api_key`, `base_url`, `model`, `timeout` and `retry` settings. OpenRouter's base URL comes from its own guide for the TypeSafe SDK. Cloudflare Workers AI wraps the request in its own shape, so it would need a small adapter of its own and isn't in the setting.

### Decision/SystemOne models (planned)

Jev is one **decision/SystemOne model**: a model that answers a fixed set of questions about some facts with a probability for every option, rather than writing free text. Other such models exist, and SentryPi will later let you choose which one decides through config, the way you choose Jev's provider today. This is a planned direction, not built yet; phase one ships Jev only.

On the name: the industry has largely settled on "decision models", while TypeSafe, which pioneered them, prefers "SystemOne models". This doc says "decision/SystemOne models" to cover both.

**The seam that exists today.** The engine already reaches Jev through config and one small interface:

- `make_jev()` in `jev.py` builds the client from the `[jev]` table: `provider` picks a `[jev.<name>]` table with its base URL, model and key variable. The end-to-end test's mock Jev (`e2e/mock_jev.py`) is just another table, `[jev.mock]`, so no code knows it's a test.
- The decider depends only on the `Jev` protocol in `jev.py` (`ask(facts)` returning a `JevAnswer`, and `aclose()`), not on `typesafe-sdk` or any provider. The SDK and its response types stay inside `jev.py`, and `to_answer()` turns a response into a `JevAnswer`, the plain shape the thresholds read.
- The cache, budget, circuit breaker, fail-open rules and the API around the model don't care which model answered.

**How another model would slot in.** A new model is a new class behind that same protocol, plus a config setting that picks it, with the model's own provider tables beside Jev's. Its client turns its answers into the shape the thresholds read, so the decider, the cache, the API and the enforcers stay unchanged. Some names still say Jev (the `[jev]` table, the `Jev` protocol, `JevAnswer`, the `jev:` log tags), and choosing a model may mean giving them neutral names; that, the config shape and how thresholds differ per model are decided when this is built.

### Packaging and deployment on the Pi

Raspberry Pi OS ships an older Python (3.11 on Bookworm, 3.13 on Trixie), and the system Python should stay untouched. uv installs a standalone Python 3.14 and the locked dependencies into `/opt/sentrypi`. This needs the 64-bit edition of Raspberry Pi OS.

### Code layout

The repo is a uv workspace: each folder under `src/` is its own Python project, with its own `pyproject.toml`, dependencies and command. The code sits directly in each folder, and setuptools installs it under the project's import name, such as `sentrypi_common`, leaving the tests out. One `uv.lock` pins them all, and on the Pi uv installs them into one `.venv`.

| Folder | Project and command | What it is | Depends on |
|---|---|---|---|
| `src/common` | `sentrypi-common` (no command) | The config file and host name cleaning | idna, publicsuffixlist |
| `src/decision-engine` | `sentrypi-decision-engine` | The decision engine: domain in, verdict out | sentrypi-common, aiohttp, click, dnspython, structlog, typesafe-sdk |
| `src/enforcers/squid` | `sentrypi-squid-enforcer` | The Squid external ACL helper | click, structlog |
| `src/jobs/hagezi-normal-updater` | `sentrypi-hagezi-normal-updater` | The daily list builder for Squid | sentrypi-common, click |

The decision engine and the enforcers never import each other; they meet only over the HTTP API, so a new enforcer (DNS, WireGuard) is a new folder under `src/enforcers/` that leaves the engine untouched. Projects import shared code only as the installed `sentrypi-common` package they declare, never by file path. A new scheduled job gets its own folder under `src/jobs/`.

```bash
# one-time setup, after installing uv and copying the project to /opt/sentrypi
sudo useradd --system --home /opt/sentrypi --shell /usr/sbin/nologin sentrypi
# Python goes in /opt/sentrypi/python: shared, not in a home directory
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv python install 3.14
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv sync --project /opt/sentrypi --frozen --no-dev --all-packages --python 3.14
for cmd in sentrypi-decision-engine sentrypi-squid-enforcer sentrypi-hagezi-normal-updater; do
  sudo ln -sf /opt/sentrypi/.venv/bin/$cmd /usr/local/bin/$cmd
done
```

The full install, from a fresh Pi to a working proxy, is in the README; the files it copies are in `deploy/`.

Squid starts the helper itself as its own user (`proxy` on Debian), so `/opt/sentrypi` must be readable by everyone. The helper needs no secrets: only the decision engine talks to Jev.

```ini
# /etc/systemd/system/sentrypi-decision-engine.service
[Unit]
Description=SentryPi decision engine
After=network-online.target
Wants=network-online.target

[Service]
User=sentrypi
ExecStart=/opt/sentrypi/.venv/bin/sentrypi-decision-engine serve --config /etc/sentrypi/config.toml
# the chosen provider's API key, mode 600
EnvironmentFile=/etc/sentrypi/secrets.env
Restart=always
RestartSec=2
MemoryMax=200M
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
# /var/lib/sentrypi: saved cache
StateDirectory=sentrypi
# /var/log/sentrypi: decisions.jsonl
LogsDirectory=sentrypi

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/sentrypi-hagezi-normal-updater.service
[Service]
Type=oneshot
# runs as root: it reloads Squid
ExecStart=/opt/sentrypi/.venv/bin/sentrypi-hagezi-normal-updater --config /etc/sentrypi/config.toml

# /etc/systemd/system/sentrypi-hagezi-normal-updater.timer
[Timer]
OnCalendar=*-*-* 04:00
RandomizedDelaySec=30m
Persistent=true

[Install]
WantedBy=timers.target
```

Upgrading is `uv sync --frozen --all-packages` against a new `uv.lock`, then `systemctl restart sentrypi-decision-engine` and `squid -k reconfigure` so the helpers pick up the new code.

### What to log

Five logs, all kept on the Pi only. A request ID ties the first four together: the last field of an access.log line is the `req_id` on the helper's, the engine's and the decision log's lines for the same lookup, so any request can be followed from Squid to the decision (and the Jev call) that allowed or blocked it.

- **Squid's access log:** one line per request, with the decision tag and the request ID. This gives volume per domain and per device.
- **Helper log** (Squid's `cache.log`): a `WARNING` JSON line per fail-open, with its reason, and at `--log-level debug` a `DEBUG` JSON line per successful lookup, with the verdict, tag and latency. Every successful lookup is still in the decision log, under the same request ID.
- **Engine log** (the systemd journal, `journalctl -u sentrypi-decision-engine`): one JSON line per decision, with the verdict, source, tag, whether it was cached and the latency, plus one `jev` line per Jev answer, with the provider, model, verdict, rule, tag, latency, tokens, cost and whether the answer was late, and startup, cache saves and Jev failures (with their latency and whether they came after the budget). Every line has an ISO 8601 UTC timestamp, level and logger name. Neither log holds URLs, paths, device addresses or keys: the helper and the engine only see domains.
- **Bare-IP log** (`/var/log/squid/bare-ip/bare-ip.log`): one line per visit by a bare IP address that isn't on the IP allow list, kept eight weeks, to build that list (see "Visits by bare IP address").
- **Decision log** (`/var/log/sentrypi/decisions.jsonl`): one line per decision actually made, not per request. Each line holds the time, the request ID of the request that asked, host, the facts sent to Jev, the full probabilities Jev returned, the model version, latency, tokens, the cost the provider reported (`null` when it reports none), whether the answer arrived after the 0.8 s budget (`late`), the verdict, which rule fired and the policy version.

The decision log is the training set and the blog's data: it shows how often Jev was used, how sure it was, how fast it answered and where it disagreed with you once you start overriding it. The list builder logs every change to your allow and block files, and each one is a label against Jev's earlier answer for that domain. Keep 30 days with logrotate, and write logs to a USB drive if the SD card is the only disk.

## Testing with curl and Chrome

The test plan proves three things in order: Squid's rules work, the AI decision reaches Squid, and the gateway fails open. The curl commands find the Pi as `sentrypi.local`; use its reserved address on a laptop that can't look up `.local` names.

**1. Config and helper on their own**

```bash
sudo squid -k parse                       # config syntax
printf '0 example.com\n1 known-bad.example\n' | \
  /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080
# expect: "0 ERR log=... req_id=..." and "1 OK log=... req_id=..." in either order
```

**2. Squid rules with curl from a laptop on the LAN**

| Command | Expected result |
|---|---|
| `curl -x http://sentrypi.local:3128 -sI https://example.com` | 200, through a CONNECT tunnel |
| `curl -x http://sentrypi.local:3128 -sI http://example.com` | 200 |
| `curl -x http://sentrypi.local:3128 -sI https://example.com:8443` | 403: CONNECT only to 443 |
| `curl -x http://sentrypi.local:3128 -sI http://192.168.4.1/` | 403: private address |
| `curl -x http://sentrypi.local:3128 -sI https://<a domain on your block list>` | curl reports the CONNECT tunnel failed: Squid answers 307, because `deny_info` turns the denial into a redirect |
| `curl -x http://sentrypi.local:3128 -sI http://<a domain on your block list>` | 302 to `http://192.168.4.2:8080/blocked/list?d=...` (the Pi's reserved address, from squid.conf) |

After each, `tail /var/log/squid/access.log` should show the domain and the tag. For the CONNECT lines, check that the logged domain is the bare host, which confirms `%>rd` on this Squid version.

**Blocklist checks**

- `curl -x http://sentrypi.local:3128 -sI https://doubleclick.net` and `https://ad.doubleclick.net` both fail once the feed is loaded (Squid answers the CONNECT with 307), which confirms the leading-dot subdomain match for CONNECT. The log tag is empty, because no helper was asked.
- Add a feed domain to `allow.txt`, run `sudo sentrypi-hagezi-normal-updater`, and the same curl succeeds.
- Put both `example.com` and `ads.example.com` in `block.txt` and run the builder: Squid must still start, which proves the builder removes overlaps.
- Feed the builder a tiny or corrupt download: it must keep the previous list and leave Squid running.
- Note Squid's memory with `ps -o rss -C squid` before and after loading the feed, to see what the list really costs on the Pi.

**Bare IP address checks** (use any public address, such as one from `dig +short example.com`)

- In log-only mode (the default), `curl -x http://sentrypi.local:3128 -sI http://<address>/` gets the site's answer, and `sudo tail /var/log/squid/bare-ip/bare-ip.log` shows the visit with your laptop's address. `/opt/sentrypi/deploy/bare-ip-report.sh` lists it.
- Set `bare_ip = "block"`, run the builder: the same curl gets a 302 to `/blocked/ip?d=<address>`, and `https://<address>/` fails with 307. A host name that resolves to that address still works.
- Put the address on `allow-ip.txt`, run the builder: both work again and the bare-IP log gets no new line. Take it out and set `bare_ip` back afterwards.

**3. Fail open**

- **Service down:** `sudo systemctl stop sentrypi-decision-engine`, then curl a domain not seen before. Expect 200 and a log tag `failopen:refused`.
- **Jev slow:** point the active provider's base_url in config at an address that never answers. Expect pages to load about 0.8 seconds late with `failopen:timeout`, then without delay once the circuit breaker opens after five failures.
- **Queue overflow:** on a test config set `children-max=1 concurrency=1 queue-size=1`, use the helper's `--test-delay 2` flag, which sleeps 2 seconds before each answer, and fire 20 curls at new domains in parallel. Every one should succeed. If any get 403, Squid treats an overflowing queue as a deny on this version, and the AI rule needs restructuring before going live.

**4. Chrome**

Use a separate profile so normal browsing is untouched:

```bash
google-chrome --user-data-dir=/tmp/sentrypi-test --proxy-server="http://sentrypi.local:3128"
```

On a Mac, the same flags work with `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`. Browse normally for a day and watch the decision log. A blocked HTTPS site shows ERR_TUNNEL_CONNECTION_FAILED; a blocked HTTP site shows SentryPi's block page.

**5. Resource use**

After a day of traffic, check `systemctl status squid sentrypi-decision-engine` and `squidclient mgr:info`. One reported Squid 4 setup with caching off used about 11 MB after boot and 23 MB after an hour, so expect tens of megabytes.

### Automated end-to-end test

Most of the plan above also runs on every pull request, in the `e2e-tests` job, and anyone can run it on a throwaway Ubuntu or Debian machine with `sudo e2e/setup.sh`, `uv sync` and `e2e/run.sh`. It needs no Pi, no internet and no API key, and each check is one curl through the proxy or one look at what Squid or the engine recorded.

- **Squid** is the distribution's Squid 6, run unprivileged with `deploy/squid/squid.conf` itself. The script moves its file paths into a temporary folder and adds five lines at the end: a PID file, a hosts file that points every test domain at the mock websites, `dns_nameservers 127.0.0.1` so no lookup leaves the machine, `netdb_filename none`, and `cache_effective_user` only when run as root. The LAN range, access rules, helper settings, block page addresses and log format are the deployed ones; the script stops if the deployed file gains a path it doesn't move. The helper's path points at a two-line recorder that copies what Squid sends the helper to `helper-stdin.log` and passes it on unchanged, so the test can check exactly what the helper is asked.
- **Addresses:** `e2e/setup.sh` puts 192.168.4.2 (the Pi), 192.168.4.20 (a device) and 198.18.0.10 (the mock websites, a benchmarking range that isn't private) on the loopback interface, so the deployed addresses work unchanged. The mock websites answer plain HTTP on ports 80 and 443; CONNECT tests use `curl --proxytunnel` with an `http://` URL on port 443.
- **Jev** is `e2e/mock_jev.py`, a small server that answers TypeSafe's `POST /v1/systemone` like OpenRouter, chosen by the host's first label (`ads.*` blocked, `cdn.*` infrastructure, `slow.*` answers after 1.5 s, `hang.*` never in time, `error.*` fails). The engine reaches it through an ordinary `[jev.mock]` provider table, so no code knows it's a test. It also saves every request it gets, so the test can check what Jev was sent.
- **DNS:** the main engine runs with `cname_lookup = false`. A last phase starts a second engine with DNS on, inside a private mount namespace (`sudo unshare -m`) whose `/etc/resolv.conf` points at `e2e/mock_dns.py` on 127.53.0.1:53. That server answers a tiny fixed zone with public addresses (the engine keeps only those), returns NXDOMAIN for other names and never answers `dnsdrop.e2e.test`, so the real timeout path runs; it never forwards a query. The machine's own `/etc/resolv.conf` is untouched. Without root or passwordless sudo the phase is skipped and says so.
- **Lists** are built by the real `sentrypi-hagezi-normal-updater --offline` from small allow, block and feed files, and one test edits `allow.txt` and runs it again, so `squid -k parse` and `squid -k reconfigure` run for real.

It checks: refusing clients outside the LAN, CONNECT to ports other than 443 and private addresses; allowed sites over HTTP and CONNECT; the allow list beating the blocklist and Jev, subdomain matches, overlap removal, and that listed domains reach neither the helper nor Jev; visits by bare IP address in log-only mode (let through and logged with device, address and port, and summed up by the report script), in blocking mode (the IP block page over HTTP, 307 over CONNECT, a host name at the same address unaffected) and on the IP allow list (let through without the helper or a log line); Squid starting before the list builder has ever run, and parsing and reloading after `bare-ip-block.squid` or the whole `sentrypi` folder is deleted while blocking: log-only mode, every other rule unchanged, and the next build blocking again; Jev's blocks and allows reaching Squid with their log tags and the block page reasons; the request ID in Squid's log matching the helper's, the engine's and the decision log's lines, staying the same on visits answered from Squid's cache, and appearing on fail-open replies; plain-HTTP URLs with a path or a query string being blocked by the lists and Jev like the bare host, with only the host name reaching the helper and Jev and the query string appearing nowhere but at the website; the engine's cache; failing open on a slow Jev, a silent Jev and a stopped engine; the late answer reaching the cache; Jev's telemetry (latency, verdict, rule, model, tokens, cost and `late`) in the engine log and the decision log, including a late answer and a timed-out call logged as late under the request that asked; the circuit breaker opening after five errors; the lexical signals in the decision log and what Jev was sent; and, with DNS on, the A, AAAA, NS and CNAME facts (private addresses dropped), a name that doesn't exist, and unanswered lookups still decided by Jev within the budget, with a `dns lookup timed out` warning per lookup under the request's ID. It doesn't cover HTTPS to real sites, the queue overflow check, Chrome, memory, or anything specific to the Pi.

Two things it found about the deployed config:

- A blocked CONNECT gets 307, not 403, because `deny_info` turns the denial into a redirect. The request still fails as it should; the expected results above now say 307.
- A device whose proxy setting sends everything through Squid got Squid's own error page instead of the block page, because `http_access deny !Safe_ports` came before the block page rule. The rule now comes first (see "Block page before the port rule" above), and the test checks the block page through the proxy, and that the Pi's other ports, a CONNECT to 8080 and clients outside the LAN are still refused.

## Risks and decisions

| Risk | Effect | What the design does |
|---|---|---|
| Jev is down, slow or rate-limited | No AI decisions | Fail open within 0.8 s, circuit breaker after 5 failures, lists still apply, long cache TTLs cover most traffic |
| Jev blocks something important (an update server, a login provider) | Apps break in ways that are hard to trace | Infrastructure rule overrides blocks, strict thresholds, one-line allow-list fix, every block logged with its reason |
| Sending browsing history to a cloud service | Every new host name the household visits leaves the house | Only the host name, signals worked out from it and its public DNS records are sent, never URLs, paths or device addresses; each domain is sent once per cache period. Each provider's data retention terms are worth checking before go-live; Vercel offers zero data retention only with purchased credits or a paid plan |
| Domain-only decisions are coarse | Can't block one page on a big site, can't see inside HTTPS | Accepted for phase one; a deliberate trade for not decrypting |
| Blocking visits by bare IP address breaks something | An app, game, video call or smart-home device that connects to a raw address stops working | Log-only mode first: a week of the bare-IP log shows what connects by address, and `allow-ip.txt` covers it before blocking is switched on; each block is in the log with the device |
| A missing `bare-ip-block.squid` | Blocking mode quietly stops | Squid starts in log-only mode and logs an error for the missing file; the builder writes the file back on its next run, daily at the latest, and the bare-IP log shows visits let through |
| Apps that ignore proxy settings | Smart TVs, games and many phone apps bypass an explicit proxy | Accepted for phase one; the deployment model table shows which later model closes the gap |
| The Pi fails | Devices set to use the proxy lose the web | Use a PAC file with a `DIRECT` fallback so browsers go direct when the Pi is unreachable |
| SD card wear | Logs and cache saves wear the card | No page cache, cache saved every 10 minutes, logs rotated, a USB drive for logs if possible |

**Decided on 12 December**

- **Blocklist:** HaGeZi Normal, which breaks fewer sites than Pro. A site it breaks goes on the allow list.
- **First visit:** a new site waits up to 0.8 s for Jev, so a new bad site is caught on its first visit rather than its second.
- **Jev provider:** a setting, with OpenRouter first, since you already have an account there, and Vercel or TypeSafe one config change away, as in the Jev provider setting section.
- **Block page:** it only explains the block. Unblocking is an edit to the allow list, so nobody on the home network can lift a block with one click.
- **Bare IP addresses:** visits by IP address instead of a name are blocked unless the address is on your IP allow list, starting in log-only mode for a week to build that list. A threat IP feed adds little once this is on, and Jev can't judge a bare number, so neither is used.

## Phase two ideas

- **DNS enforcer:** a small resolver on the Pi (or a plugin for an existing one) that calls the same `/v1/decide` and answers blocked names with an empty result. With the Eero handing out the Pi as DNS, this covers apps that ignore proxy settings.
- **WireGuard for phones away from home:** route a phone's traffic through the Pi and apply the same decisions outside the house.
- **Per-device policy:** pass `%>a` from Squid (or the DNS client address) so a child's tablet and a work laptop get different rules.
- **Richer facts for Jev, still without decrypting:** domain age from RDAP, certificate issuer and age, the hosting network, and how many devices have visited it.
- **Learning from overrides:** use the decision log and your allow and block overrides to tune thresholds, then to train or fine-tune a small local model that answers the common cases on the Pi and leaves only the unknown ones to Jev.
- **A small dashboard:** recent blocks, Jev latency, fail-open count and a one-tap allow, served by `sentrypi-decision-engine serve` on the LAN.
- **Packaging:** a Debian package or an image for a fresh Pi, if this turns into something to sell.

## Sources

- [Squid external_acl_type directive](https://kinkie.github.io/squid-cfgman.github.io/v7/external_acl_type.html): options, defaults and helper protocol
- [Squid logformat codes](https://kinkie.github.io/squid-cfgman.github.io/v7/logformat.html): `%>rd`, `%ea` and the default log formats
- [Squid developers on BH handling](https://ml-archives.squid-cache.org//squid-dev/2017-January/007761.html): why the helper never answers BH
- [Jev on Cloudflare Workers AI](https://developers.cloudflare.com/ai/models/typesafe/jev/): request and response shape, pricing, context window
- [TypeSafe Jev overview](https://thenewstack.io/typesafe-jev-system-one/): reported latency of about 100 ms a call

- [HaGeZi DNS blocklists](https://github.com/hagezi/dns-blocklists): list sizes, coverage, formats and license
- [Squid ACL reference](https://kinkie.github.io/squid-cfgman.github.io/v7/acl.html): `dstdomain` syntax, `-n` and loading ACLs from a file
- [Squid developers on overlapping domain entries](https://ml-archives.squid-cache.org/squid-users/2024-September/027119.html): FATAL in 3.5 to 6.x, fixed in the version 7 code

- [aiohttp on PyPI](https://pypi.org/p/aiohttp): version 3.14.5, with Python 3.14 wheels for 64-bit Arm Linux
- [uv's Python versions guide](https://docs.astral.sh/uv/concepts/python-versions/): installing a managed Python with `uv python install`
- [TypeSafe API with AI Gateway](https://vercel.com/docs/ai-gateway/sdks-and-apis/typesafe): base URL, model name and response shape through Vercel
- [AI Gateway pricing](https://vercel.com/docs/ai-gateway/pricing): no markup; the free tier covers some models only; zero data retention needs purchased credits
- [Jev on OpenRouter](https://openrouter.ai/docs/guides/community/jev): model names and the endpoint for TypeSafe's SDK
- [TypeSafe Python SDK client reference](https://docs.typesafe.ai/sdk/python/api/clients/sync): base_url, model, timeout and retry settings
- [typesafe-sdk on PyPI](https://pypi.org/p/typesafe-sdk): version 0.7.6, pure Python, needs Python 3.11 or later
- [OpenRouter's guide for the TypeSafe SDK](https://openrouter.ai/docs/guides/community/typesafe-sdk): base URL, API key, model names, and that model listing doesn't work through the SDK

