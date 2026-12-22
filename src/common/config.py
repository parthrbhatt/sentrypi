"""Configuration, read from /etc/sentrypi/config.toml.

Every key has a default, so a config file only needs what differs. Unknown keys are an
error, so a typo can't silently leave a default in place.
"""

import dataclasses
import ipaddress
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = "/etc/sentrypi/config.toml"

DEFAULT_HOUSEHOLD_POLICY = (
    "Family home with children. Block malware, phishing, ads and tracking, adult and gambling "
    "sites. Never block operating system updates, app stores, CDNs, login providers or APIs "
    "that apps depend on."
)

# HaGeZi Normal ("multi"), wildcard domains format: one domain per line, covering its subdomains.
DEFAULT_FEED_URL = "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/multi-onlydomains.txt"


class ConfigError(ValueError):
    """The config file is missing, unreadable or has a wrong key or value."""


@dataclass(frozen=True)
class ListenConfig:
    # /v1/*, /healthz and /metrics: loopback only.
    api: str = "127.0.0.1:8080"
    # /blocked/* for browsers on the LAN, e.g. "192.168.4.2:8080". Empty: block page off.
    block_page: str = ""


@dataclass(frozen=True)
class ProviderConfig:
    base_url: str = ""
    model: str = ""
    key_env: str = ""


def _default_providers() -> dict[str, ProviderConfig]:
    return {
        "openrouter": ProviderConfig("https://openrouter.ai/api", "typesafe/jev-1.14", "OPENROUTER_API_KEY"),
        "vercel": ProviderConfig("https://ai-gateway.vercel.sh/typesafe", "typesafe-ai/jev", "AI_GATEWAY_API_KEY"),
        "typesafe": ProviderConfig("", "", "TYPESAFE_API_KEY"),
    }


@dataclass(frozen=True)
class JevConfig:
    provider: str = "openrouter"
    # Seconds a single Jev call may run. A late answer still reaches the cache.
    timeout: float = 3.0
    # Seconds a new domain waits for Jev before failing open.
    budget: float = 0.8
    providers: dict[str, ProviderConfig] = field(default_factory=_default_providers)

    @property
    def active(self) -> ProviderConfig:
        return self.providers[self.provider]


@dataclass(frozen=True)
class BreakerConfig:
    failures: int = 5
    cooldown: float = 60.0


@dataclass(frozen=True)
class CacheConfig:
    max_entries: int = 50_000
    path: str = "/var/lib/sentrypi/cache.sqlite"
    save_interval: float = 600.0
    ttl_allow: int = 86_400
    ttl_block: int = 604_800
    ttl_uncertain: int = 3_600
    ttl_failopen: int = 30


@dataclass(frozen=True)
class PolicyConfig:
    # Written into every decision log line, so analysis knows which rules decided.
    version: int = 1
    household_policy: str = DEFAULT_HOUSEHOLD_POLICY
    blocked_categories: tuple[str, ...] = ("malware_phishing", "ads_tracking", "adult", "gambling")
    # Allow when P(infrastructure) >= infra_allow and P(risk 3) < infra_risk_veto.
    infra_allow: float = 0.5
    infra_risk_veto: float = 0.9
    # Block when P(risk 3) >= risk_block.
    risk_block: float = 0.7
    # Block when P(category is one of blocked_categories) >= category_block.
    category_block: float = 0.8
    # Block when the block noul >= noul_block; allow as uncertain when >= noul_uncertain.
    noul_block: float = 0.85
    noul_uncertain: float = 0.5


@dataclass(frozen=True)
class FactsConfig:
    # Look up the CNAME chain to send to Jev. False turns off every DNS lookup.
    cname_lookup: bool = True
    # Also look up A and AAAA for the host and NS for its registrable domain.
    dns_records: bool = True
    # Seconds for all DNS lookups together; they run in parallel and count against the 0.8 s budget.
    dns_timeout: float = 0.3


@dataclass(frozen=True)
class LogConfig:
    decisions: str = "/var/log/sentrypi/decisions.jsonl"


@dataclass(frozen=True)
class ListsConfig:
    # allow.txt, block.txt and allow-ip.txt, edited by you.
    source_dir: str = "/etc/sentrypi/lists"
    # allow.squid, block.squid, feed.squid, allow-ip.squid and bare-ip-block.squid, read by Squid.
    output_dir: str = "/etc/squid/sentrypi"
    # Last good feed download.
    state_dir: str = "/var/lib/sentrypi"
    feed_url: str = DEFAULT_FEED_URL
    feed_min_lines: int = 50_000
    feed_max_lines: int = 500_000
    # Share of feed lines that may be invalid before the download is rejected.
    feed_max_invalid_fraction: float = 0.001
    squid_bin: str = "squid"
    # "reconfigure" or "restart" after new lists are in place.
    reload: str = "reconfigure"
    change_log: str = "/var/log/sentrypi/list-changes.jsonl"
    # Visits by bare IP address (no host name): "log" logs each one that isn't on
    # allow-ip.txt and lets it through; "block" refuses it.
    bare_ip: str = "log"


@dataclass(frozen=True)
class Config:
    listen: ListenConfig = field(default_factory=ListenConfig)
    jev: JevConfig = field(default_factory=JevConfig)
    breaker: BreakerConfig = field(default_factory=BreakerConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    facts: FactsConfig = field(default_factory=FactsConfig)
    log: LogConfig = field(default_factory=LogConfig)
    lists: ListsConfig = field(default_factory=ListsConfig)


def _build(cls: type, data: dict[str, Any], where: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"[{where}] must be a table")
    fields = {f.name: f for f in dataclasses.fields(cls)}
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        if key not in fields:
            raise ConfigError(f"unknown key {key!r} in [{where}]")
        default = getattr(cls(), key)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, float):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            value = float(value) if ok else value
        elif isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif isinstance(default, str):
            ok = isinstance(value, str)
        elif isinstance(default, tuple):
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            value = tuple(value) if ok else value
        else:
            ok = True
        if not ok:
            raise ConfigError(f"wrong type for {key!r} in [{where}]: {value!r}")
        kwargs[key] = value
    return cls(**kwargs)


def _build_jev(data: dict[str, Any]) -> JevConfig:
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    providers = _default_providers()
    for name, table in tables.items():
        _build(ProviderConfig, table, f"jev.{name}")  # checks keys and types
        providers[name] = dataclasses.replace(providers.get(name, ProviderConfig()), **table)
    if "providers" in scalars:
        raise ConfigError("put each provider in its own [jev.<name>] table")
    cfg = _build(JevConfig, scalars, "jev")
    cfg = dataclasses.replace(cfg, providers=providers)
    if cfg.provider not in providers:
        raise ConfigError(f"[jev] provider {cfg.provider!r} has no [jev.{cfg.provider}] table")
    if not cfg.active.key_env:
        raise ConfigError(f"[jev.{cfg.provider}] needs key_env")
    return cfg


def _check_api_is_loopback(addr: str) -> None:
    host = addr.rpartition(":")[0].strip("[]")
    if host == "localhost":
        try:
            hosts = {info[4][0] for info in socket.getaddrinfo(host, None)}
        except OSError as e:
            raise ConfigError(f"[listen] api: can't resolve localhost: {e}") from e
    else:
        hosts = {host}
    for h in hosts or {""}:
        try:
            loopback = ipaddress.ip_address(h).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError(
                f"[listen] api must listen on a loopback address (127.0.0.0/8, ::1 or localhost), not {addr!r}"
            )


def parse(data: dict[str, Any]) -> Config:
    sections = {f.name: f.type for f in dataclasses.fields(Config)}
    kwargs: dict[str, Any] = {}
    for name, value in data.items():
        if name not in sections:
            raise ConfigError(f"unknown section [{name}]")
        if name == "jev":
            kwargs[name] = _build_jev(value)
        else:
            kwargs[name] = _build(sections[name], value, name)
    cfg = Config(**kwargs)
    _check_api_is_loopback(cfg.listen.api)
    if cfg.lists.reload not in ("reconfigure", "restart"):
        raise ConfigError("[lists] reload must be \"reconfigure\" or \"restart\"")
    if cfg.lists.bare_ip not in ("log", "block"):
        raise ConfigError("[lists] bare_ip must be \"log\" or \"block\"")
    return cfg


def load(path: str | Path = DEFAULT_CONFIG_PATH) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"can't read {path}: {e.strerror}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    return parse(data)
