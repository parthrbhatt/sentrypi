"""Asking Jev about a host, through TypeSafe's Python SDK.

The provider (OpenRouter, Vercel AI Gateway or TypeSafe direct) is only a base URL,
a model name and an API key in config, so switching never needs a code change.

Only what's free to know without decrypting anything goes to Jev: the host name, its
registrable domain and TLD, lexical signals computed from the name, the CNAME chain, the
host's public A and AAAA addresses, the registrable domain's NS records, and the household
policy. Never URLs, paths or device addresses.
"""

import asyncio
import ipaddress
import os
from collections.abc import Mapping
from typing import Any, Protocol

import dns.asyncresolver
import dns.exception
import dns.resolver
import structlog

from sentrypi_common.config import FactsConfig, JevConfig
from sentrypi_common.normalise import Host
from sentrypi_decision_engine import lexical
from sentrypi_decision_engine.policy import JevAnswer

log = structlog.get_logger(__name__)

QUESTIONS: dict[str, dict[str, Any]] = {
    "category": {
        "type": "choice",
        "instructions": "What kind of service is this host most likely part of?",
        "criteria": {
            "general": "Ordinary websites: news, shopping, social, education, work",
            "infrastructure": "CDNs, OS and app updates, APIs, login and identity providers, time and certificate services",
            "ads_tracking": "Advertising, analytics and tracking",
            "malware_phishing": "Malware delivery, phishing, scams, look-alike domains",
            "adult": "Sexual or explicit content",
            "gambling": "Betting and casino sites",
        },
    },
    "risk": {
        "type": "score",
        "instructions": "How likely is this host to be malicious?",
        "criteria": [
            "Well-known, reputable service",
            "Unknown but nothing suspicious",
            "Suspicious: look-alike spelling, throwaway TLD or random-looking labels",
            "Very likely malware, phishing or a scam",
        ],
    },
    "block": {
        "type": "noul",
        "instructions": "Should this household's network block this host under its policy?",
        "criteria": {
            "true": "The host falls in a category the policy blocks, or is likely malicious",
            "false": "The host is allowed by the policy, or blocking it would break apps or updates",
        },
    },
}


class Jev(Protocol):
    provider: str

    async def ask(self, facts: dict[str, Any]) -> JevAnswer: ...

    async def aclose(self) -> None: ...


MAX_RECORDS = 4
DNS_MISSES = (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers)
# asyncio.timeout_at raises TimeoutError; dnspython's own lifetime raises dns.exception.Timeout.
DNS_TIMEOUTS = (TimeoutError, dns.exception.Timeout)


class Facts:
    """Builds the state sent to Jev: lexical signals, and DNS lookups the service does itself."""

    def __init__(self, cfg: FactsConfig, household_policy: str, resolver: Any = None) -> None:
        self.cfg = cfg
        self.household_policy = household_policy
        self._resolver = resolver

    @property
    def resolver(self) -> Any:
        if self._resolver is None:
            self._resolver = dns.asyncresolver.Resolver()
        return self._resolver

    def _lookup_failed(self, name: str, rdtype: str, error: Exception) -> None:
        if isinstance(error, DNS_TIMEOUTS):
            log.warning("dns lookup timed out", domain=name, rdtype=rdtype, timeout=self.cfg.dns_timeout)
        elif not isinstance(error, DNS_MISSES):
            log.debug("dns lookup failed", domain=name, rdtype=rdtype, error=type(error).__name__)

    async def cname_chain(self, name: str, deadline: float) -> list[str]:
        chain: list[str] = []
        current = name
        try:
            async with asyncio.timeout_at(deadline):
                for _ in range(8):
                    try:
                        ans = await self.resolver.resolve(current, "CNAME", lifetime=self.cfg.dns_timeout)
                    except DNS_MISSES:
                        break
                    current = ans[0].target.to_text().rstrip(".").lower()
                    chain.append(current)
        except Exception as e:
            self._lookup_failed(current, "CNAME", e)
        return chain

    async def records(self, name: str, rdtype: str, deadline: float) -> list[str]:
        try:
            async with asyncio.timeout_at(deadline):
                ans = await self.resolver.resolve(name, rdtype, lifetime=self.cfg.dns_timeout)
            values = {rr.to_text().rstrip(".").lower() for rr in ans}
            if rdtype == "NS":
                return sorted(values)[:MAX_RECORDS]
            # Private addresses could be LAN devices, and Squid refuses them anyway.
            addresses = sorted(a for a in map(ipaddress.ip_address, values) if a.is_global)
            return [str(a) for a in addresses[:MAX_RECORDS]]
        except Exception as e:
            self._lookup_failed(name, rdtype, e)
            return []

    async def dns_facts(self, host: Host) -> dict[str, list[str]]:
        if not self.cfg.cname_lookup:
            return {"cname_chain": []}
        deadline = asyncio.get_running_loop().time() + self.cfg.dns_timeout
        lookups = {"cname_chain": self.cname_chain(host.name, deadline)}
        if self.cfg.dns_records:
            lookups |= {
                "a_records": self.records(host.name, "A", deadline),
                "aaaa_records": self.records(host.name, "AAAA", deadline),
                # NS of the registrable domain only; delegated subdomains' own name servers are not looked up.
                "ns_records": self.records(host.registrable, "NS", deadline),
            }
        return dict(zip(lookups, await asyncio.gather(*lookups.values())))

    async def build(self, host: Host) -> dict[str, Any]:
        return {
            "host": host.name,
            "registrable_domain": host.registrable,
            "tld": host.tld,
            "lexical": lexical.features(host),
            **await self.dns_facts(host),
            "household_policy": self.household_policy,
        }


def _cost(response: Any) -> float | None:
    """OpenRouter adds usage.cost to each answer; the SDK's model drops it."""
    try:
        cost = response.raw_http_response.json().get("usage", {}).get("cost")
    except Exception:
        return None
    return float(cost) if isinstance(cost, (int, float)) else None


def to_answer(response: Any) -> JevAnswer:
    """Turn the SDK's SystemOneResponse into a JevAnswer."""
    category = dict(response.choices["category"].probabilities)
    risk = {int(k): float(v) for k, v in response.scores["risk"].probabilities.items()}
    block = float(response.nouls["block"].noul)
    usage = response.usage
    return JevAnswer(
        category=category,
        risk=risk,
        block=block,
        model=response.model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost=_cost(response),
    )


class TypeSafeJev:
    def __init__(self, cfg: JevConfig, api_key: str, **client_kwargs: Any) -> None:
        from typesafe_sdk import AsyncTypeSafeClient, RetryPolicy

        p = cfg.active
        self.provider = cfg.provider
        self._client = AsyncTypeSafeClient(
            api_key=api_key,
            base_url=p.base_url or None,
            model=p.model or None,
            timeout=cfg.timeout,
            # The service has its own budget and circuit breaker; a retry would land too late.
            retry=RetryPolicy(max_retries=0),
            **client_kwargs,
        )

    async def ask(self, facts: dict[str, Any]) -> JevAnswer:
        response = await self._client.system_one(state=facts, questions=QUESTIONS)
        return to_answer(response)

    async def aclose(self) -> None:
        await self._client.aclose()


def make_jev(cfg: JevConfig, env: Mapping[str, str] = os.environ) -> TypeSafeJev | None:
    """The configured provider's client, or None when its API key isn't set."""
    key = env.get(cfg.active.key_env, "").strip()
    if not key:
        log.error("jev key not set: every new domain fails open", key_env=cfg.active.key_env,
                  hint="put the key in /etc/sentrypi/secrets.env")
        return None
    return TypeSafeJev(cfg, key)
