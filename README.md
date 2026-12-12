# SentryPi

A secure web gateway for a home network that runs on a Raspberry Pi. Squid blocks known ad, tracker and malware domains from lists, and a small local decision engine asks Jev about every domain no list covers. It decides on the domain only, never decrypts HTTPS, and fails open.

The design is in [docs/design.md](docs/design.md), including why each part of the Squid config is there. Guidance for contributors and coding agents is in [AGENTS.md](AGENTS.md).

## Development

```sh
uv sync
uv run pytest
```

The repo is a uv workspace: each folder under `src/` is its own Python project. The layout and its rules are in [AGENTS.md](AGENTS.md#repo-layout).

Install steps for the Pi and the on-device test plan arrive with the deploy files.
