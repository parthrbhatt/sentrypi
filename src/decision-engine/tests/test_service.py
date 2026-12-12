from engine_fakes import ADS, FakeJev, test_config as make_config

from sentrypi_decision_engine.decider import Decider
from sentrypi_decision_engine.service import api_app, page_app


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
    r = await client.get("/v1/decide", params={"domain": "ads.example.com"})
    assert (await r.json())["cached"] is True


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
