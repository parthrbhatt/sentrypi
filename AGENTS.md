# AGENTS.md

Guidance for coding agents (and humans) working on SentryPi. Read this before changing anything.

## What SentryPi is

SentryPi is a secure web gateway for a home network that runs on a Raspberry Pi. Phase one is:

- **Squid** as an explicit forward proxy. It blocks domains on the allow list, your own blocklist and the HaGeZi Normal feed itself, before anything else runs.
- A **Squid external ACL helper** that asks the decision service about every domain no list covers.
- A separate **decision service** that answers "allow or block this domain?" from its cache, or by asking **Jev** (TypeSafe's model) through TypeSafe's Python SDK.

It decides on the domain name only. It never decrypts HTTPS, and it **fails open**: if the decision service or Jev is slow or down, traffic goes through.

**[docs/design.md](docs/design.md) is the source of truth.** Read it before building any piece, so you know how your piece fits the whole. This file summarises the decisions and sets the working rules; when the two disagree, ask before picking one.

## Settled decisions (do not change without asking Parth)

These were decided on purpose. Don't swap, "improve" or work around them in a pull request. If you think one is wrong, say so in the PR description or an issue and leave the code as it is.

1. **Squid is the proxy** (Squid 5 or 6, as shipped by 64-bit Raspberry Pi OS). No nginx, HAProxy, Envoy or SSL bump in phase one.
2. **The proxy and the decision service stay separate.** Squid talks to the service only through the helper, and the helper talks to the service only over HTTP (`GET /v1/decide`). No policy, cache or Jev code in the helper, and no Squid-specific code in the service. Later front ends (DNS, WireGuard) must be able to reuse the service unchanged.
3. **Python 3.14**, standard CPython build, installed with **uv**, with **aiohttp** for the HTTP server and the helper's client. One asyncio event loop; no threads, no free-threaded build.
4. **64-bit Raspberry Pi OS only.** Wheels for aiohttp and pydantic-core exist for 64-bit Arm; don't add anything that has to compile on the Pi.
5. **Fail open everywhere.** The helper answers `OK` (block) or `ERR` (allow) and never `BH`. Any error, timeout, bad reply or missing key means allow, with a `failopen:<reason>` tag.
6. **Squid checks lists first:** your allow list, then your blocklist, then the HaGeZi Normal feed. Only unlisted domains reach the helper.
7. **New domains wait up to 0.8 s for Jev**, then fail open. The Jev call keeps going for up to 3 s so a late answer still reaches the cache. Circuit breaker: 5 failures in a row skips Jev for 60 s.
8. **Jev provider is a config setting.** One code path through `typesafe-sdk` with a configurable base URL. **OpenRouter is the default**; Vercel AI Gateway and TypeSafe direct are alternatives. Switching provider must never need a code change.
9. **The block page only explains the block.** No unblock button. Unblocking is an edit to the allow list.
10. **Thresholds, TTLs, blocked categories and the household policy text live in config**, with a `policy_version` written into every decision log line.

## Repo layout

```
AGENTS.md            this file
docs/design.md       the phase one design: the source of truth
README.md            what it is, Pi install steps, on-device test plan
pyproject.toml       Python 3.14 project, managed with uv
uv.lock              pinned versions; commit it with any dependency change
src/sentrypi/        the Python package
  cli.py             the `sentrypi` command: serve, helper, lists
  helper.py          Squid external ACL helper (thin adapter, no policy)
  service.py         aiohttp app: /v1/decide, /blocked, /v1/forget, /healthz, /metrics
  decider.py         normalise -> cache -> breaker -> Jev, with the 0.8 s budget
  jev.py             TypeSafe SDK client, questions, facts sent to Jev
  policy.py          thresholds table -> verdict
  cache.py           in-memory LRU with TTLs, saved to SQLite
  lists.py           list builder for Squid (removes domain/subdomain overlaps)
  ...                small modules, one job each
deploy/              squid.conf, systemd units, config and secrets examples
tests/               pytest; runs on any laptop or CI, no Pi, no network, no API key
```

Names: **SentryPi** in prose, **sentrypi** for the package, the command, the system user and paths (`/opt/sentrypi`, `/etc/sentrypi`, `/var/lib/sentrypi`, `/var/log/sentrypi`). The original design doc's `gateway`/`gatewayd` names map to these; `docs/design.md` already uses the new ones.

## Running things

```sh
uv sync                 # installs Python 3.14 deps and dev tools
uv run pytest           # all tests; must pass before every commit
uv run sentrypi serve --config deploy/config.example.toml
```

Tests must not need a Raspberry Pi, Squid, internet access or a real API key. Jev is always mocked in tests. If a test needs the network, it's the wrong test.

## Coding conventions

- Python 3.14 syntax and standard library first (`tomllib`, `sqlite3`, `asyncio.timeout`, `ipaddress`). Type hints on public functions.
- Keep the helper's imports light: it must not import `typesafe_sdk`, `pydantic` or the service modules, because Squid restarts helpers on every reload.
- No blocking calls on the event loop in the service. File writes in the hot path must be small.
- Don't add a dependency without a reason in the PR description. Current set: `aiohttp`, `typesafe-sdk`, `dnspython`, `publicsuffixlist`, `idna`. Dev: `pytest`, `pytest-aiohttp`.
- Squid config: comments go on their own lines. Squid doesn't support comments at the end of a line, and neither do systemd unit files.
- Logs and the cache file are written rarely, to spare the SD card.

## Guardrails

- **Never commit an API key, token or password**, not even in tests or examples. Examples use placeholders like `sk-or-REPLACE_ME`. Keys live only in `/etc/sentrypi/secrets.env` (mode 600) on the Pi. `.gitignore` covers `*.env` except `*.env.example`.
- **Don't send more to Jev than the doc allows:** host name, registrable domain, TLD, CNAME chain and the household policy. Never URLs, paths or device addresses.
- **Never weaken the Squid access rules** (LAN only, CONNECT to 443 only, no private destinations) to make something work.
- **Keep the design doc current.** A pull request that changes how SentryPi works (behaviour, config keys, API shapes, paths, thresholds, deployment) updates `docs/design.md` in the same pull request. Code and design never drift apart.
- **Keep changes small and tested.** One concern per pull request, with tests for the behaviour it changes. Work on a branch and open a PR; don't push to `main`.
- **Don't change settled decisions** (above) or the public API shapes (`/v1/decide` JSON, the helper's line protocol) without asking first.
- **Don't add scope.** Phase two ideas (DNS front end, WireGuard, per-device policy, dashboard, local model) stay out until they're asked for.
- If something in the design can't work as written (a Squid version quirk, an SDK change), stop and say so rather than quietly working around it.
