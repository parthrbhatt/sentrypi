import json

import httpx2
import pytest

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
    f = Facts(FactsConfig(cname_lookup=False), "policy text")
    assert await f.build(normalise("a.b.example.org")) == {
        "host": "a.b.example.org", "registrable_domain": "example.org", "tld": "org",
        "cname_chain": [], "household_policy": "policy text",
    }
