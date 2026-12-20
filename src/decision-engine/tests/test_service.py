import asyncio
import io
import json
import logging
import re

import pytest
import structlog
from engine_fakes import ADS, FakeJev, test_config as make_config

from sentrypi_decision_engine import logs
from sentrypi_decision_engine.decider import Decider
from sentrypi_decision_engine.service import api_app, page_app


@pytest.fixture
def json_logs():
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    stream = io.StringIO()
    logs.configure(stream)
    entries = lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    yield lambda: [e for e in entries() if e["logger"] != "aiohttp.access"]
    structlog.reset_defaults()
    root.handlers, root.level = saved


async def client_for(aiohttp_client, tmp_path, jev=None, page=False):
    cfg = make_config(tmp_path)
    decider = Decider(cfg, jev if jev is not None else FakeJev({"ads.example.com": ADS}))
    app = page_app(cfg, decider) if page else api_app(cfg, decider)
    return await aiohttp_client(app), decider


async def test_decide_json(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path)
    r = await client.get("/v1/decide", params={"domain": "ads.example.com"})
    assert r.status == 200
    body = await r.json()
    assert body["verdict"] == "block" and body["source"] == "jev" and body["cached"] is False
    assert body["tag"].startswith("jev:block:") and body["ttl_seconds"] == 604800
    assert re.fullmatch(r"[0-9a-f]{16}", body["req_id"]) and r.headers["X-Request-ID"] == body["req_id"]
    r = await client.get("/v1/decide", params={"domain": "ads.example.com"})
    assert (await r.json())["cached"] is True


async def test_decide_honours_a_sane_request_id(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path)
    r = await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "abc.DEF_12-3"})
    assert r.headers["X-Request-ID"] == "abc.DEF_12-3" and (await r.json())["req_id"] == "abc.DEF_12-3"


@pytest.mark.parametrize("bad", ["", "x" * 65, "a b", "a\\nb", 'x"}', "é"])
async def test_decide_replaces_an_unsafe_request_id(aiohttp_client, tmp_path, json_logs, bad):
    client, _ = await client_for(aiohttp_client, tmp_path)
    r = await client.get("/v1/decide", params={"domain": "ok.example.com"}, headers={"X-Request-ID": bad})
    req_id = (await r.json())["req_id"]
    assert re.fullmatch(r"[0-9a-f]{16}", req_id) and r.headers["X-Request-ID"] == req_id
    assert {e["req_id"] for e in json_logs()} == {req_id}


async def test_decide_logs_one_json_event_with_the_request_id(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path)
    await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "r1"})
    await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "r2"})
    first, second = [e for e in json_logs() if e["event"] == "decide"]
    assert first["event"] == "decide" and first["level"] == "info"
    assert first["logger"] == "sentrypi_decision_engine.service"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z", first["timestamp"])
    assert {k: first[k] for k in ("req_id", "domain", "verdict", "source", "cached", "status")} == {
        "req_id": "r1", "domain": "ads.example.com", "verdict": "block", "source": "jev", "cached": False,
        "status": 200}
    assert first["tag"].startswith("jev:block:") and first["latency_ms"] >= 0
    assert second["req_id"] == "r2" and second["cached"] is True
    assert structlog.contextvars.get_contextvars() == {}


async def test_concurrent_requests_keep_their_own_request_ids(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev({"ads.example.com": ADS}, delay=0.05))
    domains = [f"site{i}.example.com" for i in range(8)] + ["ads.example.com"]

    async def get(i, domain):
        r = await client.get("/v1/decide", params={"domain": domain}, headers={"X-Request-ID": f"id-{i}"})
        return r.headers["X-Request-ID"], (await r.json())["req_id"]

    replies = await asyncio.gather(*(get(i, d) for i, d in enumerate(domains)))
    assert replies == [(f"id-{i}", f"id-{i}") for i in range(len(domains))]
    assert {e["domain"]: e["req_id"] for e in json_logs()} == {d: f"id-{i}" for i, d in enumerate(domains)}
    lines = [json.loads(x) for x in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert {x["host"]: x["req_id"] for x in lines} == {d: f"id-{i}" for i, d in enumerate(domains)}


async def test_a_late_jev_answer_keeps_the_request_id_that_asked(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev({"ads.example.com": ADS}, delay=0.3))
    r = await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "late-1"})
    assert (await r.json())["tag"] == "failopen:timeout"
    await client.get("/v1/decide", params={"domain": "ads.example.com"}, headers={"X-Request-ID": "other"})
    await asyncio.sleep(0.4)
    (line,) = [json.loads(x) for x in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert line["req_id"] == "late-1" and line["verdict"] == "block"
    first, second = [e for e in json_logs() if e["event"] == "decide"]
    assert (first["req_id"], first["level"], first["tag"]) == ("late-1", "warning", "failopen:timeout")
    assert second["req_id"] == "other"


async def test_jev_failures_are_logged_with_the_request_id(aiohttp_client, tmp_path, json_logs):
    client, _ = await client_for(aiohttp_client, tmp_path, jev=FakeJev(error=RuntimeError("boom")))
    await client.get("/v1/decide", params={"domain": "x.example.com"}, headers={"X-Request-ID": "e1"})
    failed, decided = json_logs()
    assert failed["event"] == "jev failed" and failed["req_id"] == "e1" and failed["error"] == "RuntimeError: boom"
    assert decided["event"] == "decide" and decided["tag"] == "failopen:RuntimeError"


async def test_standard_logging_records_come_out_as_the_same_json(json_logs):
    logging.getLogger("aiohttp.server").error("bad %s", "thing")
    (entry,) = json_logs()
    assert entry["event"] == "bad thing" and entry["level"] == "error" and entry["logger"] == "aiohttp.server"
    assert entry["timestamp"].endswith("Z")


async def test_decide_needs_a_domain(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path)
    assert (await client.get("/v1/decide")).status == 400


async def test_forget(aiohttp_client, tmp_path):
    client, decider = await client_for(aiohttp_client, tmp_path)
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    r = await client.post("/v1/forget", params={"domain": "example.com"})
    assert (await r.json()) == {"domain": "example.com", "removed": 1}
    assert len(decider.cache) == 0
    assert (await client.post("/v1/forget", params={"domain": "no spaces"})).status == 400


async def test_healthz_and_metrics(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path)
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    h = await (await client.get("/healthz")).json()
    assert h["status"] == "ok" and h["breaker"] == "closed" and h["provider"] == "openrouter"
    text = await (await client.get("/metrics")).text()
    assert 'sentrypi_decisions_total{source="jev",verdict="block",cached="false"} 1' in text
    assert "sentrypi_cache_misses_total 1" in text


async def test_block_page_explains_and_escapes(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path)
    await client.get("/v1/decide", params={"domain": "ads.example.com"})
    r = await client.get("/blocked/ai", params={"d": "ads.example.com"})
    html = await r.text()
    assert r.status == 403
    assert "Advertising or tracking" in html and "allow list" in html
    assert "<button" not in html and "<form" not in html
    r = await client.get("/blocked/list", params={"d": "<script>alert(1)</script>"})
    html = await r.text()
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert "blocklists" in html


async def test_ip_block_page_points_at_the_ip_allow_list(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path, page=True)
    r = await client.get("/blocked/ip", params={"d": "203.0.113.7"})
    html = await r.text()
    assert r.status == 403
    assert "<code>203.0.113.7</code>" in html
    assert "by its IP address" in html and "to the IP allow list" in html


async def test_lan_app_serves_only_the_block_page(aiohttp_client, tmp_path):
    client, _ = await client_for(aiohttp_client, tmp_path, page=True)
    assert (await client.get("/blocked/list", params={"d": "x.com"})).status == 403
    assert (await client.get("/v1/decide", params={"domain": "x.com"})).status == 404
    assert (await client.post("/v1/forget", params={"domain": "x.com"})).status == 404
    assert (await client.get("/metrics")).status == 404


def test_cli_help_and_bad_config(tmp_path):
    from click.testing import CliRunner

    from sentrypi_decision_engine.cli import main

    r = CliRunner().invoke(main, ["serve", "--help"])
    assert r.exit_code == 0 and "--config" in r.output
    cfg = tmp_path / "config.toml"
    cfg.write_text("[jev]\nprovider = 3\n")
    r = CliRunner().invoke(main, ["serve", "--config", str(cfg)])
    assert r.exit_code == 1
    assert "provider" in r.output
