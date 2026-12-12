# SentryPi

A secure web gateway for a home network that runs on a Raspberry Pi. Squid blocks known ad, tracker and malware domains from lists, and a small local decision engine asks Jev about every domain no list covers. It decides on the domain only, never decrypts HTTPS, and fails open.

The design is in [docs/design.md](docs/design.md), including why each part of the Squid config is there. Guidance for contributors and coding agents is in [AGENTS.md](AGENTS.md).

## Code layout

The repo is a uv workspace, and each folder under `src/` is its own Python project with its own command:

| Folder | Command | What it does |
|---|---|---|
| `src/common` | (none) | Code the others share: the config file and host name cleaning |
| `src/decision-engine` | `sentrypi-decision-engine` | Decides whether a domain should be blocked, asking Jev when no list covers it |
| `src/enforcers/squid` | `sentrypi-squid-enforcer` | The Squid external ACL helper; Squid starts it |
| `src/jobs/hagezi-normal-updater` | `sentrypi-hagezi-normal-updater` | Builds Squid's lists daily from HaGeZi Normal and your own files |

Every command has `--help`. The rules for how the projects depend on each other are in [AGENTS.md](AGENTS.md#repo-layout).

## Development

```sh
uv sync
uv run pytest
uv run sentrypi-decision-engine serve --config deploy/config.example.toml
```

Nothing in the tests needs a Pi, Squid or an API key: Jev and Squid are faked. GitHub Actions runs the same tests on every pull request and every push to `main`.

An end-to-end test also runs there: real Squid with `deploy/squid/squid.conf`, the helper, the decision engine and the list builder, with a fake Jev and fake websites, so it needs no internet and no key. Each check is one curl through the proxy. To run it yourself on a throwaway Ubuntu or Debian machine (it adds addresses to the loopback interface):

```sh
sudo e2e/setup.sh
uv sync
e2e/run.sh
```

[docs/design.md](docs/design.md#automated-end-to-end-test) says what it covers.

## What's in `deploy/`

| File | Goes to |
|---|---|
| `config.example.toml` | `/etc/sentrypi/config.toml` |
| `secrets.env.example` | `/etc/sentrypi/secrets.env` (mode 600, holds the API key) |
| `lists/allow.txt`, `lists/block.txt`, `lists/allow-ip.txt` | `/etc/sentrypi/lists/` |
| `squid/squid.conf` | `/etc/squid/squid.conf` |
| `systemd/*` | `/etc/systemd/system/` |
| `logrotate/sentrypi` | `/etc/logrotate.d/sentrypi` |
| `proxy.pac` | wherever your devices can fetch it, for automatic proxy setup |
| `bare-ip-report.sh` | stays in `/opt/sentrypi/deploy/`; sums up the bare-IP log |

## Install on a Raspberry Pi

### 1. Check the Pi can run 64-bit

SentryPi needs the **64-bit** edition of Raspberry Pi OS, because uv's Python 3.14 builds and the locked packages for the Pi are 64-bit (arm64) only.

- **Can run it:** Raspberry Pi 3, 3B+, 4, 400, 5, Zero 2 W, and the Pi 2 v1.2.
- **Can't:** Raspberry Pi 1, Pi 2 v1.1, and the original Zero and Zero W.

A Pi from around 2016 is most likely a Pi 3, which works. 1 GB of memory is enough; if Squid's memory with the full feed is tight, switch the feed to HaGeZi Light (see the comment in `config.example.toml`).

Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager, then on the Pi check that the system really is 64-bit:

```sh
dpkg --print-architecture
```

It must print `arm64`. (`uname -m` isn't enough: a 32-bit system on a Pi 4 can still report `aarch64`.)

Name the Pi `sentrypi`, so devices can find it as **sentrypi.local**. Set the hostname in Raspberry Pi Imager's settings before flashing, or on the Pi:

```sh
sudo raspi-config nonint do_hostname sentrypi
sudo reboot
```

Then check from a laptop with `ping sentrypi.local`.

**Reserve a fixed address for the Pi** in your router (the Eero app calls this a reservation). Squid and the decision engine need that address in their config, because they check and listen on addresses, not names. It's also how to reach the Pi from devices that can't look up `.local` names, which includes many Android devices. These steps use **192.168.4.2** for that address and **192.168.4.0/22** for the LAN, the Eero defaults; use your own wherever they appear.

### 2. Install Squid, git and uv

```sh
sudo apt update
sudo apt install -y squid git rsync
squid -v | head -1
```

Bookworm ships Squid 5.7 and Trixie ships Squid 6; both work. Install uv system-wide, so root and the engine can both use it:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
uv --version
```

### 3. Get the code onto the Pi

The repository is private, so the Pi needs your GitHub login to clone it. Either sign in with the GitHub CLI (`sudo apt install gh`, `gh auth login`, then `gh repo clone parthrbhatt/sentrypi ~/sentrypi`), or clone over HTTPS and give a fine-grained personal access token with read access to this one repository as the password:

```sh
git clone https://github.com/parthrbhatt/sentrypi.git ~/sentrypi
```

Then copy it to `/opt/sentrypi`, leaving out git's files so no login ends up there:

```sh
sudo mkdir -p /opt/sentrypi
sudo rsync -a --delete --exclude /.git --exclude /.venv --exclude /python ~/sentrypi/ /opt/sentrypi/
```

### 4. Install Python 3.14 and SentryPi

```sh
sudo useradd --system --home /opt/sentrypi --shell /usr/sbin/nologin sentrypi
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv python install 3.14
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv sync --project /opt/sentrypi --frozen --no-dev --all-packages --python 3.14
for cmd in sentrypi-decision-engine sentrypi-squid-enforcer sentrypi-hagezi-normal-updater; do
  sudo ln -sf /opt/sentrypi/.venv/bin/$cmd /usr/local/bin/$cmd
done
```

Python goes in `/opt/sentrypi/python`, not in a home directory, because Squid starts the helper as its own `proxy` user and that user must be able to read it. The system Python is left alone. Check that the `proxy` user can run the Squid helper:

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
- In `/etc/sentrypi/secrets.env`, replace `sk-or-REPLACE_ME` with your OpenRouter key (`sudo nano /etc/sentrypi/secrets.env`). The file stays root-only; only systemd reads it.
- Add your own domains to `/etc/sentrypi/lists/allow.txt` and `block.txt` whenever you like, then run `sudo sentrypi-hagezi-normal-updater`.

### 6. Start the decision engine

```sh
sudo install -m 644 /opt/sentrypi/deploy/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sentrypi-decision-engine
curl -s http://127.0.0.1:8080/healthz
curl -s "http://127.0.0.1:8080/v1/decide?domain=example.com"
```

The first `curl` prints the engine's health. The second asks Jev about example.com; if it says `failopen:nokey`, the key in `secrets.env` didn't load. `journalctl -u sentrypi-decision-engine` shows why.

### 7. Build the lists, then switch Squid over

Build the lists first, because the new Squid config reads them:

```sh
sudo sentrypi-hagezi-normal-updater --no-reload
ls -l /etc/squid/sentrypi/
```

Then install the SentryPi Squid config, keeping Debian's as a backup:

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

Test with a separate Chrome profile first (the test plan below). When you're happy, set a device's proxy to `sentrypi.local` port `3128`, or host `deploy/proxy.pac` somewhere the device can reach and give its address as the automatic proxy configuration URL. The PAC file goes direct when the Pi can't be reached, so a Pi that is off doesn't cut the device off.

On a device that can't find `sentrypi.local` (many Android devices), use the Pi's reserved address instead, such as `192.168.4.2`, in the proxy setting or in a copy of the PAC file. Check with that device first: with the PAC file, a device that can't look up the name goes direct without any warning, so nothing is filtered.

## Visits by bare IP address

A visit to an IP address instead of a name, such as `http://203.0.113.7/`, skips every domain list, and Jev can't judge a bare number. SentryPi blocks those visits unless the address is on your IP allow list, but it starts in log-only mode, because some apps, games, video calls, smart-home devices and update services do connect by address, and it's better to find them in a log than when something breaks.

1. **Log for a week.** `bare_ip = "log"` under `[lists]` in `/etc/sentrypi/config.toml` is the default. Every bare-IP visit that isn't on your IP allow list is let through and written to `/var/log/squid/bare-ip/bare-ip.log`.
2. **Read the report.**

   ```sh
   sudo /opt/sentrypi/deploy/bare-ip-report.sh
   ```

   One line per address and port, busiest first: visits, address, port, last seen, the devices (LAN addresses) that made them, and Squid's results. It reads the rotated copies too.
3. **Build the allow list.** Put each address or range that should keep working in `/etc/sentrypi/lists/allow-ip.txt` (`203.0.113.7`, `198.51.100.0/24`, `2001:db8::/32`), then run `sudo sentrypi-hagezi-normal-updater`. A whois lookup (`whois 203.0.113.7`) shows who owns an address you don't recognise. Anything on the allow list skips the log and the helper.
4. **Switch blocking on.** Set `bare_ip = "block"` and run `sudo sentrypi-hagezi-normal-updater`. A blocked plain-HTTP visit shows SentryPi's block page; a blocked HTTPS visit fails like any other block. The log keeps recording every bare-IP visit not on the list, now with `TCP_DENIED`, so a device that breaks later shows up there. Set `bare_ip = "log"` and run the builder again to turn blocking off.

## Switching the Jev provider

OpenRouter is the default. To use Vercel's AI Gateway or TypeSafe directly:

1. Set `provider = "vercel"` (or `"typesafe"`) under `[jev]` in `/etc/sentrypi/config.toml`. For TypeSafe, also fill in `model` under `[jev.typesafe]`.
2. Put that provider's key in `/etc/sentrypi/secrets.env`, under the name in its `key_env` (`AI_GATEWAY_API_KEY` or `TYPESAFE_API_KEY`).
3. `sudo systemctl restart sentrypi-decision-engine`.

The saved cache survives the restart, and every decision log line records which provider and model answered.

## Upgrading

```sh
cd ~/sentrypi && git pull
sudo rsync -a --delete --exclude /.git --exclude /.venv --exclude /python ~/sentrypi/ /opt/sentrypi/
sudo env UV_PYTHON_INSTALL_DIR=/opt/sentrypi/python uv sync --project /opt/sentrypi --frozen --no-dev --all-packages --python 3.14
sudo systemctl restart sentrypi-decision-engine
sudo squid -k reconfigure
```

`squid -k reconfigure` restarts the helpers so they run the new code. If a change touches files in `deploy/`, copy those again by hand.

## On-device test plan

This proves three things in order: Squid's rules work, the AI decision reaches Squid, and the gateway fails open. Run the curl commands from a laptop that can find `sentrypi.local`, or use the Pi's reserved address in their place. The reasons behind each check are in [docs/design.md](docs/design.md#testing-with-curl-and-chrome).

### 1. Config and helper on their own

```sh
sudo squid -k parse
printf '0 example.com\n1 known-bad.example\n' | \
  /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080
```

Expect `0 ERR log=...` and `1 OK log=...`, in either order. (`known-bad.example` gets `OK` only if Jev blocks it; with no key, both come back `ERR log=failopen:...`.)

### 2. Squid rules with curl from a laptop on the LAN

| Command | Expected result |
|---|---|
| `curl -x http://sentrypi.local:3128 -sI https://example.com` | 200, through a CONNECT tunnel |
| `curl -x http://sentrypi.local:3128 -sI http://example.com` | 200 |
| `curl -x http://sentrypi.local:3128 -sI https://example.com:8443` | 403: CONNECT only to 443 |
| `curl -x http://sentrypi.local:3128 -sI http://192.168.4.1/` | 403: private address |
| `curl -x http://sentrypi.local:3128 -sI https://<a domain on your block list>` | curl reports the CONNECT tunnel failed: Squid answers 307, because `deny_info` turns the denial into a redirect |
| `curl -x http://sentrypi.local:3128 -sI http://<a domain on your block list>` | 302 to `http://192.168.4.2:8080/blocked/list?d=...` (the Pi's reserved address, from squid.conf) |

After each, `sudo tail /var/log/squid/access.log` should show the domain and the tag. For the CONNECT lines, check that the logged domain is the bare host, with no `:443`, which confirms `%>rd` on this Squid version.

### 3. Blocklists

- `curl -x http://sentrypi.local:3128 -sI https://doubleclick.net` and `https://ad.doubleclick.net` both fail once the feed is loaded (Squid answers the CONNECT with 307). That confirms a leading dot matches subdomains for CONNECT. The log tag is empty, because no helper was asked.
- Add `doubleclick.net` to `/etc/sentrypi/lists/allow.txt`, run `sudo sentrypi-hagezi-normal-updater`, and the same curl succeeds. Take it out again afterwards.
- Put both `example.com` and `ads.example.com` in `block.txt` and run `sudo sentrypi-hagezi-normal-updater`: Squid must still be running (`systemctl status squid`), which proves the builder removes overlaps. Take them out again.
- Feed the builder a bad download: set `feed_url` in `config.toml` to a small file such as `https://raw.githubusercontent.com/hagezi/dns-blocklists/main/README.md` and run `sudo sentrypi-hagezi-normal-updater`. It must log that the feed was rejected, keep the previous `feed.squid` and leave Squid running. Put `feed_url` back.
- Note Squid's memory with `ps -o rss -C squid` before and after loading the feed, to see what the list really costs on the Pi.

### 3b. Bare IP addresses

Use any public address, such as one from `dig +short example.com`.

- In log-only mode (the default), `curl -x http://sentrypi.local:3128 -sI http://<address>/` gets the site's answer, `sudo tail /var/log/squid/bare-ip/bare-ip.log` shows the visit with your laptop's address, and `sudo /opt/sentrypi/deploy/bare-ip-report.sh` lists it.
- Set `bare_ip = "block"` in `config.toml` and run `sudo sentrypi-hagezi-normal-updater`: the same curl gets a 302 to `http://192.168.4.2:8080/blocked/ip?d=<address>`, and `curl -x http://sentrypi.local:3128 -sI https://<address>/` fails with 307. `curl -x http://sentrypi.local:3128 -sI http://example.com` still works.
- Put the address on `/etc/sentrypi/lists/allow-ip.txt` and run the builder: both curls work again, and the bare-IP log gets no new line. Take the address out and set `bare_ip` back to `"log"` afterwards, until your week of logging is done.

### 4. Fail open

- **Service down:** `sudo systemctl stop sentrypi-decision-engine`, then curl a domain not seen before. Expect 200 and a log tag `failopen:refused`. Start it again afterwards.
- **Jev slow:** point the active provider's `base_url` in `config.toml` at an address that never answers, such as `http://10.255.255.1`, and restart the decision engine. Expect new sites to load about 0.8 seconds late with `failopen:timeout`, then without delay once the circuit breaker opens after five failures. Put `base_url` back.
- **Queue overflow:** on a test config, change the `external_acl_type` settings to `children-max=1 children-startup=1 children-idle=1 concurrency=1 queue-size=1`, add `--test-delay 2` to the end of the helper command (it sleeps 2 seconds before each answer), run `sudo squid -k reconfigure`, and fire 20 requests for new domains at once:

  ```sh
  for i in $(seq 1 20); do curl -x http://sentrypi.local:3128 -s -o /dev/null -w "%{http_code}\n" "http://test$i-$RANDOM.example.com/" & done; wait
  ```

  None should be 403. These made-up names don't exist, so 503 from Squid is the expected answer. If any get 403, Squid treats an overflowing queue as a deny on this version, and the AI rule needs restructuring before going live. Put the config back and reconfigure.

### 5. Chrome

Use a separate profile so normal browsing is untouched:

```sh
google-chrome --user-data-dir=/tmp/sentrypi-test --proxy-server="http://sentrypi.local:3128"
```

On a Mac, the same flags work with `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"`. Browse normally for a day and watch `/var/log/sentrypi/decisions.jsonl`. A blocked HTTPS site shows ERR_TUNNEL_CONNECTION_FAILED; a blocked HTTP site shows SentryPi's block page.

### 6. Resource use

After a day of traffic, check `systemctl status squid sentrypi-decision-engine` and `squidclient mgr:info` (from the `squidclient` package). Expect tens of megabytes for Squid with caching off.
