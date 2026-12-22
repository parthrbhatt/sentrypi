# AGENTS.md

Guidance for coding agents (and humans) working on SentryPi. Read this before changing anything.

## What SentryPi is

SentryPi is a secure web gateway for a home network that runs on a Raspberry Pi. Phase one is:

- **Squid** as an explicit forward proxy. It blocks domains on the allow list, your own blocklist and the HaGeZi Normal feed itself, before anything else runs.
- A **Squid external ACL helper** that asks the decision engine about every domain no list covers.
- A separate **decision engine** that answers "allow or block this domain?" from its cache, or by asking **Jev** (TypeSafe's model) through TypeSafe's Python SDK.

It decides on the domain name only. It never decrypts HTTPS, and it **fails open**: if the decision engine or Jev is slow or down, traffic goes through.

**[docs/design.md](docs/design.md) is the source of truth.** Read it before building any piece, so you know how your piece fits the whole. This file summarises the decisions and sets the working rules; when the two disagree, ask before picking one.

## Settled decisions (do not change without asking Parth)

These were decided on purpose. Don't swap, "improve" or work around them in a pull request. If you think one is wrong, say so in the PR description or an issue and leave the code as it is.

1. **Squid is the proxy** (Squid 6, as shipped by 64-bit Raspberry Pi OS Trixie). No nginx, HAProxy, Envoy or SSL bump in phase one.
2. **The proxy and the decision engine stay separate.** Squid talks to the engine only through the helper, and the helper talks to the engine only over HTTP (`GET /v1/decide`). No policy, cache or Jev code in the helper, and no Squid-specific code in the engine. They are separate projects that never import each other (see the layout rules below). Later enforcers (DNS, WireGuard) must be able to reuse the engine unchanged.
3. **Python 3.14**, standard CPython build, installed with **uv**, with **aiohttp** for the decision engine's HTTP server and **click** for every command. The Squid helper uses neither aiohttp nor the SDK: it speaks the little HTTP it needs over asyncio streams. One asyncio event loop; no threads, no free-threaded build.
4. **64-bit Raspberry Pi OS only.** Wheels for aiohttp and pydantic-core exist for 64-bit Arm; don't add anything that has to compile on the Pi.
5. **Fail open everywhere.** The helper answers `OK` (block) or `ERR` (allow) and never `BH`. Any error, timeout, bad reply or missing key means allow, with a `failopen:<reason>` tag.
6. **Squid checks lists first:** your allow list, then your blocklist, then the HaGeZi Normal feed. Only unlisted domains reach the helper.
7. **New domains wait up to 0.8 s for Jev**, then fail open. The Jev call keeps going for up to 3 s so a late answer still reaches the cache. Circuit breaker: 5 failures in a row skips Jev for 60 s.
8. **Jev provider is a config setting.** One code path through `typesafe-sdk` with a configurable base URL. **OpenRouter is the default**; Vercel AI Gateway and TypeSafe direct are alternatives. Switching provider must never need a code change.
9. **The block page only explains the block.** No unblock button. Unblocking is an edit to the allow list.
10. **Thresholds, TTLs, blocked categories and the household policy text live in config**, with a `policy_version` written into every decision log line.
11. **Visits by bare IP address are Squid's job.** They're blocked unless the address is on the IP allow list (`allow-ip.txt`), with `[lists] bare_ip = "log"` (log only, the default) or `"block"`. The list builder writes the mode into `bare-ip-block.squid`, the file behind squid.conf's `bare_ip_block` ACL; every bare-IP visit not on the list goes to `/var/log/squid/bare-ip/bare-ip.log`. No threat IP feed and no Jev calls for IPs.

## Repo layout

The repo is a **uv workspace**. Each folder under `src/` is its own small Python project, with its own `pyproject.toml`, its own dependencies and its own command. The code sits directly in that folder, with no package folder inside it; setuptools installs the folder's `.py` files under the project's import name (`src/common/*.py` becomes `sentrypi_common`), and leaves out `tests/` and `pyproject.toml`. One `uv.lock` and one `.venv` cover them all.

```
AGENTS.md                         this file
docs/design.md                    the phase one design: the source of truth
.github/workflows/tests.yml       CI: pytest, and the e2e test through real Squid, on each pull request and push to main
README.md                         what it is, Pi install steps, on-device test plan
pyproject.toml                    the workspace: lists the projects, dev tools, pytest settings
uv.lock                           pinned versions for every project; commit it with any dependency change
src/
  common/                         sentrypi-common, imported as sentrypi_common: code the others share
    config.py, normalise.py       the config file, host name cleaning
  decision-engine/                sentrypi-decision-engine, imported as sentrypi_decision_engine
    service.py, decider.py, ...   aiohttp API, decision flow, jev.py, policy.py, cache.py, cli.py
  enforcers/
    squid/                        sentrypi-squid-enforcer, imported as sentrypi_squid_enforcer
      helper.py, cli.py           the Squid external ACL helper: thin adapter, no policy
  jobs/
    hagezi-normal-updater/        sentrypi-hagezi-normal-updater, imported as sentrypi_hagezi_normal_updater
      builder.py, cli.py          builds Squid's lists, daily
deploy/                           squid.conf, systemd units, config and secrets examples
tests/                            repo-wide checks: layout rules, deploy files
e2e/                              end-to-end test through real Squid (not part of pytest)
  setup.sh, run.sh                one-time machine setup (as root), then the test itself
  mock_jev.py, origin.py          a mock Jev and mock websites, so it needs no internet or key
```

Each project keeps its tests in its own `tests/` folder. Tests run on any laptop or CI, with no Pi, no network and no API key.

**Layout rules:**

- A hyphenated folder is a project's home; nothing imports from it by path. Code imports other projects only as installed packages (`import sentrypi_common`), and only those listed in its own `pyproject.toml`. Inside a project, code imports its own modules by the package name or relatively (`from . import config`). `tests/test_layout.py` checks this.
- Don't add a package folder inside a project. Each project's `pyproject.toml` maps its folder to its import name under `[tool.setuptools]`; keep `include-package-data = false` so only the `.py` files are installed.
- `src/decision-engine` and the enforcers never import each other, in either direction. They meet only over the HTTP API. Either may depend on `sentrypi-common`.
- Shared code goes in `src/common` only when two or more projects use it.
- Each project declares only the dependencies it uses. The Squid enforcer depends on click and structlog alone (both pure Python), so Squid can restart it quickly.
- A new enforcer (such as DNS) goes in its own folder under `src/enforcers/`; a new scheduled job goes in its own folder under `src/jobs/`. Add it to `members` in the root `pyproject.toml`.

Names: **SentryPi** in prose. Projects are `sentrypi-<name>`, their packages `sentrypi_<name>` and their commands match the project name. The system user and paths are `sentrypi` (`/opt/sentrypi`, `/etc/sentrypi`, `/var/lib/sentrypi`, `/var/log/sentrypi`). The original design doc's `gateway`/`gatewayd` names map to these; `docs/design.md` already uses the new ones.

## Running things

```sh
uv sync                 # installs every project and the dev tools
uv run pytest           # all tests; must pass before every commit
uv run sentrypi-decision-engine serve --config deploy/config.example.toml
uv run sentrypi-squid-enforcer --help
uv run sentrypi-hagezi-normal-updater --help
```

The pytest tests must not need a Raspberry Pi, Squid, internet access or a real API key. Jev is always mocked in tests. If a test needs the network, it's the wrong test.

The end-to-end test in `e2e/` is the one place real Squid runs. It still needs no internet or API key: Jev is `e2e/mock_jev.py` and the websites are `e2e/origin.py`. It changes the machine (it installs Squid and adds addresses to the loopback interface), so run it on a CI runner or your own container, not on a laptop or the Pi:

```sh
sudo e2e/setup.sh       # once per machine: installs Squid, stops the system's Squid, adds test addresses
uv sync
e2e/run.sh              # every check is one curl; logs and configs stay in the folder it prints
```

Run it after changing `deploy/squid/squid.conf`, the helper, or how the engine decides or fails open. Its Squid config is the deployed file with only the paths moved, so a new path in squid.conf needs a matching line in `make_squid_conf` in `e2e/run.sh` (the script stops and says so). If you're root, Squid switches to the `proxy` user, which must be able to run `.venv/bin/sentrypi-squid-enforcer`; the script says which folder blocks it. A `known` line in its output is an issue already reported, which doesn't fail the run; `FIXED` means it now passes and should become a normal check.

New functionality gets an e2e check in `e2e/run.sh` where it makes sense: anything that changes what Squid, the helper or the engine does on a real request, or what they log. Like the rest of the suite, it must need no internet or API key.

CI runs the same `uv sync --locked` and `uv run pytest` on Python 3.14 for every pull request and every push to `main` (`.github/workflows/tests.yml`), and the `e2e-tests` job runs `e2e/setup.sh` and `e2e/run.sh` beside it. Merge only when both checks are green. `--locked` also fails it when `uv.lock` is out of date, so run `uv lock` and commit the lock with any dependency change.

## Coding conventions

- Python 3.14 syntax and standard library first (`tomllib`, `sqlite3`, `asyncio.timeout`, `ipaddress`). Type hints on public functions.
- Keep the Squid helper's imports light: only the standard library, click and structlog, because Squid restarts helpers on every reload. A test checks that it loads no aiohttp, SDK, shared code, or the optional packages structlog would pick up if installed (rich, colorama, better_exceptions).
- Logs are structlog JSON lines on stderr, one event per helper lookup (at `DEBUG`; fail-opens are `WARNING`) and per engine decision, carrying the `req_id` that also ends each access.log line. Add fields to that event rather than new lines. The helper's stdout is for protocol lines only.
- **Request IDs:** enforcers mint a 16-hex `req_id` per lookup and send it as `X-Request-ID`; the engine honours a valid incoming ID (returning it in `X-Request-ID` and JSON) rather than re-minting one. Keep the chain intact in any new enforcer, endpoint or persisted log (`decisions.jsonl`, etc.). Pass `req_id` explicitly into detached/background `asyncio` tasks and bind it there (`structlog.contextvars` is scoped to the HTTP request). Never pass `req_id` in Squid's `external_acl_type` input — it only travels back as a `req_id=` kv-pair so Squid's cache stays effective.
- Commands use click, with help text for every command and option. The Squid helper prints nothing to stdout but protocol lines and never prompts.
- No blocking calls on the event loop in the decision engine. File writes in the hot path must be small.
- Don't add a dependency without a reason in the PR description. Current sets: common has `idna`, `publicsuffixlist`; the decision engine has `aiohttp`, `click`, `dnspython`, `structlog`, `typesafe-sdk`; the Squid enforcer has `click`, `structlog`; the HaGeZi job has `click`. Dev: `pytest`, `pytest-aiohttp`.
- Squid config: comments go on their own lines. Squid doesn't support comments at the end of a line, and neither do systemd unit files.
- Logs and the cache file are written rarely, to spare the SD card.

## Guardrails

- **Never commit an API key, token or password**, not even in tests or examples. Examples use placeholders like `sk-or-REPLACE_ME`. Keys live only in `/etc/sentrypi/secrets.env` (mode 600) on the Pi. `.gitignore` covers `*.env` except `*.env.example`.
- **Don't send more to Jev than the doc allows:** host name, registrable domain, TLD, lexical signals computed from the name (`lexical`), CNAME chain, the host's public A and AAAA addresses, the registrable domain's NS records and the household policy. Never URLs, paths or device addresses.
- **Never weaken the Squid access rules** (LAN only, CONNECT to 443 only, no private destinations) to make something work.
- **Keep the design doc current.** A pull request that changes how SentryPi works (behaviour, config keys, API shapes, paths, thresholds, deployment) updates `docs/design.md` in the same pull request. Code and design never drift apart.
- **Keep changes small and tested.** One concern per pull request, with tests for the behaviour it changes. Work on a branch and open a PR; don't push to `main`.
- **Don't change settled decisions** (above) or the public API shapes (`/v1/decide` JSON, the helper's line protocol) or the layout rules without asking first.
- **Keep the model seam model-agnostic.** Jev is one decision/SystemOne model, and users will later pick which one decides (see "Decision/SystemOne models (planned)" in the design doc). The decider, policy, cache, API and enforcers depend only on the `Jev` protocol and `JevAnswer`; `typesafe-sdk`, its response types and anything else specific to Jev stay inside `jev.py`. Don't tie new code to Jev outside that file, and don't build model choice until it's asked for.
- **Don't add scope.** Phase two ideas (DNS front end, WireGuard, per-device policy, dashboard, local model) stay out until they're asked for.
- If something in the design can't work as written (a Squid version quirk, an SDK change), stop and say so rather than quietly working around it.
