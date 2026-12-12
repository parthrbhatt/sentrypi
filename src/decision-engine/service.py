"""The decision engine's HTTP API: `sentrypi-decision-engine serve`.

Listens on 127.0.0.1:8080 for the API, and on the Pi's LAN address for the block page only.

    GET  /v1/decide?domain=…   the decision as JSON (the helper calls this)
    POST /v1/forget?domain=…   drop the cached decision for a domain and its subdomains
    GET  /healthz              up, and whether the circuit breaker is open
    GET  /metrics              Prometheus counters
    GET  /blocked/list?d=…     block page for a list block (also on the LAN address)
    GET  /blocked/ai?d=…       block page for a Jev block (also on the LAN address)
    GET  /blocked/ip?d=…       block page for a visit by bare IP address (also on the LAN address)
"""

import asyncio
import contextlib
import logging
import signal

from aiohttp import web

from sentrypi_decision_engine import blockpage
from sentrypi_common.config import Config
from sentrypi_decision_engine.decider import Decider
from sentrypi_common.normalise import normalise

log = logging.getLogger(__name__)

DECIDER = web.AppKey("decider", Decider)
CONFIG = web.AppKey("config", Config)


async def decide(request: web.Request) -> web.Response:
    domain = request.query.get("domain")
    if domain is None:
        return web.json_response({"error": "domain is required"}, status=400)
    decider = request.app[DECIDER]
    d, cached = await decider.decide(domain)
    decider.metrics.decided(d.source, d.verdict, cached, d.tag)
    return web.json_response(d.as_json(cached))


async def forget(request: web.Request) -> web.Response:
    domain = request.query.get("domain", "")
    try:
        name = normalise(domain).name
    except ValueError:
        return web.json_response({"error": "not a valid domain"}, status=400)
    removed = request.app[DECIDER].cache.forget(name)
    return web.json_response({"domain": name, "removed": removed})


async def healthz(request: web.Request) -> web.Response:
    decider = request.app[DECIDER]
    return web.json_response({
        "status": "ok",
        "breaker": "open" if decider.breaker.is_open() else "closed",
        "jev": "configured" if decider.jev is not None else "no API key",
        "provider": request.app[CONFIG].jev.provider,
        "cache_entries": len(decider.cache),
    })


async def metrics(request: web.Request) -> web.Response:
    decider = request.app[DECIDER]
    text = decider.metrics.render(len(decider.cache), decider.breaker.is_open())
    return web.Response(text=text, content_type="text/plain", charset="utf-8")


async def blocked(request: web.Request) -> web.Response:
    kind = request.match_info.get("kind", "")
    raw = request.query.get("d", "")
    try:
        domain = normalise(raw).name
    except ValueError:
        domain = raw
    allow_list = "allow list"
    if kind == "list":
        reason = blockpage.LIST_REASON
    elif kind == "ip":
        reason, allow_list = blockpage.IP_REASON, "IP allow list"
    else:
        cached = request.app[DECIDER].cache.get(domain)
        reason = cached.reason if cached is not None and cached.verdict == "block" else blockpage.UNKNOWN_REASON
    html = blockpage.render(domain or "this site", reason, allow_list)
    return web.Response(text=html, content_type="text/html", charset="utf-8", status=403,
                        headers={"Cache-Control": "no-store"})


def _add_block_routes(app: web.Application) -> None:
    app.router.add_get("/blocked", blocked)
    app.router.add_get("/blocked/{kind:list|ai|ip}", blocked)


def api_app(cfg: Config, decider: Decider) -> web.Application:
    app = web.Application()
    app[CONFIG] = cfg
    app[DECIDER] = decider
    app.router.add_get("/v1/decide", decide)
    app.router.add_post("/v1/forget", forget)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/metrics", metrics)
    _add_block_routes(app)
    return app


def page_app(cfg: Config, decider: Decider) -> web.Application:
    """What the LAN can reach: the block page and nothing else."""
    app = web.Application()
    app[CONFIG] = cfg
    app[DECIDER] = decider
    _add_block_routes(app)
    return app


def _split(addr: str) -> tuple[str, int]:
    host, _, port = addr.rpartition(":")
    return host.strip("[]"), int(port)


async def _save_periodically(cfg: Config, decider: Decider) -> None:
    while True:
        await asyncio.sleep(cfg.cache.save_interval)
        _save(cfg, decider)


def _save(cfg: Config, decider: Decider) -> None:
    if not cfg.cache.path:
        return
    try:
        n = decider.cache.save(cfg.cache.path)
        log.info("saved %d cached decisions", n)
    except Exception as e:
        log.warning("can't save the cache to %s: %s", cfg.cache.path, e)


async def run(cfg: Config, decider: Decider) -> None:
    if cfg.cache.path:
        try:
            log.info("loaded %d cached decisions", decider.cache.load(cfg.cache.path))
        except Exception as e:
            log.warning("can't load the cache from %s: %s", cfg.cache.path, e)

    runners = []
    host, port = _split(cfg.listen.api)
    api = web.AppRunner(api_app(cfg, decider), access_log=None)
    await api.setup()
    await web.TCPSite(api, host, port).start()
    runners.append(api)
    log.info("API on %s:%d", host, port)
    if cfg.listen.block_page:
        host, port = _split(cfg.listen.block_page)
        page = web.AppRunner(page_app(cfg, decider), access_log=None)
        await page.setup()
        await web.TCPSite(page, host, port).start()
        runners.append(page)
        log.info("block page on %s:%d", host, port)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    saver = asyncio.create_task(_save_periodically(cfg, decider))
    try:
        await stop.wait()
    finally:
        saver.cancel()
        for r in runners:
            await r.cleanup()
        await decider.aclose()
        _save(cfg, decider)


def main(cfg: Config) -> None:
    from sentrypi_decision_engine.jev import make_jev

    decider = Decider(cfg, make_jev(cfg.jev))
    log.info("Jev provider: %s (%s)", cfg.jev.provider, cfg.jev.active.model or "SDK default model")
    asyncio.run(run(cfg, decider))
