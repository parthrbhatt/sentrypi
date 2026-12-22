import asyncio
import json
import time

import dns.exception
import dns.rdata
import dns.resolver
import httpx2
import pytest
from structlog.testing import capture_logs

from sentrypi_common.config import FactsConfig, parse
from sentrypi_decision_engine.jev import QUESTIONS, Facts, TypeSafeJev, make_jev
from sentrypi_common.normalise import normalise

RESPONSE = {
    "model": "typesafe/jev-1.14",
    "usage": {"input_tokens": 412, "output_tokens": 3, "cost": 0.0000173},
    "answers": {
        "category": {"type": "choice", "choice": "ads_tracking", "confidence": 0.9,
                     "probabilities": {"general": 0.05, "infrastructure": 0.02, "ads_tracking": 0.9,
                                       "malware_phishing": 0.03, "adult": 0.0, "gambling": 0.0}},
        "risk": {"type": "score", "score": 0.6, "confidence": 0.8,
                 "legend": {"0": "a", "1": "b", "2": "c", "3": "d"},
                 "probabilities": {"0": 0.5, "1": 0.4, "2": 0.08, "3": 0.02}},
        "block": {"type": "noul", "noul": 0.93},
    },
}


def _body(request: httpx2.Request) -> dict:
    raw = request.content
    if request.headers.get("content-encoding") == "zstd":
        from compression import zstd

        raw = zstd.decompress(raw)
    return json.loads(raw)


async def test_ask_goes_through_the_sdk_to_the_configured_provider():
    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = _body(request)
        return httpx2.Response(200, json=RESPONSE)

    cfg = parse({}).jev
    jev = TypeSafeJev(cfg, "sk-or-test-placeholder", transport=httpx2.MockTransport(handler))
    facts = {"host": "ads.example.com", "registrable_domain": "example.com", "tld": "com",
             "cname_chain": [], "household_policy": "p"}
    a = await jev.ask(facts)
    await jev.aclose()

    assert seen["url"] == "https://openrouter.ai/api/v1/systemone"
    assert seen["auth"] == "Bearer sk-or-test-placeholder"
    assert seen["body"]["model"] == "typesafe/jev-1.14"
    assert seen["body"]["state"] == facts
    assert set(seen["body"]["questions"]) == set(QUESTIONS)
    assert a.category["ads_tracking"] == 0.9
    assert a.risk == {0: 0.5, 1: 0.4, 2: 0.08, 3: 0.02}
    assert a.block == 0.93
    assert (a.model, a.input_tokens, a.output_tokens, a.cost) == ("typesafe/jev-1.14", 412, 3, 0.0000173)


async def test_provider_errors_raise():
    jev = TypeSafeJev(parse({}).jev, "k", transport=httpx2.MockTransport(lambda r: httpx2.Response(500, json={})))
    with pytest.raises(Exception):
        await jev.ask({"host": "x.com"})
    await jev.aclose()


def test_make_jev_without_key_returns_none():
    assert make_jev(parse({}).jev, env={}) is None
    assert make_jev(parse({}).jev, env={"OPENROUTER_API_KEY": "  "}) is None


async def test_make_jev_uses_the_active_providers_key():
    jev = make_jev(parse({"jev": {"provider": "vercel"}}).jev, env={"AI_GATEWAY_API_KEY": "placeholder"})
    assert jev is not None and jev.provider == "vercel"
    await jev.aclose()


async def test_facts_without_dns():
    f = Facts(FactsConfig(cname_lookup=False), "policy text", resolver=MockResolver({}))
    facts = await f.build(normalise("a.b.example.org"))
    assert facts == {
        "host": "a.b.example.org", "registrable_domain": "example.org", "tld": "org",
        "lexical": facts["lexical"], "cname_chain": [], "household_policy": "policy text",
    }
    assert facts["lexical"]["subdomain_depth"] == 2
    assert f.resolver.queries == []


class MockResolver:
    """Answers from a table of (name, type) -> records, an exception, or a delay in seconds."""

    def __init__(self, table: dict[tuple[str, str], list[str] | Exception | float]) -> None:
        self.table = table
        self.queries: list[tuple[str, str]] = []

    async def resolve(self, name: str, rdtype: str, lifetime: float | None = None) -> list:
        self.queries.append((name, rdtype))
        entry = self.table.get((name, rdtype), dns.resolver.NoAnswer())
        if isinstance(entry, float):
            await asyncio.sleep(entry)
            raise AssertionError("should have timed out")
        if isinstance(entry, Exception):
            raise entry
        return [dns.rdata.from_text("IN", rdtype, text) for text in entry]


DNS = {
    ("www.shop.example", "CNAME"): ["shop.cdn.example."],
    ("shop.cdn.example", "CNAME"): ["edge.cdn.example."],
    ("www.shop.example", "A"): ["93.184.215.14", "8.8.4.4", "93.184.215.14", "8.8.8.8"],
    ("www.shop.example", "AAAA"): ["2606:4700:4700::1111"],
    ("shop.example", "NS"): ["NS2.Dns.example.", "ns1.dns.example.", "ns1.dns.example."],
}


def _facts(table, **cfg) -> Facts:
    return Facts(FactsConfig(**cfg), "p", resolver=MockResolver(table))


async def test_dns_facts_are_looked_up_and_tidied():
    facts = await _facts(DNS).build(normalise("www.shop.example"))
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]
    assert facts["a_records"] == ["8.8.4.4", "8.8.8.8", "93.184.215.14"]
    assert facts["aaaa_records"] == ["2606:4700:4700::1111"]
    assert facts["ns_records"] == ["ns1.dns.example", "ns2.dns.example"]
    assert list(facts) == ["host", "registrable_domain", "tld", "lexical", "cname_chain",
                           "a_records", "aaaa_records", "ns_records", "household_policy"]


async def test_ns_is_asked_of_the_registrable_domain():
    f = _facts(DNS)
    await f.build(normalise("www.shop.example"))
    assert ("shop.example", "NS") in f.resolver.queries
    assert ("www.shop.example", "NS") not in f.resolver.queries


async def test_record_lists_are_capped():
    table = {("many.example", "A"): [f"8.8.8.{i}" for i in range(10, 0, -1)]}
    facts = await _facts(table).build(normalise("many.example"))
    assert facts["a_records"] == ["8.8.8.1", "8.8.8.2", "8.8.8.3", "8.8.8.4"]


async def test_private_addresses_are_left_out():
    table = {("nas.example", "A"): ["192.168.1.5", "10.0.0.1", "127.0.0.1", "8.8.8.8"],
             ("nas.example", "AAAA"): ["fd00::5", "fe80::1"]}
    facts = await _facts(table).build(normalise("nas.example"))
    assert facts["a_records"] == ["8.8.8.8"]
    assert facts["aaaa_records"] == []


@pytest.mark.parametrize("error", [dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer(),
                                   dns.resolver.NoNameservers(), TimeoutError(), dns.exception.DNSException(),
                                   RuntimeError("bug")])
async def test_one_failing_lookup_keeps_the_others(error):
    facts = await _facts(DNS | {("www.shop.example", "A"): error}).build(normalise("www.shop.example"))
    assert facts["a_records"] == []
    assert facts["aaaa_records"] == ["2606:4700:4700::1111"]
    assert facts["ns_records"] == ["ns1.dns.example", "ns2.dns.example"]
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]


def _warnings(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e["log_level"] == "warning"]


DNSPYTHON_TIMEOUTS = [dns.resolver.LifetimeTimeout(timeout=0.1, errors={}), dns.exception.Timeout(timeout=0.1)]


@pytest.mark.parametrize("timeout", [*DNSPYTHON_TIMEOUTS, 5.0])
@pytest.mark.parametrize("key", [("www.shop.example", "A"), ("www.shop.example", "AAAA"), ("shop.example", "NS")])
async def test_record_timeout_logs_a_warning(key, timeout):
    with capture_logs() as logs:
        facts = await _facts(DNS | {key: timeout}, dns_timeout=0.1).build(normalise("www.shop.example"))
    assert _warnings(logs) == [{"event": "dns lookup timed out", "log_level": "warning",
                                "domain": key[0], "rdtype": key[1], "timeout": 0.1}]
    assert facts[f"{key[1].lower()}_records"] == []
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]


@pytest.mark.parametrize("timeout", [*DNSPYTHON_TIMEOUTS, 5.0])
async def test_a_cname_timeout_logs_a_warning_naming_the_hop_and_keeps_the_partial_chain(timeout):
    with capture_logs() as logs:
        facts = await _facts(DNS | {("edge.cdn.example", "CNAME"): timeout}, dns_timeout=0.1).build(
            normalise("www.shop.example"))
    assert _warnings(logs) == [{"event": "dns lookup timed out", "log_level": "warning",
                                "domain": "edge.cdn.example", "rdtype": "CNAME", "timeout": 0.1}]
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]
    assert facts["a_records"] == ["8.8.4.4", "8.8.8.8", "93.184.215.14"]


@pytest.mark.parametrize("miss", [dns.resolver.NXDOMAIN(), dns.resolver.NoAnswer(), dns.resolver.NoNameservers()])
async def test_dns_misses_log_nothing(miss):
    with capture_logs() as logs:
        facts = await _facts({k: miss for k in DNS}).build(normalise("www.shop.example"))
    assert logs == []
    assert [facts[k] for k in ("cname_chain", "a_records", "aaaa_records", "ns_records")] == [[], [], [], []]


@pytest.mark.parametrize("error", [dns.exception.DNSException(), RuntimeError("bug")])
async def test_unexpected_lookup_errors_log_at_debug(error):
    with capture_logs() as logs:
        facts = await _facts(DNS | {("shop.example", "NS"): error}).build(normalise("www.shop.example"))
    assert logs == [{"event": "dns lookup failed", "log_level": "debug",
                     "domain": "shop.example", "rdtype": "NS", "error": type(error).__name__}]
    assert facts["ns_records"] == []


async def test_nxdomain_everywhere_gives_empty_lists():
    facts = await _facts({k: dns.resolver.NXDOMAIN() for k in DNS}).build(normalise("www.shop.example"))
    assert [facts[k] for k in ("cname_chain", "a_records", "aaaa_records", "ns_records")] == [[], [], [], []]


async def test_lookups_run_in_parallel_within_dns_timeout():
    slow = {("www.shop.example", t): 5.0 for t in ("A", "AAAA")} | {("shop.example", "NS"): 5.0}
    table = DNS | slow | {("edge.cdn.example", "CNAME"): 5.0}
    start = time.monotonic()
    facts = await _facts(table, dns_timeout=0.1).build(normalise("www.shop.example"))
    assert time.monotonic() - start < 0.2
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]
    assert facts["a_records"] == facts["aaaa_records"] == facts["ns_records"] == []


async def test_one_slow_lookup_doesnt_lose_the_fast_ones():
    start = time.monotonic()
    facts = await _facts(DNS | {("shop.example", "NS"): 5.0}, dns_timeout=0.1).build(normalise("www.shop.example"))
    assert time.monotonic() - start < 0.2
    assert facts["ns_records"] == []
    assert facts["a_records"] == ["8.8.4.4", "8.8.8.8", "93.184.215.14"]


async def test_dns_records_off_keeps_only_the_cname_chain():
    f = _facts(DNS, dns_records=False)
    facts = await f.build(normalise("www.shop.example"))
    assert facts["cname_chain"] == ["shop.cdn.example", "edge.cdn.example"]
    assert not {"a_records", "aaaa_records", "ns_records"} & set(facts)
    assert {t for _, t in f.resolver.queries} == {"CNAME"}


async def test_cname_lookup_off_turns_off_every_lookup():
    f = _facts(DNS, cname_lookup=False, dns_records=True)
    facts = await f.build(normalise("www.shop.example"))
    assert not {"a_records", "aaaa_records", "ns_records"} & set(facts)
    assert f.resolver.queries == []
