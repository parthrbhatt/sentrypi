import asyncio
import json
import re
import subprocess
import sys

import pytest
from aiohttp import web

from sentrypi_squid_enforcer import helper
from sentrypi_squid_enforcer.helper import Helper, failopen_reply, format_reply, parse_line

RID = "0123456789abcdef"
REPLY = re.compile(r"\d+ (OK|ERR) log=\S+( message=\S*)? req_id=[0-9a-f]{16}")


@pytest.fixture
def fixed_id(monkeypatch):
    monkeypatch.setattr(helper, "new_req_id", lambda: RID)


def test_parse_line():
    assert parse_line("7 www.example.com") == ("7", "www.example.com")
    assert parse_line("8 b%C3%BCcher.de extra") == ("8", "bücher.de")
    assert parse_line("example.com") == (None, "example.com")
    assert parse_line("9") == ("9", "")
    assert parse_line("") == (None, "")


def test_format_reply_keeps_log_and_message_and_adds_req_id():
    block = {"verdict": "block", "tag": "jev:block:0.93", "reason": "Ad tracker"}
    assert format_reply("8", block, RID) == f"8 OK log=jev:block:0.93 message=Ad%20tracker req_id={RID}"
    assert format_reply("7", {"verdict": "allow", "tag": "jev:allow:0.90"}, RID) == f"7 ERR log=jev:allow:0.90 req_id={RID}"
    assert format_reply(None, {"verdict": "allow", "tag": "a b"}, RID) == f"ERR log=a%20b req_id={RID}"
    assert failopen_reply("3", "refused", RID) == f"3 ERR log=failopen:refused req_id={RID}"


def test_request_ids_are_short_url_safe_and_unique():
    ids = {helper.new_req_id() for _ in range(1000)}
    assert len(ids) == 1000
    assert all(re.fullmatch(r"[0-9a-f]{16}", i) for i in ids)


async def fake_service(aiohttp_server, behaviour, seen=None):
    async def decide(request):
        if seen is not None:
            seen[request.query["domain"]] = request.headers.get("X-Request-ID")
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


async def test_answers_ok_for_block_and_err_for_allow_out_of_order(aiohttp_server, fixed_id):
    async def behaviour(domain):
        if domain == "slow.example":
            await asyncio.sleep(0.2)
        verdict = "block" if domain.startswith("ads.") else "allow"
        return web.json_response({"verdict": verdict, "tag": f"jev:{verdict}:0.90", "reason": "Ad tracker"})

    server = await fake_service(aiohttp_server, behaviour)
    out = await run_helper(str(server.make_url("")), ["1 slow.example", "2 ads.tracker.example", "3 news.example"])
    assert out[-1] == f"1 ERR log=jev:allow:0.90 req_id={RID}"
    assert set(out) == {f"1 ERR log=jev:allow:0.90 req_id={RID}",
                        f"2 OK log=jev:block:0.90 message=Ad%20tracker req_id={RID}",
                        f"3 ERR log=jev:allow:0.90 req_id={RID}"}


async def test_sends_each_lookup_its_own_request_id_and_hands_it_back(aiohttp_server):
    async def behaviour(domain):
        return web.json_response({"verdict": "block" if domain == "b.example" else "allow", "tag": "t", "reason": "r"})

    seen: dict[str, str] = {}
    server = await fake_service(aiohttp_server, behaviour, seen)
    out = await run_helper(str(server.make_url("")), ["1 a.example", "2 b.example"])
    replies = {line.split()[0]: line.rsplit("req_id=", 1)[1] for line in out}
    assert replies == {"1": seen["a.example"], "2": seen["b.example"]}
    assert seen["a.example"] != seen["b.example"]
    assert all(REPLY.fullmatch(line) for line in out)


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

    seen: dict[str, str] = {}
    server = await fake_service(aiohttp_server, behaviour, seen)
    out = await run_helper(str(server.make_url("")), ["5 x.example"])
    assert out == [f"5 ERR log={tag} req_id={seen['x.example']}"]


async def test_slow_service_fails_open_within_the_deadline(aiohttp_server, fixed_id):
    async def behaviour(domain):
        await asyncio.sleep(1)
        return web.json_response({"verdict": "block", "tag": "t", "reason": "r"})

    server = await fake_service(aiohttp_server, behaviour)
    out = await run_helper(str(server.make_url("")), ["4 x.example"], timeout=0.2)
    assert out == [f"4 ERR log=failopen:timeout req_id={RID}"]


async def test_service_down_fails_open_as_refused(unused_tcp_port, fixed_id):
    out = await run_helper(f"http://127.0.0.1:{unused_tcp_port}", ["6 x.example", "7"])
    assert sorted(out) == [f"6 ERR log=failopen:refused req_id={RID}", f"7 ERR log=failopen:badline req_id={RID}"]


async def test_test_delay_slows_each_answer(aiohttp_server, fixed_id):
    async def behaviour(domain):
        return web.json_response({"verdict": "allow", "tag": "jev:allow:0.90"})

    server = await fake_service(aiohttp_server, behaviour)
    start = asyncio.get_running_loop().time()
    out = await run_helper(str(server.make_url("")), ["1 a.example"], timeout=0.2, test_delay=0.3)
    assert out == [f"1 ERR log=jev:allow:0.90 req_id={RID}"]
    assert asyncio.get_running_loop().time() - start >= 0.3


async def test_chunked_reply(aiohttp_server, fixed_id):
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
    assert out == [f"2 OK log=jev:block:0.99 message=Ads req_id={RID}"]


def test_rejects_an_address_that_is_not_http():
    with pytest.raises(ValueError):
        Helper("https://127.0.0.1:8080")


def test_helper_imports_nothing_heavy():
    """Squid restarts helpers on every reload, so the helper must start fast."""
    heavy = ["aiohttp", "typesafe_sdk", "pydantic", "httpx2", "sentrypi_common", "sentrypi_decision_engine",
             "rich", "colorama", "better_exceptions"]
    code = (
        "import sys, sentrypi_squid_enforcer.cli, sentrypi_squid_enforcer.helper, sentrypi_squid_enforcer.logs; "
        f"print([m for m in {heavy!r} if m in sys.modules])"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert r.stdout.strip() == "[]"


def test_help_documents_the_options():
    from click.testing import CliRunner

    from sentrypi_squid_enforcer.cli import main

    r = CliRunner().invoke(main, ["--help"])
    assert r.exit_code == 0
    for option in ("--service", "--timeout", "--log-level", "--test-delay"):
        assert option in r.output


async def run_process(service, stdin, *args):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sentrypi_squid_enforcer", "--service", service, *args,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=20)
    assert proc.returncode == 0
    return out.decode().splitlines(), [json.loads(line) for line in err.decode().splitlines()]


async def decision_service(aiohttp_server):
    async def behaviour(domain):
        verdict = "block" if domain == "known-bad.example" else "allow"
        return web.json_response({"verdict": verdict, "source": "jev", "cached": False,
                                  "tag": f"jev:{verdict}:0.95", "reason": "Bad"})

    return await fake_service(aiohttp_server, behaviour)


def check_protocol(out):
    assert sorted(re.sub(r" req_id=\w+$", "", line) for line in out) == [
        "0 ERR log=jev:allow:0.95", "1 OK log=jev:block:0.95 message=Bad", "2 ERR log=failopen:badline"]
    assert all(REPLY.fullmatch(line) for line in out)


def reply_ids(out):
    return {line.split()[0]: line.rsplit("req_id=", 1)[1] for line in out}


STDIN = b"0 example.com\n1 known-bad.example\n2\n"


async def test_helper_process_speaks_the_squid_protocol_and_logs_only_fail_opens_by_default(aiohttp_server):
    """The real `sentrypi-squid-enforcer` process, over stdin and stdout, as Squid runs it."""
    server = await decision_service(aiohttp_server)
    out, logs = await run_process(str(server.make_url("")), STDIN)
    check_protocol(out)
    (entry,) = logs
    assert entry["event"] == "failopen" and entry["level"] == "warning" and entry["reason"] == "badline"
    assert entry["req_id"] == reply_ids(out)["2"]


@pytest.mark.parametrize("log_level", ["debug", "DEBUG"])
async def test_helper_process_logs_each_lookup_at_debug(aiohttp_server, log_level):
    server = await decision_service(aiohttp_server)
    out, logs = await run_process(str(server.make_url("")), STDIN, "--log-level", log_level)
    check_protocol(out)
    by_domain = {entry["domain"]: entry for entry in logs}
    assert set(by_domain) == {"example.com", "known-bad.example", ""}
    assert reply_ids(out) == {
        "0": by_domain["example.com"]["req_id"], "1": by_domain["known-bad.example"]["req_id"],
        "2": by_domain[""]["req_id"]}
    bad = by_domain["known-bad.example"]
    assert bad["event"] == "lookup" and bad["level"] == "debug" and bad["logger"] == "sentrypi_squid_enforcer"
    assert bad["verdict"] == "block" and bad["tag"] == "jev:block:0.95" and bad["source"] == "jev"
    assert bad["cached"] is False and bad["status"] == 200 and bad["latency_ms"] >= 0
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z", bad["timestamp"])
    assert by_domain["example.com"]["level"] == "debug"
    assert by_domain[""]["event"] == "failopen" and by_domain[""]["level"] == "warning"


def test_helper_rejects_an_unknown_log_level():
    from click.testing import CliRunner

    from sentrypi_squid_enforcer.cli import main

    r = CliRunner().invoke(main, ["--log-level", "verbose"])
    assert r.exit_code == 2


async def test_helper_process_logs_fail_open_to_stderr_only(unused_tcp_port):
    out, logs = await run_process(f"http://127.0.0.1:{unused_tcp_port}", b"3 down.example\n")
    (line,) = out
    (entry,) = logs
    assert line == f"3 ERR log=failopen:refused req_id={entry['req_id']}"
    assert entry["event"] == "failopen" and entry["level"] == "warning"
    assert entry["reason"] == "refused" and entry["domain"] == "down.example" and entry["status"] is None
