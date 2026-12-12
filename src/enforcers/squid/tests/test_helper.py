import asyncio
import subprocess
import sys

import pytest
from aiohttp import web

from sentrypi_squid_enforcer.helper import Helper, failopen_reply, format_reply, parse_line


def test_parse_line():
    assert parse_line("7 www.example.com") == ("7", "www.example.com")
    assert parse_line("8 b%C3%BCcher.de extra") == ("8", "bücher.de")
    assert parse_line("example.com") == (None, "example.com")
    assert parse_line("9") == ("9", "")
    assert parse_line("") == (None, "")


def test_format_reply():
    block = {"verdict": "block", "tag": "jev:block:0.93", "reason": "Ad tracker"}
    assert format_reply("8", block) == "8 OK log=jev:block:0.93 message=Ad%20tracker"
    assert format_reply("7", {"verdict": "allow", "tag": "jev:allow:0.90"}) == "7 ERR log=jev:allow:0.90"
    assert format_reply(None, {"verdict": "allow", "tag": "a b"}) == "ERR log=a%20b"
    assert failopen_reply("3", "refused") == "3 ERR log=failopen:refused"


async def fake_service(aiohttp_server, behaviour):
    async def decide(request):
        return await behaviour(request.query["domain"])

    app = web.Application()
    app.router.add_get("/v1/decide", decide)
    return await aiohttp_server(app)


async def run_helper(url, lines, **kw):
    out: list[str] = []
    reader = asyncio.StreamReader()
    for line in lines:
        reader.feed_data((line + "\n").encode())
    reader.feed_eof()
    await Helper(url, write=out.append, **kw).run(reader)
    return out


async def test_answers_ok_for_block_and_err_for_allow_out_of_order(aiohttp_server):
    async def behaviour(domain):
        if domain == "slow.example":
            await asyncio.sleep(0.2)
        verdict = "block" if domain.startswith("ads.") else "allow"
        return web.json_response({"verdict": verdict, "tag": f"jev:{verdict}:0.90", "reason": "Ad tracker"})

    server = await fake_service(aiohttp_server, behaviour)
    out = await run_helper(str(server.make_url("")), ["1 slow.example", "2 ads.tracker.example", "3 news.example"])
    assert out[-1] == "1 ERR log=jev:allow:0.90"
    assert set(out) == {"1 ERR log=jev:allow:0.90", "2 OK log=jev:block:0.90 message=Ad%20tracker",
                        "3 ERR log=jev:allow:0.90"}


@pytest.mark.parametrize(
    ("respond", "tag"),
    [
        (lambda: web.json_response({"nope": 1}), "failopen:badreply"),
        (lambda: web.Response(text="not json"), "failopen:badreply"),
        (lambda: web.json_response({}, status=500), "failopen:http500"),
    ],
)
async def test_bad_replies_fail_open(aiohttp_server, respond, tag):
    async def behaviour(domain):
        return respond()

    server = await fake_service(aiohttp_server, behaviour)
    assert await run_helper(str(server.make_url("")), ["5 x.example"]) == [f"5 ERR log={tag}"]


async def test_slow_service_fails_open_within_the_deadline(aiohttp_server):
    async def behaviour(domain):
        await asyncio.sleep(1)
        return web.json_response({"verdict": "block", "tag": "t", "reason": "r"})

    server = await fake_service(aiohttp_server, behaviour)
    out = await run_helper(str(server.make_url("")), ["4 x.example"], timeout=0.2)
    assert out == ["4 ERR log=failopen:timeout"]


async def test_service_down_fails_open_as_refused(unused_tcp_port):
    out = await run_helper(f"http://127.0.0.1:{unused_tcp_port}", ["6 x.example", "7"])
    assert sorted(out) == ["6 ERR log=failopen:refused", "7 ERR log=failopen:badline"]


async def test_test_delay_slows_each_answer(aiohttp_server):
    async def behaviour(domain):
        return web.json_response({"verdict": "allow", "tag": "jev:allow:0.90"})

    server = await fake_service(aiohttp_server, behaviour)
    start = asyncio.get_running_loop().time()
    out = await run_helper(str(server.make_url("")), ["1 a.example"], timeout=0.2, test_delay=0.3)
    assert out == ["1 ERR log=jev:allow:0.90"]
    assert asyncio.get_running_loop().time() - start >= 0.3


async def test_chunked_reply(aiohttp_server):
    async def behaviour(domain):
        r = web.StreamResponse()
        r.enable_chunked_encoding()
        r.content_type = "application/json"
        await r.prepare(behaviour.request)
        await r.write(b'{"verdict": "block", ')
        await r.write(b'"tag": "jev:block:0.99", "reason": "Ads"}')
        await r.write_eof()
        return r

    async def decide(request):
        behaviour.request = request
        return await behaviour(request.query["domain"])

    app = web.Application()
    app.router.add_get("/v1/decide", decide)
    server = await aiohttp_server(app)
    out = await run_helper(str(server.make_url("")), ["2 ads.example"])
    assert out == ["2 OK log=jev:block:0.99 message=Ads"]


def test_rejects_an_address_that_is_not_http():
    with pytest.raises(ValueError):
        Helper("https://127.0.0.1:8080")


def test_helper_imports_nothing_heavy():
    """Squid restarts helpers on every reload, so the helper must start fast."""
    heavy = ["aiohttp", "typesafe_sdk", "pydantic", "httpx2", "sentrypi_common", "sentrypi_decision_engine"]
    code = (
        "import sys, sentrypi_squid_enforcer.cli, sentrypi_squid_enforcer.helper; "
        f"print([m for m in {heavy!r} if m in sys.modules])"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "[]"


def test_help_documents_the_options():
    from click.testing import CliRunner

    from sentrypi_squid_enforcer.cli import main

    r = CliRunner().invoke(main, ["--help"])
    assert r.exit_code == 0
    for option in ("--service", "--timeout", "--test-delay"):
        assert option in r.output


async def test_helper_process_speaks_the_squid_protocol(aiohttp_server):
    """The real `sentrypi-squid-enforcer` process, over stdin and stdout, as Squid runs it."""

    async def behaviour(domain):
        verdict = "block" if domain == "known-bad.example" else "allow"
        return web.json_response({"verdict": verdict, "tag": f"jev:{verdict}:0.95", "reason": "Bad"})

    server = await fake_service(aiohttp_server, behaviour)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sentrypi_squid_enforcer", "--service", str(server.make_url("")),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(proc.communicate(b"0 example.com\n1 known-bad.example\n"), timeout=20)
    assert sorted(out.decode().splitlines()) == ["0 ERR log=jev:allow:0.95", "1 OK log=jev:block:0.95 message=Bad"]
    assert proc.returncode == 0
