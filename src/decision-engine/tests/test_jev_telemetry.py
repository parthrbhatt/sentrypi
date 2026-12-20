import asyncio
import copy
import json

import httpx2
import pytest
from engine_fakes import ADS, FakeJev, test_config as make_config

from sentrypi_decision_engine.decider import Decider
from sentrypi_decision_engine.jev import TypeSafeJev
from sentrypi_decision_engine.policy import JevAnswer

from sentrypi_common.config import parse

from test_jev import RESPONSE
from test_service import client_for, json_logs  # noqa: F401  (fixture)

PRICED_ADS = JevAnswer(ADS.category, ADS.risk, ADS.block, model=ADS.model, input_tokens=412,
                       output_tokens=3, cost=0.0000173)


def decision_lines(tmp_path):
    return [json.loads(x) for x in (tmp_path / "decisions.jsonl").read_text().splitlines()]


def jev_events(entries):
    return [e for e in entries if e["event"] in ("jev", "jev failed")]


async def test_jev_answer_logs_its_telemetry_under_the_request_id(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev({"ads.example.com": PRICED_ADS}))
    await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "t1"})
    (jev,) = jev_events(json_logs())
    assert jev["level"] == "info" and jev["req_id"] == "t1"
    assert {k: jev[k] for k in ("domain", "provider", "model", "verdict", "rule", "input_tokens",
                                "output_tokens", "cost", "late")} == {
        "domain": "ads.example.com", "provider": "fake", "model": "typesafe/jev-1.14", "verdict": "block",
        "rule": "category", "input_tokens": 412, "output_tokens": 3, "cost": 0.0000173, "late": False}
    assert jev["tag"].startswith("jev:block:") and jev["latency_ms"] >= 0
    (line,) = decision_lines(tmp_path)
    assert (line["req_id"], line["cost"], line["late"], line["input_tokens"]) == ("t1", 0.0000173, False, 412)


async def test_cost_the_provider_does_not_report_is_logged_as_null(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev({"ads.example.com": ADS}))
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    (jev,) = jev_events(json_logs())
    assert "cost" in jev and jev["cost"] is None
    (line,) = decision_lines(tmp_path)
    assert "cost" in line and line["cost"] is None


async def test_cache_hits_log_no_jev_line(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path)
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    assert len(jev_events(json_logs())) == 1
    assert [e["cached"] for e in json_logs() if e["event"] == "decide"] == [False, True]


async def test_a_late_answer_is_logged_as_late_under_the_request_that_asked(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev({"slow.example.com": PRICED_ADS}, delay=0.3))
    r = await client.get("/v1/decide", params={"domain": "slow.example.com"}, headers={"X-Request-ID": "late-1"})
    assert (await r.json())["tag"] == "failopen:timeout"
    await asyncio.sleep(0.4)
    (jev,) = jev_events(json_logs())
    assert (jev["req_id"], jev["late"], jev["verdict"], jev["cost"]) == ("late-1", True, "block", 0.0000173)
    assert jev["latency_ms"] >= 300
    (line,) = decision_lines(tmp_path)
    assert (line["req_id"], line["late"]) == ("late-1", True)
    decided = [e for e in json_logs() if e["event"] == "decide"]
    assert (decided[0]["req_id"], decided[0]["tag"]) == ("late-1", "failopen:timeout")


async def test_a_jev_error_logs_its_latency(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev(error=RuntimeError("boom")))
    await client.get("/v1/decide", params={"domain": "x.example.com"}, headers={"X-Request-ID": "e1"})
    (failed,) = jev_events(json_logs())
    assert (failed["req_id"], failed["level"], failed["late"]) == ("e1", "warning", False)
    assert failed["latency_ms"] >= 0
    assert not (tmp_path / "decisions.jsonl").exists()


async def test_a_jev_call_past_its_timeout_is_logged_as_a_late_failure(aiohttp_client, tmp_path, json_logs):
    client, decider = await client_for(aiohttp_client, tmp_path, jev=FakeJev(delay=2.0))
    await client.get("/v1/decide", params={"domain": "hang.example.com"}, headers={"X-Request-ID": "h1"})
    await asyncio.sleep(0.6)
    (failed,) = jev_events(json_logs())
    assert (failed["req_id"], failed["late"]) == ("h1", True)
    assert failed["error"].startswith("TimeoutError") and failed["latency_ms"] >= 500
    assert decider.metrics.jev_calls["error"] == 1


async def test_shared_jev_call_is_logged_once_under_the_request_that_started_it(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev(delay=0.05))
    await asyncio.gather(*(client.get("/v1/decide", params={"domain": "same.example.com"},
                                     headers={"X-Request-ID": f"s{i}"}) for i in range(3)))
    (jev,) = jev_events(json_logs())
    assert jev["req_id"] == "s0" and jev["late"] is False
    assert {e["req_id"] for e in json_logs() if e["event"] == "decide"} == {"s0", "s1", "s2"}


def _sdk_answer(body):
    return TypeSafeJev(parse({}).jev, "placeholder",
                       transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json=body)))


async def test_sdk_cost_comes_from_the_providers_usage(tmp_path):
    jev = _sdk_answer(RESPONSE)
    a = await jev.ask({"host": "ads.example.com"})
    await jev.aclose()
    assert a.cost == 0.0000173
    d = Decider(make_config(tmp_path), FakeJev(default=a))
    await d.decide("ads.example.com")
    assert decision_lines(tmp_path)[0]["cost"] == 0.0000173


async def test_sdk_without_a_reported_cost_gives_none():
    body = copy.deepcopy(RESPONSE)
    del body["usage"]["cost"]
    jev = _sdk_answer(body)
    a = await jev.ask({"host": "ads.example.com"})
    await jev.aclose()
    assert a.cost is None and a.input_tokens == 412


async def test_sdk_with_a_non_numeric_cost_gives_none():
    body = copy.deepcopy(RESPONSE)
    body["usage"]["cost"] = "free"
    jev = _sdk_answer(body)
    a = await jev.ask({"host": "ads.example.com"})
    await jev.aclose()
    assert a.cost is None
