# SentryPi

SentryPi is a secure web gateway that runs on a Raspberry Pi and protects the home network. It uses AI in several ways to enforce security.

## What it is and why

A device on the LAN sends its web traffic to Squid on the Pi. Squid blocks known ad, tracker and malware domains from lists. Every domain no list covers is judged by the Decision Model, which runs as a hosted service behind a small decision engine on the Pi.

The gateway is built so browsing survives a slow or unreachable model. Lists are enforced in Squid, so they keep working when the decision engine is down. A new domain waits up to 0.8 seconds for the Decision Model, then the request is allowed. That fail-open answer is cached for 30 seconds. The call keeps running for up to 3 seconds, so a late answer can still fill the cache. After five failures in a row the engine skips the model for 60 seconds and allows new domains at once.

Decisions use the domain name only: the host from the CONNECT request or the Host header, plus a few DNS facts. HTTPS stays encrypted through the proxy. The block page explains why a plain-HTTP visit was blocked. Unblocking is an edit to the allow list.

## How it works

```text
Device  →  Squid (:3128)  →  website
              │  allow list, your blocklist, HaGeZi Normal
              │  then bare-IP rules
              ▼
         squid helper  →  decision engine (:8080)
                              cache, then the Decision Model
              │
              ▼
         plain HTTP block: redirect to the block page on the Pi
         HTTPS block: the connection fails
```

Squid checks lists before it asks anyone else. The helper is a thin adapter: it calls `GET /v1/decide` and answers Squid with `OK` (block) or `ERR` (allow). Any timeout, error or missing key is `ERR` with a `failopen:` tag, so the request is allowed. The helper holds no policy and no cache.

The decision engine normalises the host name, answers from its cache, or asks the Decision Model. The request carries the host name, the registrable domain, the TLD, a few numbers worked out from the name (punycode, subdomain depth, length, randomness, digits, hyphens), the CNAME chain, the host's public A and AAAA addresses, the registrable domain's name servers and the household policy. URLs, paths and device addresses stay on the LAN.

A visit to a bare IP address, such as `http://203.0.113.7/`, matches no domain list. The Decision Model is not asked. Squid logs those visits and, when you turn it on, blocks them unless the address is on the IP allow list. See [Operating and troubleshooting](#operating-and-troubleshooting).

The flow, the Squid rules and the threshold table are in [Architecture](docs/design.md#architecture), [How a domain is decided](docs/design.md#how-a-domain-is-decided) and [Thresholds](docs/design.md#thresholds).

## Requirements

- **64-bit Raspberry Pi OS.** uv's Python 3.14 builds and the locked packages are arm64 only. `dpkg --print-architecture` must print `arm64`. (`uname -m` can print `aarch64` on a 32-bit system.)
- **A 64-bit Pi:** Raspberry Pi 3, 3B+, 4, 400, 5, Zero 2 W, or Pi 2 v1.2. Raspberry Pi 1, Pi 2 v1.1, and the original Zero and Zero W cannot run that image.
- **Squid 6**, as shipped by Raspberry Pi OS Trixie (Debian 13) or Ubuntu 24.04 through `apt`. `apt upgrade` keeps bringing Squid 6 security updates.
- **About 1 GB of memory.** If Squid is tight with the full feed, switch the feed to HaGeZi Light (the comment in `deploy/config.example.toml` says how).
- A LAN where each device can be set to use a proxy, or a PAC file. The examples use **192.168.4.2** for the Pi and **192.168.4.0/22** for the LAN, the Eero defaults. Use your own addresses wherever those appear.

## Install and setup

### 1. Check the Pi and name it

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. On the Pi:

```sh
dpkg --print-architecture
```

Name the Pi `sentrypi`, so devices can find it as **sentrypi.local**. Set the hostname in Raspberry Pi Imager before flashing, or on the Pi:

```sh
sudo raspi-config nonint do_hostname sentrypi
sudo reboot
```

Then check from a laptop with `ping sentrypi.local`.

Reserve a fixed address for the Pi in the router. Squid and the decision engine use that address in their config, because they match and listen on addresses. Devices that cannot look up `.local` names, which includes many Android devices, use the address too. These steps use **192.168.4.2**.

### 2. Install Squid, git and uv

```sh
sudo apt update
sudo apt install -y squid git rsync
squid -v | head -1
```

Install uv system-wide, so root and the engine can both use it:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
uv --version
```

### 3. Clone the repository

```sh
git clone https://github.com/parthrbhatt/sentrypi.git ~/sentrypi
```

Copy it to `/opt/sentrypi`. The copy omits the git checkout, any virtualenv and a previous Python install:

```sh
sudo mkdir -p /opt/sentrypi
sudo rsync -a --delete --exclude /.git --exclude /.venv --exclude /python ~/sentrypi/ /opt/sentrypi/
```

### 4. Install Python 3.14 and the programs

```sh
sudo useradd --system --home /opt/sentrypi --shell /usr/sbin/nologin sentrypi
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv python install 3.14
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv sync --project /opt/sentrypi --frozen --no-dev --all-packages --python 3.14
for cmd in sentrypi-decision-engine sentrypi-squid-enforcer sentrypi-hagezi-normal-updater; do
  sudo ln -sf /opt/sentrypi/.venv/bin/$cmd /usr/local/bin/$cmd
done
```

Python goes in `/opt/sentrypi/python`, where Squid's `proxy` user can read it. The system Python is left as Raspberry Pi OS installed it. Check that `proxy` can run the helper:

```sh
sudo -u proxy /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --help
```

### 5. Config, API key and your lists

```sh
sudo install -d /etc/sentrypi /etc/sentrypi/lists
sudo install -m 644 /opt/sentrypi/deploy/config.example.toml /etc/sentrypi/config.toml
sudo install -m 600 -o root -g root /opt/sentrypi/deploy/secrets.env.example /etc/sentrypi/secrets.env
sudo install -m 644 /opt/sentrypi/deploy/lists/allow.txt /opt/sentrypi/deploy/lists/block.txt \
    /opt/sentrypi/deploy/lists/allow-ip.txt /etc/sentrypi/lists/
```

- In `/etc/sentrypi/config.toml`, change `block_page = "192.168.4.2:8080"` to the address you reserved for the Pi.
- In `/etc/sentrypi/secrets.env`, replace `sk-or-REPLACE_ME` with your OpenRouter key (`sudo nano /etc/sentrypi/secrets.env`). The file stays root-only. Only systemd reads it.
- Add domains to `/etc/sentrypi/lists/allow.txt` and `block.txt` whenever you like, then run `sudo sentrypi-hagezi-normal-updater`.

Keys, policy text and list files are described under [Configuration](#configuration).

### 6. Start the decision engine

```sh
sudo install -m 644 /opt/sentrypi/deploy/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sentrypi-decision-engine
curl -s http://127.0.0.1:8080/healthz
curl -s "http://127.0.0.1:8080/v1/decide?domain=example.com"
```

The first `curl` prints the engine's health. The second asks the Decision Model about example.com. `failopen:nokey` means the key in `secrets.env` did not load. `journalctl -u sentrypi-decision-engine` shows why.

### 7. Build the lists, then switch Squid over

Build the lists first. The Squid config reads the built files. If they're missing, Squid still starts, but without your lists, and visits by bare IP address are only logged until the builder runs:

```sh
sudo sentrypi-hagezi-normal-updater --no-reload
ls -l /etc/squid/sentrypi/
```

Install the SentryPi Squid config. Debian's config is kept as a backup:

```sh
sudo cp /etc/squid/squid.conf /etc/squid/squid.conf.debian
sudo install -m 644 /opt/sentrypi/deploy/squid/squid.conf /etc/squid/squid.conf
sudo nano /etc/squid/squid.conf
```

In the editor, change `192.168.4.0/22` to your LAN range and every `192.168.4.2` to the address you reserved for the Pi (the `sentrypi_ui` line and the four `deny_info` lines). Then make the folder for the bare-IP log, check and restart:

```sh
sudo install -d -o proxy -g proxy -m 750 /var/log/squid/bare-ip
sudo squid -k parse
sudo systemctl restart squid
```

### 8. Daily list updates and log rotation

```sh
sudo systemctl enable --now sentrypi-hagezi-normal-updater.timer
sudo install -m 644 /opt/sentrypi/deploy/logrotate/sentrypi /etc/logrotate.d/sentrypi
systemctl list-timers sentrypi-hagezi-normal-updater.timer
```

The timer rebuilds the lists at about 4 a.m. and reloads Squid. SentryPi's logs are kept for 30 days, and the bare-IP log for eight weeks. If the SD card is the only disk, consider pointing `[log] decisions` at a USB drive.

### 9. Point a device at it

Test with a separate Chrome profile first ([On a device](#6-on-a-device)). When you are happy with it, set a device's proxy to `sentrypi.local` port `3128`, or host `deploy/proxy.pac` somewhere the device can fetch and give that URL as the automatic proxy configuration. The PAC file goes direct when the Pi cannot be reached, so a Pi that is off does not cut the device off the web.

On a device that cannot find `sentrypi.local`, use the Pi's reserved address, such as `192.168.4.2`, in the proxy setting or in a copy of the PAC file. Check with that device first. With the PAC file, a device that cannot look up the name goes direct, and nothing is filtered.

## Configuration

Config lives in `/etc/sentrypi/config.toml`, copied from `deploy/config.example.toml`. Every setting has a default. API keys stay in `/etc/sentrypi/secrets.env` (mode 600). The full key list is in the example file and in [docs/design.md](docs/design.md).

### Addresses, policy and thresholds

- `block_page` under `[listen]` is the Pi's LAN address and port 8080, the same address as in `squid.conf`. The API under `[listen]` stays on `127.0.0.1:8080`. The engine refuses to start if that API is not a loopback address.
- In `/etc/squid/squid.conf`, set the LAN range (`acl localnet`) and the Pi's address (the `sentrypi_ui` line and the four `deny_info` lines). Squid comments go on their own lines.
- `[policy]` holds `household_policy`, `blocked_categories`, the thresholds and `version`. The version is written into every decision log line. The rules are in [Thresholds](docs/design.md#thresholds).
- `[lists] bare_ip` is `"log"` (the default) or `"block"`. Changing it takes effect the next time the list builder runs.

### Lists

| File | Purpose |
|---|---|
| `/etc/sentrypi/lists/allow.txt` | Domains you allow even when a list or the Decision Model would block them |
| `/etc/sentrypi/lists/block.txt` | Domains you block yourself |
| `/etc/sentrypi/lists/allow-ip.txt` | Public IP addresses and ranges that may be visited directly |

One name per line. `#` starts a comment. A domain covers its subdomains. After an edit, run `sudo sentrypi-hagezi-normal-updater`. The builder writes the files Squid actually reads, under `/etc/squid/sentrypi/`, and reloads Squid. Edit those built files only by changing the sources and running the builder again.

`feed_url` under `[lists]` is HaGeZi Normal. The builder rejects a download that is the wrong size or full of invalid lines and keeps the last good copy.

### Switching the Decision Model provider

OpenRouter is the default. The setting is the `[jev]` table in `/etc/sentrypi/config.toml`. To use Vercel's AI Gateway or TypeSafe directly:

1. Set `provider = "vercel"` (or `"typesafe"`) under `[jev]`. For TypeSafe, also fill in `model` under `[jev.typesafe]`.
2. Put that provider's key in `/etc/sentrypi/secrets.env`, under the name in its `key_env` (`AI_GATEWAY_API_KEY` or `TYPESAFE_API_KEY`).
3. `sudo systemctl restart sentrypi-decision-engine`.

The saved cache survives the restart. Every decision log line records which provider and model answered. Base URLs, model names and key variables are in [Jev provider setting](docs/design.md#jev-provider-setting).

## Operating and troubleshooting

### Visits by bare IP address

Some apps, games, video calls, smart-home devices and update services connect by address. Malware and phishing kits do too. SentryPi starts in log-only mode so you can see those visits before anything is blocked.

1. **Log for a week.** `bare_ip = "log"` under `[lists]` is the default. Every bare-IP visit that is not on the IP allow list is allowed and written to `/var/log/squid/bare-ip/bare-ip.log`.
2. **Read the report.**

   ```sh
   sudo /opt/sentrypi/deploy/bare-ip-report.sh
   ```

   One line per address and port, busiest first: visits, address, port, last seen, the devices (LAN addresses) that made them, and Squid's results. Rotated copies are included.
3. **Build the allow list.** Put each address or range that should keep working in `/etc/sentrypi/lists/allow-ip.txt` (`203.0.113.7`, `198.51.100.0/24`, `2001:db8::/32`), then run `sudo sentrypi-hagezi-normal-updater`. `whois 203.0.113.7` shows who owns an address you do not recognise. An address on the allow list skips the log and the helper.
4. **Switch blocking on.** Set `bare_ip = "block"` and run `sudo sentrypi-hagezi-normal-updater`. A blocked plain-HTTP visit shows the block page. A blocked HTTPS visit fails like any other block. The log keeps recording every bare-IP visit not on the list, now with `TCP_DENIED`. Set `bare_ip = "log"` and run the builder again to return to logging.

Details are in [Visits by bare IP address](docs/design.md#visits-by-bare-ip-address).

### Logs, updates and upgrades

| Log | What it holds |
|---|---|
| `/var/log/squid/access.log` | One line per request, ending with the decision tag and the request ID (`-` when Squid's lists decided) |
| `/var/log/squid/cache.log` | Squid's own log, and the helper's JSON lines: fail-opens and warnings, each with the request ID. Successful lookups are logged only with `--log-level debug` |
| `journalctl -u sentrypi-decision-engine` | The engine's JSON lines: one per decision, and one per Decision Model answer with its latency, verdict, tokens and cost, all with the request ID |
| `/var/log/squid/bare-ip/bare-ip.log` | Bare-IP visits that are not on the IP allow list, kept eight weeks |
| `/var/log/sentrypi/decisions.jsonl` | One line per Decision Model answer: request ID, facts, probabilities, model, latency, tokens, cost, whether it was late, verdict, rule and policy version |
| `/var/log/sentrypi/list-changes.jsonl` | Edits the builder saw in your allow, block and IP allow files |

To trace one request, take the last field of its access.log line and search for it: `sudo grep 3f9a0c1e7b2d4a65 /var/log/squid/cache.log /var/log/sentrypi/decisions.jsonl` and `journalctl -u sentrypi-decision-engine | grep 3f9a0c1e7b2d4a65`. What each decision field is for is in [What to log](docs/design.md#what-to-log). `GET /healthz` on the Pi reports whether the engine is up and whether the circuit breaker is open. `GET /metrics` reports decision counts, cache hits, Decision Model latency and the fail-open count.

To drop a cached decision for a domain and its subdomains, so the model is asked again:

```sh
curl -s -X POST "http://127.0.0.1:8080/v1/forget?domain=example.com"
```

Upgrade from a newer checkout of the repository:

```sh
cd ~/sentrypi && git pull
sudo rsync -a --delete --exclude /.git --exclude /.venv --exclude /python ~/sentrypi/ /opt/sentrypi/
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv sync --project /opt/sentrypi --frozen --no-dev --all-packages --python 3.14
sudo systemctl restart sentrypi-decision-engine
sudo squid -k reconfigure
```

`squid -k reconfigure` restarts the helpers so they run the new code. If a change touches files in `deploy/`, copy those again by hand. A new `squid.conf` copied before the builder has written `/etc/squid/sentrypi/bare-ip-block.squid` still loads, in log-only mode for bare IP addresses; run `sudo sentrypi-hagezi-normal-updater` to bring the file in. An older install's `/etc/squid/sentrypi/bare-ip.conf` is no longer read once the new `squid.conf` is in place; the builder leaves it alone, so delete it by hand after that.

### If something looks wrong

| What you see | What to check |
|---|---|
| `curl http://127.0.0.1:8080/healthz` fails | `systemctl status sentrypi-decision-engine` and `journalctl -u sentrypi-decision-engine` |
| A decision says `failopen:nokey` | The active provider's key in `/etc/sentrypi/secrets.env`, then `sudo systemctl restart sentrypi-decision-engine` |
| `sudo squid -k parse` reports an error | `/etc/squid/squid.conf`. The previous file is `/etc/squid/squid.conf.debian` |
| A new site is slow once, then fine | The 0.8 s budget. Repeated `failopen:timeout` lines mean the provider is not answering. Five failures open the circuit breaker and further new domains are allowed at once |
| A site a list blocks should be allowed | Add it to `allow.txt` and run `sudo sentrypi-hagezi-normal-updater` |
| Devices lose the web when the Pi is off | Point them at `deploy/proxy.pac`, which goes direct when the Pi cannot be reached |

A Decision Model block is tagged `jev:block:` followed by its confidence. An allow from the model uses the same `jev:` prefix. `failopen:` means the engine allowed the request because no answer was available.

## Testing

Run the checks below from a laptop that can find `sentrypi.local`, or use the Pi's reserved address in their place. Why each Squid rule exists is in [Testing with curl and Chrome](docs/design.md#testing-with-curl-and-chrome).

### 1. Config and helper on their own

```sh
sudo squid -k parse
printf '0 example.com\n1 known-bad.example\n' | \
  /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080
```

Expect `0 ERR log=... req_id=...` and `1 OK log=... req_id=...`, in either order, and nothing on stderr unless a lookup failed open, because successful lookups are logged at `DEBUG`. Add `--log-level debug` to see one JSON line per lookup. `known-bad.example` gets `OK` when the Decision Model blocks it. With no key, both come back `ERR log=failopen:...`, with a `WARNING` line each on stderr.

### 2. Squid rules with curl from a laptop on the LAN

| Command | Expected result |
|---|---|
| `curl -x http://sentrypi.local:3128 -sI https://example.com` | 200, through a CONNECT tunnel |
| `curl -x http://sentrypi.local:3128 -sI http://example.com` | 200 |
| `curl -x http://sentrypi.local:3128 -sI https://example.com:8443` | 403: CONNECT only to 443 |
| `curl -x http://sentrypi.local:3128 -sI http://192.168.4.1/` | 403: private address |
| `curl -x http://sentrypi.local:3128 -sI https://<a domain on your block list>` | curl reports the CONNECT tunnel failed: Squid answers 307, because `deny_info` turns the denial into a redirect |
| `curl -x http://sentrypi.local:3128 -sI http://<a domain on your block list>` | 302 to `http://192.168.4.2:8080/blocked/list?d=...` (the Pi's reserved address, from squid.conf) |

After each, `sudo tail /var/log/squid/access.log` should show the domain, the tag and the request ID. For the CONNECT lines, the logged domain is the bare host, with no `:443`.

### 3. Blocklists

- `curl -x http://sentrypi.local:3128 -sI https://doubleclick.net` and `https://ad.doubleclick.net` both fail once the feed is loaded (Squid answers the CONNECT with 307). The log tag is empty, because the helper was not asked.
- Add `doubleclick.net` to `/etc/sentrypi/lists/allow.txt`, run `sudo sentrypi-hagezi-normal-updater`, and the same curl succeeds. Take it out again afterwards.
- Put both `example.com` and `ads.example.com` in `block.txt` and run `sudo sentrypi-hagezi-normal-updater`. Squid must still be running (`systemctl status squid`). Take them out again.
- Point `feed_url` in `config.toml` at a small file such as `https://raw.githubusercontent.com/hagezi/dns-blocklists/main/README.md` and run `sudo sentrypi-hagezi-normal-updater`. The run logs that the feed was rejected, keeps the previous `feed.squid` and leaves Squid running. Put `feed_url` back.
- Note Squid's memory with `ps -o rss -C squid` before and after loading the feed.

### 4. Bare IP addresses

Use any public address, such as one from `dig +short example.com`.

- In log-only mode (the default), `curl -x http://sentrypi.local:3128 -sI http://<address>/` gets the site's answer, `sudo tail /var/log/squid/bare-ip/bare-ip.log` shows the visit with your laptop's address, and `sudo /opt/sentrypi/deploy/bare-ip-report.sh` lists it.
- Set `bare_ip = "block"` in `config.toml` and run `sudo sentrypi-hagezi-normal-updater`. The same curl gets a 302 to `http://192.168.4.2:8080/blocked/ip?d=<address>`, and `curl -x http://sentrypi.local:3128 -sI https://<address>/` fails with 307. `curl -x http://sentrypi.local:3128 -sI http://example.com` still works.
- Put the address on `/etc/sentrypi/lists/allow-ip.txt` and run the builder. Both curls work again, and the bare-IP log gets no new line. Take the address out and set `bare_ip` back to `"log"` afterwards, until the week of logging is done.

### 5. Fail open

- **Service down.** `sudo systemctl stop sentrypi-decision-engine`, then curl a domain not seen before. Expect 200 and a log tag `failopen:refused`. Start the engine again afterwards.
- **Decision Model slow.** Point the active provider's `base_url` in `config.toml` at an address that never answers, such as `http://10.255.255.1`, and restart the decision engine. Expect new sites to load about 0.8 seconds late with `failopen:timeout`, then with no extra delay once the circuit breaker opens after five failures. Put `base_url` back.
- **Queue overflow.** On a test config, change the `external_acl_type` settings to `children-max=1 children-startup=1 children-idle=1 concurrency=1 queue-size=1`, add `--test-delay 2` to the end of the helper command (it sleeps 2 seconds before each answer), run `sudo squid -k reconfigure`, and fire 20 requests for new domains at once:

  ```sh
  for i in $(seq 1 20); do curl -x http://sentrypi.local:3128 -s -o /dev/null -w "%{http_code}\n" "http://test$i-$RANDOM.example.com/" & done; wait
  ```

  None should be 403. These names do not exist, so 503 from Squid is the expected answer. If any get 403, Squid treats an overflowing queue as a deny on this version, and the AI rule needs restructuring before you rely on it. Put the config back and reconfigure.

### 6. On a device

Use a separate Chrome profile so ordinary browsing is left untouched:

```sh
google-chrome --user-data-dir=/tmp/sentrypi-test --proxy-server="http://sentrypi.local:3128"
```

On a Mac, the same flags work with `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`. Browse for a day and watch `/var/log/sentrypi/decisions.jsonl`. A blocked HTTPS site shows ERR_TUNNEL_CONNECTION_FAILED. A blocked HTTP site shows SentryPi's block page.

### 7. Resource use

After a day of traffic, check `systemctl status squid sentrypi-decision-engine` and `squidclient mgr:info` (from the `squidclient` package). Expect tens of megabytes for Squid with caching off.

### Automated tests

From a checkout, on any machine with uv:

```sh
uv sync
uv run pytest
uv run sentrypi-decision-engine serve --config deploy/config.example.toml
```

The pytest suite mocks the Decision Model. It needs no Pi, no Squid and no API key. GitHub Actions runs it, and the end-to-end job, on every pull request and every push to `main`.

The end-to-end test runs real Squid with `deploy/squid/squid.conf`, the helper, the decision engine and the list builder. The Decision Model and the websites are mocks, so it needs no internet and no key. Each check is one curl through the proxy. On a throwaway Ubuntu or Debian machine (it adds addresses to the loopback interface):

```sh
sudo e2e/setup.sh
uv sync
e2e/run.sh
```

What that job covers is in [Automated end-to-end test](docs/design.md#automated-end-to-end-test). Guidance for people changing the code is in [AGENTS.md](AGENTS.md).

## Roadmap and limitations

### This release

- Explicit forward proxy only. Each device uses proxy settings or the PAC file. Apps that ignore proxy settings bypass the gateway.
- One Decision Model, Jev, reached through OpenRouter, Vercel AI Gateway or TypeSafe direct. No model runs on the Pi.
- Domain-name decisions. A host is allowed or blocked as a whole. HTTPS stays encrypted, and a decision covers that whole host.
- Fail open when the decision engine or the Decision Model answers too late or not at all. Lists still apply.
- The block page is plain HTTP. Unblocking is an edit to the allow list. Blocked HTTPS fails the tunnel.
- Visits by bare IP address are Squid's job. They are logged first, and blocked only after you set `bare_ip = "block"`.
- One policy for the whole LAN. There is no per-device policy, sign-in or dashboard.

Risks and the choices already made are in [Risks and decisions](docs/design.md#risks-and-decisions).

### Planned

- Choose which decision model answers, then a small on-Pi model trained from the decision log and from allow and block edits, plus richer facts alongside the domain name. HTTPS stays encrypted.
- A DNS enforcer on the same decision engine, so the Pi can cover apps that ignore proxy settings when the router hands out the Pi as DNS.
- WireGuard, so a phone away from home can use the same decisions.
- Per-device policy, so different devices can follow different rules.
- A small dashboard for recent blocks, latency and fail-open counts.
- A Debian package or an image for a fresh Pi.

Those items are ideas for later. They are written up in [Phase two ideas](docs/design.md#phase-two-ideas) and [Deployment models](docs/design.md#deployment-models).

## Licence

SentryPi is released under the MIT licence. See [LICENSE](LICENSE).
